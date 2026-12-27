"""DEX-2 native PDF extraction orchestration, checkpointing, and DEX-1 integration.

Does NOT perform OCR, image preprocessing, document classification, or invoice field mapping.
"""

from __future__ import annotations

import json
import threading
import time
import tracemalloc
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
    SecurityError,
    WorkoraError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256
from workora_engine.core.security import validate_identifier
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.services.document_extraction.extraction_interfaces import (
    PdfDocumentLoader,
    TableExtractor,
)
from workora_engine.services.document_extraction.extraction_models import (
    EXTRACTION_SCHEMA_VERSION,
    BoundingBox,
    DocumentExtractionStatus,
    ExtractionMethod,
    FontInfo,
    ImageRegion,
    OcrPageHandoff,
    PageExtractionError,
    PageExtractionResult,
    PageExtractionStatus,
    PageProcessingRecommendation,
    PageQualityIndicators,
    PdfDocumentExtractionResult,
    PdfExtractionConfig,
    TableCandidate,
    TableCandidateKind,
    TableCell,
    TextBlock,
    WordToken,
)
from workora_engine.services.document_extraction.layout import analyze_page_layout
from workora_engine.services.document_extraction.models import (
    DocumentFormat,
    DocumentMetadata,
    DocumentValidationResult,
    validate_document_id,
)
from workora_engine.services.document_extraction.quality import assess_page_quality
from workora_engine.services.document_extraction.stdlib_pdf_parser import StdlibPdfDocumentLoader
from workora_engine.services.document_extraction.tables import CoordinateTableExtractor
from workora_engine.storage.local import LocalStorageBackend

_logger = get_logger("services.document_extraction.pdf_native")
_CHECKPOINT_VERSION: Final[str] = "dex2.cp.v1"

_CONFIG_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    PdfExtractionConfig().to_canonical_dict().keys()
)


