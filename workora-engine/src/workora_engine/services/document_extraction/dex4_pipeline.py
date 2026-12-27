"""DEX-4 orchestration pipeline integrating DEX-2/DEX-3 into DEX-5 output contracts.

Does NOT perform invoice header/line-item extraction, tax math, or reconciliation.
"""

from __future__ import annotations

import json
import time
import tracemalloc
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, ProcessingError, WorkoraError
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.services.document_extraction.classifier import (
    LocalMlClassifier,
    classify_elements,
)
from workora_engine.services.document_extraction.dex4_models import (
    DEX4_SCHEMA_VERSION,
    ClassificationRule,
    ClassificationStatus,
    Dex4Config,
    DocumentCategory,
    LayoutStatus,
    PageLayoutResult,
    SourceDocumentAnalysis,
)
from workora_engine.services.document_extraction.extraction_models import (
    PageExtractionError,
    PageExtractionResult,
    PdfDocumentExtractionResult,
)
from workora_engine.services.document_extraction.layout_analysis import (
    build_layout_elements,
    compute_page_layout_status,
    detect_repeated_headers_and_footers,
    extract_page_number_label,
    identify_page_regions,
)
from workora_engine.services.document_extraction.ocr_models import (
    OcrPageResult,
    UnifiedDocumentExtractionResult,
)
from workora_engine.services.document_extraction.segmentation import detect_boundaries_and_segment
from workora_engine.services.document_extraction.table_structure import (
    detect_page_tables,
    link_multipage_tables,
)

_logger = get_logger("services.document_extraction.dex4_pipeline")


