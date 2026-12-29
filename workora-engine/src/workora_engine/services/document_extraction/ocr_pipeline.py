"""DEX-3 hybrid native+OCR routing, orchestration, recovery, and unified result contract.

Does NOT perform invoice classification, header/line-item mapping, tax math, or reconciliation.
"""

from __future__ import annotations

import json
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from workora_engine.core.exceptions import (
    ErrorCode,
    InputError,
    ProcessingError,
    WorkoraError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256
from workora_engine.core.security import validate_identifier
from workora_engine.services.document_extraction.extraction_models import (
    BoundingBox,
    DocumentExtractionStatus,
    PageExtractionError,
    PageExtractionResult,
    PageProcessingRecommendation,
    PdfDocumentExtractionResult,
)
from workora_engine.services.document_extraction.models import (
    DocumentFormat,
    DocumentMetadata,
    DocumentValidationResult,
    validate_document_id,
)
from workora_engine.services.document_extraction.ocr_adapters import (
    PageImageWorkspace,
    PyPdfium2Renderer,
    TesseractOcrEngine,
    monotonic_ms,
)
from workora_engine.services.document_extraction.ocr_interfaces import (
    OcrEngine,
    PdfPageRenderer,
)
from workora_engine.services.document_extraction.ocr_models import (
    OCR_SCHEMA_VERSION,
    HybridRouteDecision,
    ImageDiagnostics,
    OcrBlock,
    OcrConfidenceSummary,
    OcrConfig,
    OcrLanguageConfig,
    OcrLine,
    OcrPageResult,
    OcrQualityIndicators,
    OcrStatus,
    OcrWord,
    PreprocessingConfig,
    PreprocessingMetadata,
    UnifiedDocumentExtractionResult,
    UnifiedPageExtractionResult,
)
from workora_engine.services.document_extraction.ocr_quality import (
    assess_ocr_quality,
    compute_confidence_summary,
    group_ocr_words,
)
from workora_engine.services.document_extraction.preprocessing import (
    load_png_grayscale,
    preprocess_gray_image,
    save_png_grayscale,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant_local import require_isolated_local_storage

_logger = get_logger("services.document_extraction.ocr_pipeline")
_CP_VERSION: Final[str] = "dex3.cp.v1"


def load_ocr_config(path: Path) -> OcrConfig:
    """Load and strictly validate a DEX-3 OcrConfig JSON file."""
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported OCR config extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "OCR configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse OCR config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(parsed, dict):
        raise ProcessingError(
            "OCR config root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    defaults = OcrConfig()
    allowed = set(defaults.to_canonical_dict().keys())
    unknown = sorted(set(parsed.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown OCR config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    lang_raw = parsed.get("language")
    if lang_raw is not None:
        if not isinstance(lang_raw, dict):
            raise ProcessingError("language must be an object.", code=ErrorCode.CONFIGURATION_ERROR)
        lang_cfg = OcrLanguageConfig(
            languages=tuple(lang_raw.get("languages", ())),
            allow_model_download=bool(lang_raw.get("allow_model_download", False)),
            mixed_language_check=bool(lang_raw.get("mixed_language_check", True)),
        )
    else:
        lang_cfg = defaults.language

    prep_raw = parsed.get("preprocessing")
    if prep_raw is not None:
        if not isinstance(prep_raw, dict):
            raise ProcessingError(
                "preprocessing must be an object.", code=ErrorCode.CONFIGURATION_ERROR
            )
        pdef = PreprocessingConfig()
        p_allowed = set(pdef.to_dict().keys())
        p_unk = sorted(set(prep_raw.keys()) - p_allowed)
        if p_unk:
            raise ProcessingError(
                f"Unknown preprocessing config key(s): {', '.join(p_unk)}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        prep_cfg = PreprocessingConfig(
            **{k: prep_raw.get(k, getattr(pdef, k)) for k in p_allowed}
        )
    else:
        prep_cfg = defaults.preprocessing

    scalar_keys = allowed - {"language", "preprocessing"}
    kwargs: dict[str, Any] = {k: parsed.get(k, getattr(defaults, k)) for k in scalar_keys}
    return OcrConfig(language=lang_cfg, preprocessing=prep_cfg, **kwargs)


def route_page_for_ocr(
    native_page: PageExtractionResult,
    config: OcrConfig,
) -> tuple[HybridRouteDecision, str]:
    """Deterministically route a DEX-2 page without unnecessary OCR."""
    rec = native_page.recommendation
    if rec is PageProcessingRecommendation.EXTRACTION_FAILED:
        return HybridRouteDecision.EXTRACTION_FAILED, "Native PDF extraction failed for this page."
    if rec is PageProcessingRecommendation.BLANK_OR_EMPTY:
        return HybridRouteDecision.BLANK_OR_EMPTY, "Page has neither native text nor images."
    if rec is PageProcessingRecommendation.NATIVE_TEXT_SUFFICIENT:
        return (
            HybridRouteDecision.NATIVE_TEXT_SUFFICIENT,
            "Readable native PDF text is sufficient; OCR skipped.",
        )
    if rec is PageProcessingRecommendation.OCR_CANDIDATE:
        if native_page.quality.char_count == 0:
            return (
                HybridRouteDecision.OCR_REQUIRED,
                "Image-based page contains zero native text.",
            )
        return (
            HybridRouteDecision.OCR_FALLBACK,
            "Native text degraded (e.g., font encoding); OCR fallback while keeping native text.",
        )
    # MIXED_CONTENT_REVIEW
    if config.run_ocr_on_mixed_pages:
        return (
            HybridRouteDecision.MIXED_CONTENT_REVIEW,
            "Mixed native text and large image; OCR run alongside preserved native text.",
        )
    return (
        HybridRouteDecision.MIXED_CONTENT_REVIEW,
        "Mixed content flagged for review; OCR disabled by config.",
    )


def _failed_ocr_page(
    *,
    document_id: str,
    source_sha256: str,
    page_number: int,
    provider: str,
    language: OcrLanguageConfig,
    error: PageExtractionError,
    duration_ms: int = 0,
    warnings: tuple[str, ...] = (),
) -> OcrPageResult:
    empty_conf = OcrConfidenceSummary(False, None, None, 0, 0.0)
    empty_q = OcrQualityIndicators(
        0, 0, 0.0, 0, 0.0, 0.0, 0.0, 0.0, 0, (), False, (f"OCR failed: {error.code.value}.",)
    )
    return OcrPageResult(
        document_id=document_id,
        source_sha256=source_sha256,
        page_number=page_number,
        provider=provider,
        engine_version="unknown",
        language_config=language,
        image_width_px=0,
        image_height_px=0,
        dpi=None,
        extracted_text="",
        blocks=(),
        lines=(),
        words=(),
        chars=(),
        confidence=empty_conf,
        preprocessing=None,
        quality=empty_q,
        status=OcrStatus.OCR_FAILED,
        duration_ms=duration_ms,
        warnings=warnings,
        errors=(error,),
    )


def _save_ocr_checkpoint(
    storage: LocalStorageBackend,
    *,
    job_id: JobId,
    execution_id: ExecutionId,
    document_id: str,
    source_sha256: str,
    config_fingerprint: str,
    page_result: OcrPageResult,
) -> None:
    payload = page_result.to_dict()
    env = {
        "checkpoint_version": _CP_VERSION,
        "document_id": document_id,
        "source_sha256": source_sha256,
        "config_fingerprint": config_fingerprint,
        "page_number": page_result.page_number,
        "payload_sha256": canonical_sha256(payload),
        "payload": payload,
    }
    raw = json.dumps(env, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    storage.save_intermediate(
        job_id,
        execution_id,
        f"dex3_{document_id}",
        f"ocr_page_{page_result.page_number:04d}.json",
        raw,
    )


def _deserialize_ocr_page(data: dict[str, Any]) -> OcrPageResult:
    def _bbox(d: dict[str, Any]) -> BoundingBox:
        return BoundingBox(float(d["x0"]), float(d["y0"]), float(d["x1"]), float(d["y1"]))

    def _diag(d: dict[str, Any]) -> ImageDiagnostics:
        return ImageDiagnostics(
            width=int(d["width"]),
            height=int(d["height"]),
            mean_brightness=float(d["mean_brightness"]),
            contrast_stddev=float(d["contrast_stddev"]),
            ink_ratio=float(d["ink_ratio"]),
            sharpness_variance=float(d["sharpness_variance"]),
        )

    words = tuple(
        OcrWord(
            text=str(w["text"]),
            bbox=_bbox(w["bbox"]),
            confidence=float(w["confidence"]) if w.get("confidence") is not None else None,
            block_num=int(w.get("block_num", 0)),
            line_num=int(w.get("line_num", 0)),
            word_num=int(w.get("word_num", 0)),
        )
        for w in data.get("words", [])
    )
    blocks: tuple[OcrBlock, ...]
    lines: tuple[OcrLine, ...]
    blocks, lines = group_ocr_words(words, page_number=int(data["page_number"]))
    lang_d = data["language_config"]
    lang = OcrLanguageConfig(
        languages=tuple(lang_d["languages"]),
        allow_model_download=bool(lang_d.get("allow_model_download", False)),
        mixed_language_check=bool(lang_d.get("mixed_language_check", True)),
    )
    conf_d = data["confidence"]
    conf = OcrConfidenceSummary(
        confidence_available=bool(conf_d["confidence_available"]),
        mean_word_confidence=(
            float(conf_d["mean_word_confidence"])
            if conf_d.get("mean_word_confidence") is not None
            else None
        ),
        min_word_confidence=(
            float(conf_d["min_word_confidence"])
            if conf_d.get("min_word_confidence") is not None
            else None
        ),
        low_confidence_word_count=int(conf_d["low_confidence_word_count"]),
        low_confidence_word_ratio=float(conf_d["low_confidence_word_ratio"]),
    )
    prep_d = data.get("preprocessing")
    prep = (
        PreprocessingMetadata(
            operations_applied=tuple(prep_d["operations_applied"]),
            original_orientation=prep_d.get("original_orientation"),
            applied_rotation_deg=int(prep_d["applied_rotation_deg"]),
            detected_skew_deg=float(prep_d["detected_skew_deg"]),
            applied_skew_correction_deg=float(prep_d["applied_skew_correction_deg"]),
            orientation_uncertain=bool(prep_d["orientation_uncertain"]),
            original_stats=_diag(prep_d["original_stats"]),
            processed_stats=_diag(prep_d["processed_stats"]),
            duration_ms=int(prep_d["duration_ms"]),
            warnings=tuple(prep_d.get("warnings", ())),
        )
        if isinstance(prep_d, dict)
        else None
    )
    q_d = data["quality"]
    qual = OcrQualityIndicators(
        char_count=int(q_d["char_count"]),
        word_count=int(q_d["word_count"]),
        text_density_per_1k_sq_px=float(q_d["text_density_per_1k_sq_px"]),
        replacement_char_count=int(q_d["replacement_char_count"]),
        replacement_char_ratio=float(q_d["replacement_char_ratio"]),
        garbled_token_ratio=float(q_d["garbled_token_ratio"]),
        unusual_char_ratio=float(q_d["unusual_char_ratio"]),
        repeated_line_ratio=float(q_d["repeated_line_ratio"]),
        out_of_bounds_word_count=int(q_d["out_of_bounds_word_count"]),
        detected_scripts=tuple(q_d.get("detected_scripts", ())),
        mixed_language_warning=bool(q_d["mixed_language_warning"]),
        evidence=tuple(q_d.get("evidence", ())),
    )
    errs = tuple(
        PageExtractionError(
            code=ErrorCode(str(e["code"])),
            message=str(e["message"]),
            diagnostic=str(e.get("diagnostic", e["message"])),
            retryable=bool(e.get("retryable", False)),
        )
        for e in data.get("errors", [])
    )
    return OcrPageResult(
        document_id=str(data["document_id"]),
        source_sha256=str(data["source_sha256"]),
        page_number=int(data["page_number"]),
        provider=str(data["provider"]),
        engine_version=str(data["engine_version"]),
        language_config=lang,
        image_width_px=int(data["image_width_px"]),
        image_height_px=int(data["image_height_px"]),
        dpi=int(data["dpi"]) if data.get("dpi") is not None else None,
        extracted_text=str(data["extracted_text"]),
        blocks=blocks,
        lines=lines,
        words=words,
        chars=(),
        confidence=conf,
        preprocessing=prep,
        quality=qual,
        status=OcrStatus(str(data["status"])),
        duration_ms=int(data["duration_ms"]),
        warnings=tuple(data.get("warnings", ())),
        errors=errs,
        extracted_at=datetime.fromisoformat(str(data["extracted_at"])),
    )


def _load_ocr_checkpoint(
    storage: LocalStorageBackend,
    *,
    job_id: JobId,
    source_execution_id: ExecutionId,
    document_id: str,
    source_sha256: str,
    config_fingerprint: str,
    page_number: int,
) -> OcrPageResult | None:
    safe_name = f"ocr_page_{page_number:04d}_json"
    key = f"tmp/{job_id.value}/{source_execution_id.value}/dex3_{document_id}/{safe_name}"
    if not storage.exists(key):
        return None
    try:
        raw = storage.retrieve_intermediate(key)
        env = json.loads(raw.decode("utf-8"))
        if not isinstance(env, dict):
            return None
        if env.get("checkpoint_version") != _CP_VERSION:
            return None
        if env.get("document_id") != document_id or env.get("source_sha256") != source_sha256:
            return None
        if env.get("config_fingerprint") != config_fingerprint:
            return None
        payload = env["payload"]
        if not isinstance(payload, dict) or canonical_sha256(payload) != env.get("payload_sha256"):
            return None
        res = _deserialize_ocr_page(payload)
        return None if res.status is OcrStatus.OCR_FAILED else res
    except (WorkoraError, ValueError, KeyError, TypeError):
        return None


def _run_ocr_on_page_image(
    *,
    document_id: str,
    source_sha256: str,
    page_number: int,
    image_path: Path,
    dpi: int | None,
    orientation: int | None,
    workspace: PageImageWorkspace,
    ocr_engine: OcrEngine,
    config: OcrConfig,
    deadline: float,
    apply_preprocess: bool,
) -> OcrPageResult:
    t0 = time.monotonic()
    cleanup_warnings: list[str] = []
    prep_meta: PreprocessingMetadata | None = None
    ocr_target = image_path
    proc_path: Path | None = None
    img_w = 0
    img_h = 0

    try:
        if apply_preprocess and image_path.suffix.lower() == ".png":
            gray = load_png_grayscale(
                image_path,
                max_width=config.max_image_width,
                max_height=config.max_image_height,
                max_pixels=config.max_image_pixels,
            )
            processed, prep_meta = preprocess_gray_image(
                gray, config.preprocessing, original_orientation=orientation
            )
            img_w, img_h = processed.width, processed.height
            proc_path = workspace.allocate_path(f"p{page_number:04d}_prep.png")
            save_png_grayscale(processed, proc_path)
            proc_sha, _ = workspace.register_file(proc_path)
            workspace.verify_file(proc_path, proc_sha)
            ocr_target = proc_path

        # Bounded selective retry ONLY for transient errors (e.g., TIMEOUT_ERROR).
        attempts = 0
        raw_out = None
        last_exc: WorkoraError | None = None
        while attempts <= config.max_retries:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise ProcessingError(
                    "Document OCR timeout exceeded.",
                    code=ErrorCode.TIMEOUT_ERROR,
                    customer_message="OCR processing exceeded the document time limit.",
                )
            eff_timeout = min(config.page_timeout_seconds, remaining)
            try:
                raw_out = ocr_engine.recognize(
                    ocr_target, language=config.language, timeout_seconds=eff_timeout
                )
                break
            except WorkoraError as exc:
                last_exc = exc
                if not exc.retryable or attempts >= config.max_retries:
                    raise
                attempts += 1
        if raw_out is None:
            assert_err = last_exc or ProcessingError(
                "OCR returned no output.", code=ErrorCode.OCR_EXECUTION_ERROR
            )
            raise assert_err

        if img_w == 0 or img_h == 0:
            if ocr_target.suffix.lower() == ".png":
                g_tmp = load_png_grayscale(
                    ocr_target,
                    max_width=config.max_image_width,
                    max_height=config.max_image_height,
                    max_pixels=config.max_image_pixels,
                )
                img_w, img_h = g_tmp.width, g_tmp.height

        blocks, lines = group_ocr_words(raw_out.words, page_number=page_number)
        conf = compute_confidence_summary(
            raw_out.words, low_word_threshold=config.low_word_confidence_threshold
        )
        qual, status, q_warnings = assess_ocr_quality(
            extracted_text=raw_out.extracted_text,
            words=raw_out.words,
            lines=lines,
            image_width_px=img_w,
            image_height_px=img_h,
            language=config.language,
            confidence=conf,
            config=config,
        )
        all_warnings = list(raw_out.warnings)
        if prep_meta is not None:
            all_warnings.extend(prep_meta.warnings)
        all_warnings.extend(q_warnings)
        if proc_path is not None:
            cw = workspace.remove_file(proc_path)
            if cw:
                all_warnings.append(cw)

        return OcrPageResult(
            document_id=document_id,
            source_sha256=source_sha256,
            page_number=page_number,
            provider=raw_out.provider,
            engine_version=raw_out.engine_version,
            language_config=config.language,
            image_width_px=img_w,
            image_height_px=img_h,
            dpi=dpi,
            extracted_text=raw_out.extracted_text,
            blocks=blocks,
            lines=lines,
            words=raw_out.words,
            chars=raw_out.chars,
            confidence=conf,
            preprocessing=prep_meta,
            quality=qual,
            status=status,
            duration_ms=monotonic_ms(t0),
            warnings=tuple(dict.fromkeys(all_warnings)),
            errors=(),
        )
    except WorkoraError as exc:
        if proc_path is not None:
            cw = workspace.remove_file(proc_path)
            if cw:
                cleanup_warnings.append(cw)
        err = PageExtractionError(
            code=exc.code,
            message=exc.customer_message,
            diagnostic=exc.message,
            retryable=exc.retryable,
        )
        return _failed_ocr_page(
            document_id=document_id,
            source_sha256=source_sha256,
            page_number=page_number,
            provider=ocr_engine.provider_name,
            language=config.language,
            error=err,
            duration_ms=monotonic_ms(t0),
            warnings=tuple(cleanup_warnings),
        )
    except Exception as exc:
        if proc_path is not None:
            cw = workspace.remove_file(proc_path)
            if cw:
                cleanup_warnings.append(cw)
        err = PageExtractionError(
            code=ErrorCode.OCR_EXECUTION_ERROR,
            message="An unexpected error occurred during page OCR.",
            diagnostic=f"{type(exc).__name__}",
            retryable=False,
        )
        return _failed_ocr_page(
            document_id=document_id,
            source_sha256=source_sha256,
            page_number=page_number,
            provider=ocr_engine.provider_name,
            language=config.language,
            error=err,
            duration_ms=monotonic_ms(t0),
            warnings=tuple(cleanup_warnings),
        )


def process_document_hybrid(
    document: DocumentValidationResult | DocumentMetadata,
    *,
    storage: LocalStorageBackend,
    dex2_result: PdfDocumentExtractionResult | None = None,
    config: OcrConfig | None = None,
    ocr_engine: OcrEngine | None = None,
    pdf_renderer: PdfPageRenderer | None = None,
    execution_id: ExecutionId | None = None,
    resume_from_execution_id: ExecutionId | None = None,
    cancel_event: threading.Event | None = None,
    measure_memory: bool = False,
) -> UnifiedDocumentExtractionResult:
    """Combine DEX-2 native extraction and selective DEX-3 OCR into a unified result."""
    meta = document.metadata if isinstance(document, DocumentValidationResult) else document
    validate_document_id(meta.document_id)
    validate_identifier(meta.job_id.value, label="job_id")
    if not meta.eligible_for_processing:
        raise InputError(
            f"Document '{meta.document_id}' is not eligible for extraction "
            f"(status={meta.status.value}).",
            code=ErrorCode.UNREADABLE_FILE,
            customer_message="Rejected or quarantined documents cannot enter OCR processing.",
        )
    if meta.storage_key is None or meta.sha256 is None:
        raise InputError(
            "Eligible document lacks storage key or SHA-256 digest.",
            code=ErrorCode.UNREADABLE_FILE,
        )

    active_cfg = config if config is not None else OcrConfig()
    active_exec = (
        execution_id
        if execution_id is not None
        else (meta.execution_id or ExecutionId.generate())
    )
    active_engine = ocr_engine if ocr_engine is not None else TesseractOcrEngine()
    active_renderer = pdf_renderer if pdf_renderer is not None else PyPdfium2Renderer()
    cfg_fp = canonical_sha256(active_cfg.to_canonical_dict())

    started = time.monotonic()
    deadline = started + active_cfg.document_timeout_seconds
    tracing_here = False
    if measure_memory and not tracemalloc.is_tracing():
        tracemalloc.start()
        tracing_here = True

    root = require_isolated_local_storage(storage, label="ocr_pipeline")
    tmp_base = root / "tmp" / meta.job_id.value / active_exec.value
    workspace = PageImageWorkspace(
        tmp_base,
        max_bytes=active_cfg.max_temp_disk_bytes,
        preserve=active_cfg.preserve_temp_images,
    )
    src_path = storage.resolve_internal_path(meta.storage_key)

    doc_warnings: list[str] = []
    doc_errors: list[PageExtractionError] = []
    resumed_pages: list[int] = []
    page_results_by_num: dict[int, UnifiedPageExtractionResult] = {}

    is_pdf = meta.detected_format is DocumentFormat.PDF
    if is_pdf and dex2_result is None:
        workspace.cleanup_all()
        raise InputError(
            "PDF hybrid processing requires a DEX-2 PdfDocumentExtractionResult.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    total_pages = (
        dex2_result.total_pages
        if is_pdf and dex2_result is not None
        else (meta.image_info.frame_count if meta.image_info is not None else 1)
    )
    native_map: dict[int, PageExtractionResult] = (
        {p.page_number: p for p in dex2_result.page_results}
        if is_pdf and dex2_result is not None
        else {}
    )

    work_items: list[tuple[int, HybridRouteDecision, str, PageExtractionResult | None]] = []
    for pnum in range(1, total_pages + 1):
        if is_pdf:
            n_page = native_map.get(pnum)
            if n_page is None:
                err = PageExtractionError(
                    ErrorCode.PDF_PARSE_ERROR,
                    "Native page result missing from DEX-2 output.",
                    f"Missing page {pnum} in dex2_result.",
                )
                doc_errors.append(err)
                page_results_by_num[pnum] = UnifiedPageExtractionResult(
                    document_id=meta.document_id,
                    source_sha256=meta.sha256,
                    page_number=pnum,
                    route_decision=HybridRouteDecision.EXTRACTION_FAILED,
                    route_reason="Missing DEX-2 page result.",
                    extraction_methods_used=(),
                    native_result=None,
                    ocr_result=None,
                    page_quality_status=OcrStatus.OCR_FAILED.value,
                    errors=(err,),
                )
                continue
            route, reason = route_page_for_ocr(n_page, active_cfg)
            needs_ocr = route in {
                HybridRouteDecision.OCR_REQUIRED,
                HybridRouteDecision.OCR_FALLBACK,
            } or (
                route is HybridRouteDecision.MIXED_CONTENT_REVIEW
                and active_cfg.run_ocr_on_mixed_pages
            )
            if not needs_ocr:
                page_results_by_num[pnum] = UnifiedPageExtractionResult(
                    document_id=meta.document_id,
                    source_sha256=meta.sha256,
                    page_number=pnum,
                    route_decision=route,
                    route_reason=reason,
                    extraction_methods_used=(
                        ("NATIVE_PDF_TEXT",)
                        if n_page.quality.char_count > 0
                        else ()
                    ),
                    native_result=n_page,
                    ocr_result=None,
                    page_quality_status=n_page.status.value,
                    warnings=n_page.warnings,
                    errors=n_page.errors,
                )
                if n_page.errors:
                    doc_errors.extend(n_page.errors)
                continue
            work_items.append((pnum, route, reason, n_page))
        else:
            work_items.append(
                (pnum, HybridRouteDecision.OCR_REQUIRED, "Standalone image requires OCR.", None)
            )

    def _execute_page(
        item: tuple[int, HybridRouteDecision, str, PageExtractionResult | None]
    ) -> tuple[int, UnifiedPageExtractionResult, bool]:
        pnum, route, reason, n_page = item
        if cancel_event is not None and cancel_event.is_set():
            err = PageExtractionError(
                ErrorCode.PROCESS_INTERRUPTED,
                "OCR cancelled before this page started.",
                "cancel_event set",
                retryable=True,
            )
            ocr_fail = _failed_ocr_page(
                document_id=meta.document_id,
                source_sha256=meta.sha256 or "",
                page_number=pnum,
                provider=active_engine.provider_name,
                language=active_cfg.language,
                error=err,
            )
            return (
                pnum,
                UnifiedPageExtractionResult(
                    document_id=meta.document_id,
                    source_sha256=meta.sha256 or "",
                    page_number=pnum,
                    route_decision=route,
                    route_reason=reason,
                    extraction_methods_used=(
                        ("NATIVE_PDF_TEXT",) if n_page and n_page.quality.char_count > 0 else ()
                    ),
                    native_result=n_page,
                    ocr_result=ocr_fail,
                    page_quality_status=OcrStatus.OCR_FAILED.value,
                    errors=(err,),
                ),
                False,
            )

        if resume_from_execution_id is not None and active_cfg.enable_checkpoints:
            cached = _load_ocr_checkpoint(
                storage,
                job_id=meta.job_id,
                source_execution_id=resume_from_execution_id,
                document_id=meta.document_id,
                source_sha256=meta.sha256 or "",
                config_fingerprint=cfg_fp,
                page_number=pnum,
            )
            if cached is not None:
                methods = (
                    ("NATIVE_PDF_TEXT", "LOCAL_OCR")
                    if n_page and n_page.quality.char_count > 0
                    else ("LOCAL_OCR",)
                )
                return (
                    pnum,
                    UnifiedPageExtractionResult(
                        document_id=meta.document_id,
                        source_sha256=meta.sha256 or "",
                        page_number=pnum,
                        route_decision=route,
                        route_reason=reason,
                        extraction_methods_used=methods,
                        native_result=n_page,
                        ocr_result=cached,
                        page_quality_status=cached.status.value,
                        warnings=cached.warnings,
                        errors=cached.errors,
                    ),
                    True,
                )

        rendered_path: Path | None = None
        cleanup_notes: list[str] = []
        try:
            if is_pdf:
                out_png = workspace.allocate_path(f"p{pnum:04d}_render.png")
                rendered = active_renderer.render_page(
                    src_path, pnum, out_png, dpi=active_cfg.dpi, config=active_cfg
                )
                rendered_path = rendered.image_path
                reg_sha, _ = workspace.register_file(rendered_path)
                workspace.verify_file(rendered_path, reg_sha)
                img_input = rendered_path
                dpi_val: int | None = rendered.dpi
                orient = None
                can_prep = True
            else:
                img_input = src_path
                dpi_val = None
                orient = meta.image_info.orientation if meta.image_info is not None else None
                can_prep = meta.detected_format is DocumentFormat.PNG

            ocr_res = _run_ocr_on_page_image(
                document_id=meta.document_id,
                source_sha256=meta.sha256 or "",
                page_number=pnum,
                image_path=img_input,
                dpi=dpi_val,
                orientation=orient,
                workspace=workspace,
                ocr_engine=active_engine,
                config=active_cfg,
                deadline=deadline,
                apply_preprocess=can_prep,
            )
        except WorkoraError as exc:
            err = PageExtractionError(
                code=exc.code,
                message=exc.customer_message,
                diagnostic=exc.message,
                retryable=exc.retryable,
            )
            ocr_res = _failed_ocr_page(
                document_id=meta.document_id,
                source_sha256=meta.sha256 or "",
                page_number=pnum,
                provider=active_engine.provider_name,
                language=active_cfg.language,
                error=err,
            )
        finally:
            if rendered_path is not None:
                cw = workspace.remove_file(rendered_path)
                if cw:
                    cleanup_notes.append(cw)

        if active_cfg.enable_checkpoints and ocr_res.status is not OcrStatus.OCR_FAILED:
            _save_ocr_checkpoint(
                storage,
                job_id=meta.job_id,
                execution_id=active_exec,
                document_id=meta.document_id,
                source_sha256=meta.sha256 or "",
                config_fingerprint=cfg_fp,
                page_result=ocr_res,
            )

        methods_used = (
            ("NATIVE_PDF_TEXT", "LOCAL_OCR")
            if n_page is not None and n_page.quality.char_count > 0
            else ("LOCAL_OCR",)
        )
        all_w = tuple(
            dict.fromkeys(
                [*(n_page.warnings if n_page else ()), *ocr_res.warnings, *cleanup_notes]
            )
        )
        return (
            pnum,
            UnifiedPageExtractionResult(
                document_id=meta.document_id,
                source_sha256=meta.sha256 or "",
                page_number=pnum,
                route_decision=route,
                route_reason=reason,
                extraction_methods_used=methods_used,
                native_result=n_page,
                ocr_result=ocr_res,
                page_quality_status=ocr_res.status.value,
                warnings=all_w,
                errors=ocr_res.errors,
            ),
            False,
        )

    try:
        workers = min(active_cfg.max_concurrency, max(len(work_items), 1))
        if workers <= 1 or len(work_items) <= 1:
            for item in work_items:
                pnum, unified_p, was_resumed = _execute_page(item)
                page_results_by_num[pnum] = unified_p
                if was_resumed:
                    resumed_pages.append(pnum)
                if unified_p.errors:
                    doc_errors.extend(unified_p.errors)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(_execute_page, item) for item in work_items]
                for fut in as_completed(futs):
                    pnum, unified_p, was_resumed = fut.result()
                    page_results_by_num[pnum] = unified_p
                    if was_resumed:
                        resumed_pages.append(pnum)
                    if unified_p.errors:
                        doc_errors.extend(unified_p.errors)
    finally:
        cleanup_err = workspace.cleanup_all()
        if cleanup_err:
            doc_warnings.append(cleanup_err)

    ordered = tuple(page_results_by_num[p] for p in sorted(page_results_by_num.keys()))
    native_only = tuple(
        p.page_number
        for p in ordered
        if p.route_decision is HybridRouteDecision.NATIVE_TEXT_SUFFICIENT
    )
    ocr_pages = tuple(p.page_number for p in ordered if p.ocr_result is not None)
    mixed_pages = tuple(
        p.page_number
        for p in ordered
        if p.route_decision is HybridRouteDecision.MIXED_CONTENT_REVIEW
    )
    blank_pages = tuple(
        p.page_number
        for p in ordered
        if p.route_decision is HybridRouteDecision.BLANK_OR_EMPTY
    )
    failed_pages = tuple(
        p.page_number
        for p in ordered
        if p.page_quality_status in {OcrStatus.OCR_FAILED.value, "EXTRACTION_FAILED"}
        or p.route_decision is HybridRouteDecision.EXTRACTION_FAILED
    )
    review_needed = any(
        p.page_quality_status in {OcrStatus.OCR_LOW_QUALITY.value, OcrStatus.REVIEW_REQUIRED.value}
        for p in ordered
    )

    if not ordered or (len(failed_pages) == total_pages and total_pages > 0):
        doc_status = DocumentExtractionStatus.EXTRACTION_FAILED
    elif failed_pages or len(ordered) < total_pages:
        doc_status = DocumentExtractionStatus.PARTIAL_EXTRACTION
        doc_warnings.append("One or more pages failed OCR or remained unprocessed.")
    elif review_needed:
        doc_status = DocumentExtractionStatus.REVIEW_REQUIRED
    elif any(
        p.page_quality_status
        in {OcrStatus.OCR_COMPLETED_WITH_WARNINGS.value, "EXTRACTED_WITH_WARNINGS"}
        for p in ordered
    ) or mixed_pages:
        doc_status = DocumentExtractionStatus.EXTRACTED_WITH_WARNINGS
    elif len(blank_pages) == total_pages:
        doc_status = DocumentExtractionStatus.NO_NATIVE_TEXT
    else:
        doc_status = DocumentExtractionStatus.EXTRACTED

    peak_mem: int | None = None
    if measure_memory and tracemalloc.is_tracing():
        _cur, peak_mem = tracemalloc.get_traced_memory()
        if tracing_here:
            tracemalloc.stop()

    duration_ms = monotonic_ms(started)
    _logger.info(
        "Hybrid document extraction completed.",
        extra=LogContext(
            component="document_extraction.ocr_pipeline",
            job_id=meta.job_id.value,
            execution_id=active_exec.value,
            event_name="hybrid_extracted",
        ).to_extra(
            document_id=meta.document_id,
            status=doc_status.value,
            total_pages=total_pages,
            native_only_pages=len(native_only),
            ocr_pages=len(ocr_pages),
            failed_pages=len(failed_pages),
            duration_ms=duration_ms,
        ),
    )

    return UnifiedDocumentExtractionResult(
        schema_version=OCR_SCHEMA_VERSION,
        document_id=meta.document_id,
        source_sha256=meta.sha256,
        source_filename=meta.original_filename,
        job_id=meta.job_id,
        execution_id=active_exec,
        config_version=active_cfg.config_version,
        status=doc_status,
        total_pages=total_pages,
        native_only_pages=native_only,
        ocr_processed_pages=ocr_pages,
        mixed_review_pages=mixed_pages,
        blank_pages=blank_pages,
        failed_pages=failed_pages,
        resumed_from_checkpoint_pages=tuple(sorted(resumed_pages)),
        page_results=ordered,
        warnings=tuple(dict.fromkeys(doc_warnings)),
        errors=tuple(doc_errors),
        duration_ms=duration_ms,
        peak_traced_memory_bytes=peak_mem,
        temp_disk_peak_bytes=workspace.peak_bytes,
    )