def load_pdf_extraction_config(path: Path) -> PdfExtractionConfig:
    """Load and strictly validate a DEX-2 PdfExtractionConfig JSON file."""
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported PDF extraction config extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "PDF extraction configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse PDF extraction config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(parsed, dict):
        raise ProcessingError(
            "PDF extraction config root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    unknown = sorted(set(parsed.keys()) - _CONFIG_ALLOWED_KEYS)
    if unknown:
        raise ProcessingError(
            f"Unknown PDF extraction config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    defaults = PdfExtractionConfig()
    kwargs: dict[str, Any] = {}
    for key in _CONFIG_ALLOWED_KEYS:
        if key in parsed:
            kwargs[key] = parsed[key]
        else:
            kwargs[key] = getattr(defaults, key)
    return PdfExtractionConfig(**kwargs)


def _save_page_checkpoint(
    storage: LocalStorageBackend,
    *,
    job_id: JobId,
    execution_id: ExecutionId,
    document_id: str,
    config_fingerprint: str,
    source_sha256: str,
    page_result: PageExtractionResult,
) -> None:
    payload = page_result.to_dict()
    envelope = {
        "checkpoint_version": _CHECKPOINT_VERSION,
        "document_id": document_id,
        "source_sha256": source_sha256,
        "config_fingerprint": config_fingerprint,
        "page_number": page_result.page_number,
        "payload_sha256": canonical_sha256(payload),
        "payload": payload,
    }
    raw = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    storage.save_intermediate(
        job_id,
        execution_id,
        f"dex2_{document_id}",
        f"page_{page_result.page_number:04d}.json",
        raw,
    )


def _deserialize_page_result(data: dict[str, Any]) -> PageExtractionResult:
    def _bbox(d: dict[str, Any]) -> BoundingBox:
        return BoundingBox(float(d["x0"]), float(d["y0"]), float(d["x1"]), float(d["y1"]))

    def _font(d: dict[str, Any]) -> FontInfo:
        return FontInfo(
            font_name=d.get("font_name"),
            font_size=float(d["font_size"]) if d.get("font_size") is not None else None,
            is_bold=bool(d.get("is_bold", False)),
            is_italic=bool(d.get("is_italic", False)),
            encoding=d.get("encoding"),
            has_to_unicode=bool(d.get("has_to_unicode", False)),
            is_cid=bool(d.get("is_cid", False)),
        )

    words = tuple(
        WordToken(
            text=str(w["text"]),
            bbox=_bbox(w["bbox"]),
            font=_font(w["font"]),
            rotation_deg=float(w.get("rotation_deg", 0.0)),
            source_order_index=int(w.get("source_order_index", 0)),
        )
        for w in data.get("words", [])
    )
    blocks = tuple(
        TextBlock(
            block_id=str(b["block_id"]),
            text=str(b["text"]),
            bbox=_bbox(b["bbox"]),
            words=(),
            font=_font(b["font"]),
            rotation_deg=float(b.get("rotation_deg", 0.0)),
            source_order_index=int(b.get("source_order_index", 0)),
            reading_order_index=int(b.get("reading_order_index", 0)),
            region=str(b.get("region", "BODY")),
            has_overlap=bool(b.get("has_overlap", False)),
            unusual_spacing=bool(b.get("unusual_spacing", False)),
        )
        for b in data.get("text_blocks", [])
    )
    images = tuple(
        ImageRegion(
            bbox=_bbox(im["bbox"]),
            width_pt=float(im["width_pt"]),
            height_pt=float(im["height_pt"]),
            area_ratio=float(im["area_ratio"]),
            object_name=str(im["object_name"]),
        )
        for im in data.get("image_regions", [])
    )
    tables = tuple(
        TableCandidate(
            table_id=str(t["table_id"]),
            page_number=int(t["page_number"]),
            kind=TableCandidateKind(str(t["kind"])),
            bbox=_bbox(t["bbox"]),
            row_count=int(t["row_count"]),
            col_count=int(t["col_count"]),
            rows=tuple(
                tuple(
                    TableCell(
                        row_index=int(c["row_index"]),
                        col_index=int(c["col_index"]),
                        text=str(c["text"]),
                        bbox=_bbox(c["bbox"]),
                        word_count=int(c["word_count"]),
                    )
                    for c in row
                )
                for row in t.get("rows", [])
            ),
            column_alignment_ratio=float(t["column_alignment_ratio"]),
            has_ruling_lines=bool(t["has_ruling_lines"]),
            warnings=tuple(str(x) for x in t.get("warnings", [])),
        )
        for t in data.get("table_candidates", [])
    )
    q = data["quality"]
    quality = PageQualityIndicators(
        char_count=int(q["char_count"]),
        word_count=int(q["word_count"]),
        text_block_count=int(q["text_block_count"]),
        image_count=int(q["image_count"]),
        image_area_ratio=float(q["image_area_ratio"]),
        text_density_per_1k_sq_pt=float(q["text_density_per_1k_sq_pt"]),
        replacement_char_count=int(q["replacement_char_count"]),
        replacement_char_ratio=float(q["replacement_char_ratio"]),
        control_char_ratio=float(q["control_char_ratio"]),
        printable_ratio=float(q["printable_ratio"]),
        repeated_block_ratio=float(q["repeated_block_ratio"]),
        overlap_count=int(q["overlap_count"]),
        rotated_block_count=int(q["rotated_block_count"]),
        unusual_font_encoding=bool(q["unusual_font_encoding"]),
        reading_order_ambiguous=bool(q["reading_order_ambiguous"]),
        evidence=tuple(str(x) for x in q.get("evidence", [])),
    )
    errors = tuple(
        PageExtractionError(
            code=ErrorCode(str(e["code"])),
            message=str(e["message"]),
            diagnostic=str(e.get("diagnostic", e["message"])),
            retryable=bool(e.get("retryable", False)),
        )
        for e in data.get("errors", [])
    )
    return PageExtractionResult(
        document_id=str(data["document_id"]),
        source_sha256=str(data["source_sha256"]),
        source_filename=data.get("source_filename"),
        page_number=int(data["page_number"]),
        width_pt=float(data["width_pt"]),
        height_pt=float(data["height_pt"]),
        rotation_deg=int(data["rotation_deg"]),
        coord_origin=str(data["coord_origin"]),
        extracted_text=str(data["extracted_text"]),
        text_blocks=blocks,
        words=words,
        image_regions=images,
        table_candidates=tables,
        quality=quality,
        status=PageExtractionStatus(str(data["status"])),
        recommendation=PageProcessingRecommendation(str(data["recommendation"])),
        extraction_method=ExtractionMethod(str(data["extraction_method"])),
        reading_order_mode=str(data["reading_order_mode"]),
        warnings=tuple(str(x) for x in data.get("warnings", [])),
        errors=errors,
        extracted_at=datetime.fromisoformat(str(data["extracted_at"])),
    )


def _load_page_checkpoint(
    storage: LocalStorageBackend,
    *,
    job_id: JobId,
    source_execution_id: ExecutionId,
    document_id: str,
    config_fingerprint: str,
    source_sha256: str,
    page_number: int,
) -> PageExtractionResult | None:
    safe_name = f"page_{page_number:04d}_json"
    key = f"tmp/{job_id.value}/{source_execution_id.value}/dex2_{document_id}/{safe_name}"
    if not storage.exists(key):
        return None
    try:
        raw = storage.retrieve_intermediate(key)
        env = json.loads(raw.decode("utf-8"))
        if not isinstance(env, dict):
            return None
        if env.get("checkpoint_version") != _CHECKPOINT_VERSION:
            return None
        if env.get("document_id") != document_id:
            return None
        if env.get("source_sha256") != source_sha256:
            return None
        if env.get("config_fingerprint") != config_fingerprint:
            return None
        payload = env["payload"]
        if not isinstance(payload, dict):
            return None
        if canonical_sha256(payload) != env.get("payload_sha256"):
            return None
        res = _deserialize_page_result(payload)
        if res.status is PageExtractionStatus.EXTRACTION_FAILED:
            return None
        return res
    except (InfrastructureError, ValueError, KeyError, TypeError):
        return None


def _empty_failed_page(
    *,
    document_id: str,
    source_sha256: str,
    source_filename: str | None,
    page_number: int,
    error: PageExtractionError,
) -> PageExtractionResult:
    quality = PageQualityIndicators(
        char_count=0,
        word_count=0,
        text_block_count=0,
        image_count=0,
        image_area_ratio=0.0,
        text_density_per_1k_sq_pt=0.0,
        replacement_char_count=0,
        replacement_char_ratio=0.0,
        control_char_ratio=0.0,
        printable_ratio=0.0,
        repeated_block_ratio=0.0,
        overlap_count=0,
        rotated_block_count=0,
        unusual_font_encoding=False,
        reading_order_ambiguous=False,
        evidence=(f"Page failed: {error.code.value}.",),
    )
    return PageExtractionResult(
        document_id=document_id,
        source_sha256=source_sha256,
        source_filename=source_filename,
        page_number=page_number,
        width_pt=0.0,
        height_pt=0.0,
        rotation_deg=0,
        coord_origin="top_left",
        extracted_text="",
        text_blocks=(),
        words=(),
        image_regions=(),
        table_candidates=(),
        quality=quality,
        status=PageExtractionStatus.EXTRACTION_FAILED,
        recommendation=PageProcessingRecommendation.EXTRACTION_FAILED,
        extraction_method=ExtractionMethod.NONE,
        reading_order_mode="EMPTY",
        warnings=(),
        errors=(error,),
    )


def _extract_metadata(
    document: DocumentValidationResult | DocumentMetadata,
) -> DocumentMetadata:
    return document.metadata if isinstance(document, DocumentValidationResult) else document


def extract_pdf_document(
    document: DocumentValidationResult | DocumentMetadata,
    *,
    storage: LocalStorageBackend,
    config: PdfExtractionConfig | None = None,
    loader: PdfDocumentLoader | None = None,
    table_extractor: TableExtractor | None = None,
    execution_id: ExecutionId | None = None,
    resume_from_execution_id: ExecutionId | None = None,
    cancel_event: threading.Event | None = None,
    measure_memory: bool = False,
) -> PdfDocumentExtractionResult:
    """Extract native PDF text, coordinates, tables, and page recommendations (no OCR)."""
    meta = _extract_metadata(document)
    validate_document_id(meta.document_id)
    validate_identifier(meta.job_id.value, label="job_id")
    active_config = config if config is not None else PdfExtractionConfig()
    active_exec = (
        execution_id
        if execution_id is not None
        else (meta.execution_id or ExecutionId.generate())
    )
    active_loader = loader if loader is not None else StdlibPdfDocumentLoader()
    active_tables = table_extractor if table_extractor is not None else CoordinateTableExtractor()
    cfg_fp = canonical_sha256(active_config.to_canonical_dict())

    if not meta.eligible_for_processing:
        raise InputError(
            f"Document '{meta.document_id}' is not eligible for extraction "
            f"(status={meta.status.value}).",
            code=ErrorCode.UNREADABLE_FILE,
            customer_message="Rejected or quarantined documents cannot enter PDF extraction.",
        )
    if meta.detected_format is not DocumentFormat.PDF:
        raise InputError(
            f"Document '{meta.document_id}' is not a PDF ({meta.detected_format}).",
            code=ErrorCode.UNSUPPORTED_FORMAT,
            customer_message="Only validated PDF documents are accepted by native PDF extraction.",
        )
    if meta.storage_key is None or meta.sha256 is None:
        raise InputError(
            "Eligible PDF is missing internal storage key or SHA-256 digest.",
            code=ErrorCode.UNREADABLE_FILE,
            customer_message="Document metadata is incomplete and cannot be extracted.",
        )

    started = time.monotonic()
    deadline = started + active_config.document_timeout_seconds
    tracing_here = False
    if measure_memory and not tracemalloc.is_tracing():
        tracemalloc.start()
        tracing_here = True

    doc_errors: list[PageExtractionError] = []
    doc_warnings: list[str] = []
    page_results: list[PageExtractionResult] = []
    resumed_pages: list[int] = []
    lib_name = "unknown"
    lib_ver = "0.0.0"
    total_pages = 0
    total_chars = 0

    try:
        pdf_path = storage.resolve_internal_path(meta.storage_key)
        actual_sha, actual_size = compute_sha256_file(
            pdf_path, max_bytes=active_config.max_file_size_bytes
        )
        if actual_sha != meta.sha256:
            raise SecurityError(
                "Staged PDF SHA-256 does not match DEX-1 recorded checksum.",
                code=ErrorCode.HASH_MISMATCH,
                customer_message="Document integrity check failed prior to extraction.",
            )
        if actual_size > active_config.max_file_size_bytes:
            raise InputError(
                "PDF exceeds max_file_size_bytes.",
                code=ErrorCode.FILE_TOO_LARGE,
                customer_message="The PDF exceeds the maximum permitted file size.",
            )

        handle = active_loader.open(pdf_path, active_config)
        try:
            lib_name = handle.library_name
            lib_ver = handle.library_version
            if handle.is_encrypted:
                raise InputError(
                    "PDF is encrypted or password-protected.",
                    code=ErrorCode.PDF_ENCRYPTED,
                    customer_message="Encrypted or password-protected PDFs cannot be extracted.",
                )
            total_pages = handle.page_count
            if total_pages == 0:
                raise InputError(
                    "PDF contains zero pages.",
                    code=ErrorCode.PDF_ZERO_PAGES,
                    customer_message="The PDF document contains zero pages.",
                )
            if total_pages > active_config.max_pdf_pages:
                raise InputError(
                    f"PDF page count ({total_pages}) exceeds max_pdf_pages "
                    f"({active_config.max_pdf_pages}).",
                    code=ErrorCode.PDF_PAGE_LIMIT_EXCEEDED,
                    customer_message="The PDF exceeds the maximum permitted page count.",
                )

            for page_num in range(1, total_pages + 1):
                if cancel_event is not None and cancel_event.is_set():
                    err = PageExtractionError(
                        code=ErrorCode.PROCESS_INTERRUPTED,
                        message="Extraction cancelled before this page completed.",
                        diagnostic="cancel_event set",
                        retryable=True,
                    )
                    doc_errors.append(err)
                    page_results.append(
                        _empty_failed_page(
                            document_id=meta.document_id,
                            source_sha256=meta.sha256,
                            source_filename=meta.original_filename,
                            page_number=page_num,
                            error=err,
                        )
                    )
                    continue

                if time.monotonic() > deadline:
                    err = PageExtractionError(
                        code=ErrorCode.TIMEOUT_ERROR,
                        message="Document extraction exceeded configured timeout.",
                        diagnostic="document_timeout_seconds exceeded",
                        retryable=True,
                    )
                    doc_errors.append(err)
                    page_results.append(
                        _empty_failed_page(
                            document_id=meta.document_id,
                            source_sha256=meta.sha256,
                            source_filename=meta.original_filename,
                            page_number=page_num,
                            error=err,
                        )
                    )
                    continue

                if resume_from_execution_id is not None and active_config.enable_page_checkpoints:
                    cached = _load_page_checkpoint(
                        storage,
                        job_id=meta.job_id,
                        source_execution_id=resume_from_execution_id,
                        document_id=meta.document_id,
                        config_fingerprint=cfg_fp,
                        source_sha256=meta.sha256,
                        page_number=page_num,
                    )
                    if cached is not None:
                        page_results.append(cached)
                        resumed_pages.append(page_num)
                        total_chars += cached.quality.char_count
                        continue

                raw_page = handle.extract_page(page_num, active_config)
                tables = (
                    active_tables.extract_tables(
                        page_number=page_num,
                        blocks=(),
                        words=raw_page.words,
                        rulings=raw_page.ruling_lines,
                        config=active_config,
                    )
                    if raw_page.error is None
                    else ()
                )
                table_bboxes = tuple(t.bbox for t in tables)
                layout = analyze_page_layout(
                    raw_page.words,
                    page_number=page_num,
                    page_width=raw_page.width_pt,
                    page_height=raw_page.height_pt,
                    config=active_config,
                    table_bboxes=table_bboxes,
                )
                quality, p_status, p_rec, p_warnings = assess_page_quality(
                    raw_page, layout, tables, active_config
                )
                p_errors = (raw_page.error,) if raw_page.error is not None else ()
                if raw_page.error is not None:
                    doc_errors.append(raw_page.error)

                total_chars += quality.char_count
                if total_chars > active_config.max_total_chars:
                    limit_err = PageExtractionError(
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                        message="Document exceeded maximum extracted character limit.",
                        diagnostic=f"max_total_chars={active_config.max_total_chars} exceeded",
                        retryable=False,
                    )
                    doc_errors.append(limit_err)
                    page_results.append(
                        _empty_failed_page(
                            document_id=meta.document_id,
                            source_sha256=meta.sha256,
                            source_filename=meta.original_filename,
                            page_number=page_num,
                            error=limit_err,
                        )
                    )
                    continue

                p_res = PageExtractionResult(
                    document_id=meta.document_id,
                    source_sha256=meta.sha256,
                    source_filename=meta.original_filename,
                    page_number=page_num,
                    width_pt=raw_page.width_pt,
                    height_pt=raw_page.height_pt,
                    rotation_deg=raw_page.rotation_deg,
                    coord_origin="top_left",
                    extracted_text=layout.ordered_text,
                    text_blocks=layout.blocks,
                    words=raw_page.words,
                    image_regions=raw_page.image_regions,
                    table_candidates=tables,
                    quality=quality,
                    status=p_status,
                    recommendation=p_rec,
                    extraction_method=(
                        ExtractionMethod.NATIVE_PDF_TEXT
                        if quality.char_count > 0
                        else ExtractionMethod.NONE
                    ),
                    reading_order_mode=layout.reading_order_mode,
                    warnings=p_warnings,
                    errors=p_errors,
                )
                page_results.append(p_res)
                if active_config.enable_page_checkpoints and raw_page.error is None:
                    _save_page_checkpoint(
                        storage,
                        job_id=meta.job_id,
                        execution_id=active_exec,
                        document_id=meta.document_id,
                        config_fingerprint=cfg_fp,
                        source_sha256=meta.sha256,
                        page_result=p_res,
                    )
        finally:
            handle.close()

    except WorkoraError as exc:
        doc_errors.append(
            PageExtractionError(
                code=exc.code,
                message=exc.customer_message,
                diagnostic=exc.message,
                retryable=exc.retryable,
            )
        )
    except Exception as exc:
        doc_errors.append(
            PageExtractionError(
                code=ErrorCode.PDF_PARSE_ERROR,
                message="Unexpected error while extracting PDF document.",
                diagnostic=f"{type(exc).__name__}",
                retryable=False,
            )
        )

    ocr_pages = tuple(
        p.page_number
        for p in page_results
        if p.recommendation is PageProcessingRecommendation.OCR_CANDIDATE
    )
    mixed_pages = tuple(
        p.page_number
        for p in page_results
        if p.recommendation is PageProcessingRecommendation.MIXED_CONTENT_REVIEW
    )
    blank_pages = tuple(
        p.page_number
        for p in page_results
        if p.recommendation is PageProcessingRecommendation.BLANK_OR_EMPTY
    )
    failed_pages = tuple(
        p.page_number
        for p in page_results
        if p.status is PageExtractionStatus.EXTRACTION_FAILED
    )
    review_pages = tuple(
        p.page_number
        for p in page_results
        if p.status is PageExtractionStatus.REVIEW_REQUIRED
    )
    extracted_ok = sum(
        1
        for p in page_results
        if p.status
        in {
            PageExtractionStatus.EXTRACTED,
            PageExtractionStatus.EXTRACTED_WITH_WARNINGS,
            PageExtractionStatus.REVIEW_REQUIRED,
        }
    )

    if not page_results:
        doc_status = DocumentExtractionStatus.EXTRACTION_FAILED
    elif len(failed_pages) == total_pages and total_pages > 0:
        doc_status = DocumentExtractionStatus.EXTRACTION_FAILED
    elif failed_pages or len(page_results) < total_pages:
        doc_status = DocumentExtractionStatus.PARTIAL_EXTRACTION
        doc_warnings.append("One or more pages failed or remained unprocessed.")
    elif extracted_ok == 0:
        doc_status = DocumentExtractionStatus.NO_NATIVE_TEXT
    elif review_pages:
        doc_status = DocumentExtractionStatus.REVIEW_REQUIRED
    elif (
        ocr_pages
        or mixed_pages
        or any(p.status is PageExtractionStatus.EXTRACTED_WITH_WARNINGS for p in page_results)
    ):
        doc_status = DocumentExtractionStatus.EXTRACTED_WITH_WARNINGS
    else:
        doc_status = DocumentExtractionStatus.EXTRACTED

    peak_mem: int | None = None
    if measure_memory and tracemalloc.is_tracing():
        _cur, peak_mem = tracemalloc.get_traced_memory()
        if tracing_here:
            tracemalloc.stop()

    duration_ms = int((time.monotonic() - started) * 1000)

    _logger.info(
        "Native PDF extraction completed.",
        extra=LogContext(
            component="document_extraction.pdf_native",
            job_id=meta.job_id.value,
            execution_id=active_exec.value,
            event_name="pdf_extracted",
        ).to_extra(
            document_id=meta.document_id,
            status=doc_status.value,
            total_pages=total_pages,
            failed_pages=len(failed_pages),
            ocr_candidate_pages=len(ocr_pages),
            duration_ms=duration_ms,
        ),
    )

    return PdfDocumentExtractionResult(
        schema_version=EXTRACTION_SCHEMA_VERSION,
        document_id=meta.document_id,
        source_sha256=meta.sha256,
        source_filename=meta.original_filename,
        job_id=meta.job_id,
        execution_id=active_exec,
        extraction_library=lib_name,
        extraction_library_version=lib_ver,
        config_version=active_config.config_version,
        status=doc_status,
        total_pages=total_pages,
        extracted_pages_count=extracted_ok,
        ocr_candidate_pages=ocr_pages,
        mixed_review_pages=mixed_pages,
        blank_pages=blank_pages,
        failed_pages=failed_pages,
        review_required_pages=review_pages,
        page_results=tuple(page_results),
        warnings=tuple(dict.fromkeys(doc_warnings)),
        errors=tuple(doc_errors),
        resumed_from_checkpoint_pages=tuple(resumed_pages),
        duration_ms=duration_ms,
        peak_traced_memory_bytes=peak_mem,
    )


def build_ocr_handoff_list(result: PdfDocumentExtractionResult) -> tuple[OcrPageHandoff, ...]:
    """Produce clean DEX-3 handoff entries for pages needing OCR or mixed review."""
    handoffs: list[OcrPageHandoff] = []
    for page in result.page_results:
        if page.recommendation in {
            PageProcessingRecommendation.OCR_CANDIDATE,
            PageProcessingRecommendation.MIXED_CONTENT_REVIEW,
        }:
            reason = (
                page.quality.evidence[0]
                if page.quality.evidence
                else f"Flagged {page.recommendation.value}."
            )
            handoffs.append(
                OcrPageHandoff(
                    document_id=page.document_id,
                    source_sha256=page.source_sha256,
                    page_number=page.page_number,
                    recommendation=page.recommendation,
                    width_pt=page.width_pt,
                    height_pt=page.height_pt,
                    rotation_deg=page.rotation_deg,
                    existing_native_text_char_count=page.quality.char_count,
                    reason=reason,
                )
            )
    return tuple(handoffs)