def load_dex4_config(path: Path) -> Dex4Config:
    """Load and strictly validate a DEX-4 JSON configuration file."""
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported DEX-4 config extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "DEX-4 configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse DEX-4 config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(parsed, dict):
        raise ProcessingError(
            "DEX-4 config root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    defaults = Dex4Config()
    allowed = set(defaults.to_canonical_dict().keys())
    unknown = sorted(set(parsed.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown DEX-4 config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    rules_raw = parsed.get("custom_rules", [])
    if not isinstance(rules_raw, list):
        raise ProcessingError(
            "custom_rules must be a JSON list.", code=ErrorCode.CONFIGURATION_ERROR
        )
    custom_rules: list[ClassificationRule] = []
    for item in rules_raw:
        if not isinstance(item, dict):
            raise ProcessingError(
                "Each custom rule must be a JSON object.", code=ErrorCode.CONFIGURATION_ERROR
            )
        custom_rules.append(
            ClassificationRule(
                rule_id=str(item["rule_id"]),
                category=DocumentCategory(str(item["category"]).upper()),
                pattern=str(item["pattern"]),
                signal_type=str(item.get("signal_type", "TERMINOLOGY")).upper(),
                weight=float(item["weight"]),
                is_strong=bool(item.get("is_strong", False)),
                requires_top_band=bool(item.get("requires_top_band", False)),
                case_sensitive=bool(item.get("case_sensitive", False)),
            )
        )

    scalar_keys = allowed - {"custom_rules"}
    kwargs: dict[str, Any] = {k: parsed.get(k, getattr(defaults, k)) for k in scalar_keys}
    return Dex4Config(custom_rules=tuple(custom_rules), **kwargs)


def _extract_inputs(
    source: UnifiedDocumentExtractionResult | PdfDocumentExtractionResult,
) -> tuple[
    str,
    str,
    str | None,
    JobId,
    ExecutionId,
    int,
    list[tuple[int, PageExtractionResult | None, OcrPageResult | None, bool, tuple[PageExtractionError, ...]]],  # noqa: E501
]:
    if isinstance(source, UnifiedDocumentExtractionResult):
        pages_in = [
            (
                p.page_number,
                p.native_result,
                p.ocr_result,
                p.ocr_result is not None
                and (
                    p.native_result is None
                    or p.native_result.quality.char_count == 0
                    or p.route_decision.value == "OCR_FALLBACK"
                ),
                p.errors,
            )
            for p in source.page_results
        ]
        return (
            source.document_id,
            source.source_sha256,
            source.source_filename,
            source.job_id,
            source.execution_id,
            source.total_pages,
            pages_in,
        )
    # Direct DEX-2 PdfDocumentExtractionResult
    exec_id = source.execution_id or ExecutionId.generate()
    pages_in = [
        (p.page_number, p, None, False, p.errors)
        for p in source.page_results
    ]
    return (
        source.document_id,
        source.source_sha256,
        source.source_filename,
        source.job_id,
        exec_id,
        source.total_pages,
        pages_in,
    )


def analyze_document_dex4(
    source: UnifiedDocumentExtractionResult | PdfDocumentExtractionResult,
    *,
    source_file_id: str | None = None,
    config: Dex4Config | None = None,
    ml_classifier: LocalMlClassifier | None = None,
    measure_memory: bool = False,
) -> SourceDocumentAnalysis:
    """Classify, analyze layout/tables, and segment a DEX-2 or DEX-3 extraction result."""
    active_cfg = config if config is not None else Dex4Config()
    if active_cfg.enable_ml_classifier and ml_classifier is None:
        raise ProcessingError(
            "enable_ml_classifier=True requires a registered local ml_classifier.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    doc_id, src_sha, src_name, job_id, exec_id, total_pages, pages_in = _extract_inputs(source)
    if total_pages > active_cfg.max_pages or len(pages_in) > active_cfg.max_pages:
        raise ProcessingError(
            f"Document page count ({max(total_pages, len(pages_in))}) exceeds max_pages "
            f"({active_cfg.max_pages}).",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )

    started = time.monotonic()
    tracing_here = False
    if measure_memory and not tracemalloc.is_tracing():
        tracemalloc.start()
        tracing_here = True

    doc_warnings: list[str] = []
    doc_errors: list[PageExtractionError] = []
    file_id = source_file_id or doc_id

    # Pass 1: build normalized elements & detect tables per page (isolated errors).
    stage1_pages: dict[int, dict[str, Any]] = {}
    tables_by_page: dict[int, tuple[Any, ...]] = {}
    for pnum, n_page, o_page, use_ocr, p_errs in sorted(pages_in, key=lambda x: x[0]):
        p_warnings: list[str] = []
        errs = list(p_errs)
        page_failed = bool(p_errs) and (
            (n_page is None or not n_page.text_blocks) and (o_page is None or not o_page.lines)
        )
        try:
            (
                elems,
                w_pt,
                h_pt,
                rot_deg,
                prov,
                r_mode,
                el_warns,
            ) = build_layout_elements(
                page_number=pnum,
                native_page=n_page,
                ocr_page=o_page,
                use_ocr_primary=use_ocr,
                config=active_cfg,
            )
            p_warnings.extend(el_warns)
            geom_ok = w_pt > 0.0 and h_pt > 0.0
            if not geom_ok:
                errs.append(
                    PageExtractionError(
                        ErrorCode.LAYOUT_ANALYSIS_ERROR,
                        "Invalid page geometry (non-positive dimensions).",
                        f"width={w_pt}, height={h_pt}",
                    )
                )
            try:
                p_tables, t_warns = detect_page_tables(
                    page_number=pnum,
                    native_page=n_page,
                    ocr_page=o_page,
                    use_ocr_primary=use_ocr,
                    config=active_cfg,
                )
                p_warnings.extend(t_warns)
            except WorkoraError as exc:
                p_tables = ()
                errs.append(
                    PageExtractionError(exc.code, exc.customer_message, exc.message, exc.retryable)
                )
            tables_by_page[pnum] = p_tables
            stage1_pages[pnum] = {
                "elements": elems,
                "width_pt": w_pt,
                "height_pt": h_pt,
                "rotation_deg": rot_deg,
                "provenance": prov,
                "reading_order_mode": r_mode,
                "warnings": p_warnings,
                "errors": errs,
                "page_failed": page_failed,
                "geom_ok": geom_ok,
            }
        except Exception as exc:
            errs.append(
                PageExtractionError(
                    ErrorCode.LAYOUT_ANALYSIS_ERROR,
                    "Unexpected layout analysis error on page.",
                    f"{type(exc).__name__}",
                )
            )
            tables_by_page[pnum] = ()
            stage1_pages[pnum] = {
                "elements": (),
                "width_pt": 0.0,
                "height_pt": 0.0,
                "rotation_deg": 0,
                "provenance": "NONE",
                "reading_order_mode": "EMPTY",
                "warnings": p_warnings,
                "errors": errs,
                "page_failed": True,
                "geom_ok": False,
            }

    # Pass 2: cross-page repeated header/footer & multi-page table continuation links.
    linked_tables_map, table_links = link_multipage_tables(tables_by_page)
    rep_headers, rep_footers = detect_repeated_headers_and_footers(
        [
            (pnum, info["elements"], info["height_pt"])
            for pnum, info in sorted(stage1_pages.items())
            if info["geom_ok"]
        ],
        header_band_ratio=active_cfg.header_band_ratio,
        footer_band_ratio=active_cfg.footer_band_ratio,
    )

    # Pass 3: region tagging & page-level classification.
    page_results: list[PageLayoutResult] = []
    for pnum in sorted(stage1_pages.keys()):
        info = stage1_pages[pnum]
        elems = info["elements"]
        p_tables = linked_tables_map.get(pnum, ())
        t_bboxes = tuple(t.bbox for t in p_tables)
        p_warnings = list(info["warnings"])
        p_errs_list = list(info["errors"])
        doc_errors.extend(p_errs_list)

        regions, r_warns = identify_page_regions(
            page_number=pnum,
            elements=elems,
            table_bboxes=t_bboxes,
            page_height=info["height_pt"],
            provenance=info["provenance"],
            repeated_headers=rep_headers,
            repeated_footers=rep_footers,
            config=active_cfg,
        )
        p_warnings.extend(r_warns)
        p_label = extract_page_number_label(elems)
        cls_res = classify_elements(
            elems,
            page_heights={pnum: info["height_pt"]},
            config=active_cfg,
            ml_classifier=ml_classifier,
        )
        l_status = compute_page_layout_status(
            elements=elems,
            regions=regions,
            page_error=info["page_failed"],
            geometry_valid=info["geom_ok"],
            reading_order_mode=info["reading_order_mode"],
            warnings=tuple(p_warnings),
        )
        page_results.append(
            PageLayoutResult(
                source_document_id=doc_id,
                source_sha256=src_sha,
                page_number=pnum,
                width_pt=info["width_pt"],
                height_pt=info["height_pt"],
                rotation_deg=info["rotation_deg"],
                provenance=info["provenance"],
                elements=elems,
                regions=regions,
                tables=p_tables,
                repeated_headers=tuple(sorted(rep_headers)),
                repeated_footers=tuple(sorted(rep_footers)),
                detected_page_number_label=p_label,
                classification=cls_res,
                layout_status=l_status,
                reading_order_mode=info["reading_order_mode"],
                warnings=tuple(dict.fromkeys(p_warnings)),
                errors=tuple(p_errs_list),
            )
        )

    # Pass 4: conservative multi-document segmentation & lineage.
    boundaries, derived_docs, is_mixed_bundle = detect_boundaries_and_segment(
        source_file_id=file_id,
        source_document_id=doc_id,
        source_sha256=src_sha,
        pages=tuple(page_results),
        table_links=table_links,
        config=active_cfg,
        ml_classifier=ml_classifier,
    )

    if not page_results:
        overall_cls = ClassificationStatus.FAILED
        overall_lay = LayoutStatus.FAILED
        doc_warnings.append("No extracted pages supplied to DEX-4.")
    else:
        cls_statuses = {d.classification.status for d in derived_docs}
        lay_statuses = {p.layout_status for p in page_results}
        if LayoutStatus.FAILED in lay_statuses and len(page_results) == sum(
            1 for p in page_results if p.layout_status is LayoutStatus.FAILED
        ):
            overall_lay = LayoutStatus.FAILED
        elif LayoutStatus.FAILED in lay_statuses or LayoutStatus.PARTIAL in lay_statuses:
            overall_lay = LayoutStatus.PARTIAL
        elif LayoutStatus.REVIEW_REQUIRED in lay_statuses or any(
            b.review_required for b in boundaries
        ):
            overall_lay = LayoutStatus.REVIEW_REQUIRED
        elif LayoutStatus.ANALYSED_WITH_WARNINGS in lay_statuses:
            overall_lay = LayoutStatus.ANALYSED_WITH_WARNINGS
        else:
            overall_lay = LayoutStatus.ANALYSED

        if ClassificationStatus.REVIEW_REQUIRED in cls_statuses or any(
            b.review_required for b in boundaries
        ):
            overall_cls = ClassificationStatus.REVIEW_REQUIRED
        elif ClassificationStatus.UNKNOWN in cls_statuses and len(cls_statuses) == 1:
            overall_cls = ClassificationStatus.UNKNOWN
        elif ClassificationStatus.CLASSIFIED_WITH_WARNINGS in cls_statuses or (
            ClassificationStatus.UNKNOWN in cls_statuses
        ):
            overall_cls = ClassificationStatus.CLASSIFIED_WITH_WARNINGS
        else:
            overall_cls = ClassificationStatus.CLASSIFIED

    peak_mem: int | None = None
    if measure_memory and tracemalloc.is_tracing():
        _cur, peak_mem = tracemalloc.get_traced_memory()
        if tracing_here:
            tracemalloc.stop()

    duration_ms = int((time.monotonic() - started) * 1000)
    _logger.info(
        "DEX-4 classification and layout analysis completed.",
        extra=LogContext(
            component="document_extraction.dex4_pipeline",
            job_id=job_id.value,
            execution_id=exec_id.value,
            event_name="dex4_analysed",
        ).to_extra(
            document_id=doc_id,
            derived_documents=len(derived_docs),
            classification_status=overall_cls.value,
            layout_status=overall_lay.value,
            total_pages=total_pages,
            duration_ms=duration_ms,
        ),
    )

    return SourceDocumentAnalysis(
        schema_version=DEX4_SCHEMA_VERSION,
        rules_version=active_cfg.rules_version,
        layout_version=active_cfg.layout_version,
        source_file_id=file_id,
        source_document_id=doc_id,
        source_sha256=src_sha,
        source_filename=src_name,
        job_id=job_id,
        execution_id=exec_id,
        total_pages=total_pages,
        pages=tuple(page_results),
        boundaries=boundaries,
        derived_documents=derived_docs,
        is_mixed_bundle=is_mixed_bundle,
        overall_classification_status=overall_cls,
        overall_layout_status=overall_lay,
        warnings=tuple(dict.fromkeys(doc_warnings)),
        errors=tuple(doc_errors),
        duration_ms=duration_ms,
        peak_traced_memory_bytes=peak_mem,
    )


def analyze_documents_batch(
    sources: Sequence[UnifiedDocumentExtractionResult | PdfDocumentExtractionResult],
    *,
    config: Dex4Config | None = None,
    ml_classifier: LocalMlClassifier | None = None,
) -> tuple[SourceDocumentAnalysis, ...]:
    """Process multiple documents with bounded concurrency (no shared mutable state)."""
    active_cfg = config if config is not None else Dex4Config()
    if len(sources) <= 1 or active_cfg.max_concurrency <= 1:
        return tuple(
            analyze_document_dex4(src, config=active_cfg, ml_classifier=ml_classifier)
            for src in sources
        )
    workers = min(active_cfg.max_concurrency, len(sources))
    out_by_idx: dict[int, SourceDocumentAnalysis] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {
            pool.submit(
                analyze_document_dex4, src, config=active_cfg, ml_classifier=ml_classifier
            ): idx
            for idx, src in enumerate(sources)
        }
        for fut in as_completed(futs):
            out_by_idx[futs[fut]] = fut.result()
    return tuple(out_by_idx[i] for i in range(len(sources)))
