"""DEX-5 invoice extraction pipeline orchestrating DEX-4 outputs into canonical records.

Does NOT perform arithmetic validation (DEX-6), tax verification, reconciliation, or UI.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import tracemalloc
from pathlib import Path
from typing import Any, Protocol

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.services.document_extraction.dex4_models import (
    DerivedDocument,
    LayoutElement,
    LayoutRegion,
    SourceDocumentAnalysis,
)
from workora_engine.services.document_extraction.dex5_header_extractors import (
    _element_region_map,
    extract_dates,
    extract_financial_amounts,
    extract_payment_info,
    extract_references,
    extract_vendor_and_buyer,
)
from workora_engine.services.document_extraction.dex5_line_items import extract_line_items
from workora_engine.services.document_extraction.dex5_models import (
    SUPPORTED_INVOICE_CATEGORIES,
    CanonicalInvoiceRecord,
    Dex5BatchExtractionResult,
    Dex5Config,
    Dex5ExtractionManifest,
    DocumentInfoSection,
    ExtractedField,
    ExtractionStatus,
    FieldStatus,
    VendorTemplate,
)
from workora_engine.services.document_extraction.extraction_models import PageExtractionError

_logger = get_logger("services.document_extraction.dex5_pipeline")


class LocalInvoiceExtractor(Protocol):
    """Optional local-only extraction provider protocol (disabled unless opted in)."""

    @property
    def model_name(self) -> str: ...

    @property
    def model_version(self) -> str: ...

    def suggest(
        self, derived: DerivedDocument, elements: tuple[LayoutElement, ...]
    ) -> dict[str, Any]: ...


def load_dex5_config(path: Path) -> Dex5Config:
    """Load and strictly validate a DEX-5 JSON configuration file."""
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported DEX-5 config extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "DEX-5 configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse DEX-5 config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(parsed, dict):
        raise ProcessingError(
            "DEX-5 config root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    defaults = Dex5Config()
    allowed = set(defaults.to_canonical_dict().keys())
    unknown = sorted(set(parsed.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown DEX-5 config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    templates_raw = parsed.get("vendor_templates", [])
    if not isinstance(templates_raw, list):
        raise ProcessingError(
            "vendor_templates must be a JSON list.", code=ErrorCode.CONFIGURATION_ERROR
        )
    templates: list[VendorTemplate] = []
    for item in templates_raw:
        if not isinstance(item, dict):
            raise ProcessingError(
                "Each vendor template must be a JSON object.", code=ErrorCode.CONFIGURATION_ERROR
            )
        aliases_raw = item.get("column_aliases", {})
        col_aliases = {str(k): tuple(str(x) for x in v) for k, v in aliases_raw.items()}
        templates.append(
            VendorTemplate(
                template_id=str(item["template_id"]),
                vendor_match_pattern=str(item["vendor_match_pattern"]),
                version=str(item.get("version", "1.0.0")),
                date_order=item.get("date_order"),
                number_locale=item.get("number_locale"),
                default_currency=item.get("default_currency"),
                column_aliases=col_aliases,
            )
        )

    col_raw = parsed.get("column_aliases")
    col_map = (
        {str(k): tuple(str(x) for x in v) for k, v in col_raw.items()}
        if isinstance(col_raw, dict)
        else defaults.column_aliases
    )
    scalar_keys = allowed - {"vendor_templates", "column_aliases"}
    kwargs: dict[str, Any] = {k: parsed.get(k, getattr(defaults, k)) for k in scalar_keys}
    return Dex5Config(vendor_templates=tuple(templates), column_aliases=col_map, **kwargs)


def _select_vendor_template(
    elements: tuple[LayoutElement, ...], templates: tuple[VendorTemplate, ...]
) -> VendorTemplate | None:
    if not templates or not elements:
        return None
    sample_text = "\n".join(el.text for el in elements[:20])
    for tpl in templates:
        if re.search(tpl.vendor_match_pattern, sample_text, re.IGNORECASE):
            return tpl
    return None


def _deterministic_extraction_id(source_sha256: str, derived_id: str, rules_v: str) -> str:
    seed = f"{source_sha256}:{derived_id}:{rules_v}"
    return f"ext_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]}"


def extract_invoice_record(
    derived: DerivedDocument,
    analysis: SourceDocumentAnalysis,
    *,
    config: Dex5Config,
    ml_extractor: LocalInvoiceExtractor | None = None,
) -> CanonicalInvoiceRecord:
    """Extract a canonical invoice/credit/debit note record from one DEX-4 `DerivedDocument`."""
    page_set = set(derived.page_numbers)
    pages = [p for p in analysis.pages if p.page_number in page_set]
    elements = tuple(el for p in pages for el in p.elements)
    regions: list[LayoutRegion] = [r for p in pages for r in p.regions]
    region_map = _element_region_map(regions)

    if config.enable_ml_extractor and ml_extractor is None:
        raise ProcessingError(
            "enable_ml_extractor=True requires a registered local ml_extractor.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    ext_id = _deterministic_extraction_id(
        derived.source_sha256, derived.derived_document_id, config.rules_version
    )
    doc_type = derived.classification.document_type
    template = _select_vendor_template(elements, config.vendor_templates)
    warnings: list[str] = list(derived.warnings)
    errors: list[PageExtractionError] = list(derived.errors)
    review_reasons: list[str] = []

    if not elements:
        warnings.append("No extracted text elements available; all invoice fields remain MISSING.")

    refs = extract_references(elements, region_map, config, template)
    dates = extract_dates(elements, region_map, config, template)
    vendor, buyer, vb_warns = extract_vendor_and_buyer(derived, elements, region_map, config, template)  # noqa: E501
    warnings.extend(vb_warns)
    amounts, tax_entries, amt_warns = extract_financial_amounts(
        elements, region_map, doc_type, config, template
    )
    warnings.extend(amt_warns)
    payment = extract_payment_info(elements, region_map, config, template)
    line_items, li_warns = extract_line_items(
        derived,
        doc_currency=amounts.currency.value,
        config=config,
        template=template,
    )
    warnings.extend(li_warns)

    doc_info = DocumentInfoSection(
        document_id=derived.source_document_id,
        source_file_id=derived.source_file_id,
        derived_document_id=derived.derived_document_id,
        document_type=doc_type,
        document_reference=refs.invoice_number.value,
        extraction_id=ext_id,
        extraction_version=config.rules_version,
        schema_version=config.schema_version,
        source_page_count=len(derived.page_numbers),
    )

    # Assess document-level review flags honestly (no arithmetic validation performed!).
    all_header_fields: tuple[ExtractedField[Any], ...] = (
        refs.invoice_number,
        refs.purchase_order_number,
        dates.invoice_date,
        dates.due_date,
        vendor.vendor_name,
        buyer.buyer_name,
        amounts.currency,
        amounts.subtotal,
        amounts.tax_amount,
        amounts.total_amount,
    )
    ambiguous_or_review = [
        f.field_name
        for f in all_header_fields
        if f.review_required or f.status in {FieldStatus.AMBIGUOUS, FieldStatus.INVALID}
    ]
    if ambiguous_or_review:
        review_reasons.append(
            f"Header field(s) require review: {', '.join(ambiguous_or_review)}"
        )
    if any(li.review_required for li in line_items):
        review_reasons.append("One or more extracted line items require manual review.")
    if derived.review_required:
        review_reasons.append("Upstream DEX-4 classification/boundary flagged for review.")
    if amounts.total_amount.status is FieldStatus.MISSING:
        review_reasons.append("Invoice total amount could not be extracted.")
    if refs.invoice_number.status is FieldStatus.MISSING:
        review_reasons.append("Invoice reference number could not be extracted.")

    review_req = bool(review_reasons)
    if not elements and errors:
        status = ExtractionStatus.FAILED
    elif not elements:
        status = ExtractionStatus.PARTIAL
    elif errors:
        status = ExtractionStatus.PARTIAL
    elif review_req:
        status = ExtractionStatus.REVIEW_REQUIRED
    elif warnings or any(f.status is FieldStatus.EXTRACTED_WITH_WARNING for f in all_header_fields):
        status = ExtractionStatus.EXTRACTED_WITH_WARNINGS
    else:
        status = ExtractionStatus.EXTRACTED

    return CanonicalInvoiceRecord(
        document_info=doc_info,
        vendor_info=vendor,
        buyer_info=buyer,
        references=refs,
        dates=dates,
        financials=amounts,
        tax_entries=tax_entries,
        payment_info=payment,
        line_items=line_items,
        extraction_status=status,
        review_required=review_req,
        review_reasons=tuple(dict.fromkeys(review_reasons)),
        warnings=tuple(dict.fromkeys(warnings)),
        errors=tuple(errors),
        vendor_template_id=template.template_id if template is not None else None,
        source_sha256=derived.source_sha256,
        page_numbers=derived.page_numbers,
    )


def extract_documents_dex5(
    analysis: SourceDocumentAnalysis,
    *,
    config: Dex5Config | None = None,
    ml_extractor: LocalInvoiceExtractor | None = None,
    measure_memory: bool = False,
) -> Dex5BatchExtractionResult:
    """Extract canonical invoice records for supported document types in a DEX-4 bundle."""
    active_cfg = config if config is not None else Dex5Config()
    if active_cfg.enable_ml_extractor and ml_extractor is None:
        raise ProcessingError(
            "enable_ml_extractor=True requires a registered local ml_extractor.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    started = time.monotonic()
    tracing_here = False
    if measure_memory and not tracemalloc.is_tracing():
        tracemalloc.start()
        tracing_here = True

    records: list[CanonicalInvoiceRecord] = []
    non_invoices: list[dict[str, Any]] = []
    batch_warnings: list[str] = []
    batch_errors: list[PageExtractionError] = list(analysis.errors)
    failed_count = 0

    for derived in analysis.derived_documents:
        doc_type = derived.classification.document_type
        if doc_type not in SUPPORTED_INVOICE_CATEGORIES:
            non_invoices.append(
                {
                    "derived_document_id": derived.derived_document_id,
                    "source_document_id": derived.source_document_id,
                    "document_type": doc_type.value,
                    "classification_status": derived.classification.status.value,
                    "page_numbers": list(derived.page_numbers),
                    "reason": "Document category is not an invoice/credit/debit note; skipped.",
                }
            )
            continue
        try:
            rec = extract_invoice_record(
                derived, analysis, config=active_cfg, ml_extractor=ml_extractor
            )
            records.append(rec)
            if rec.extraction_status is ExtractionStatus.FAILED:
                failed_count += 1
        except Exception as exc:
            failed_count += 1
            err = PageExtractionError(
                ErrorCode.UNEXPECTED_ERROR,
                "Unexpected error while extracting derived document.",
                f"{type(exc).__name__}",
            )
            batch_errors.append(err)

    peak_mem: int | None = None
    if measure_memory and tracemalloc.is_tracing():
        _cur, peak_mem = tracemalloc.get_traced_memory()
        if tracing_here:
            tracemalloc.stop()

    duration_ms = int((time.monotonic() - started) * 1000)
    ext_id = _deterministic_extraction_id(
        analysis.source_sha256, analysis.source_document_id, active_cfg.rules_version
    )
    manifest = Dex5ExtractionManifest(
        extraction_id=ext_id,
        source_file_id=analysis.source_file_id,
        source_document_id=analysis.source_document_id,
        source_sha256=analysis.source_sha256,
        derived_document_count=len(analysis.derived_documents),
        extracted_invoice_count=len(records),
        skipped_non_invoice_count=len(non_invoices),
        failed_count=failed_count,
        rules_version=active_cfg.rules_version,
        schema_version=active_cfg.schema_version,
        duration_ms=duration_ms,
        peak_traced_memory_bytes=peak_mem,
    )

    # Zero sensitive financial values or bank details in routine logs!
    _logger.info(
        "DEX-5 invoice extraction completed.",
        extra=LogContext(
            component="document_extraction.dex5_pipeline",
            job_id=analysis.job_id.value,
            execution_id=analysis.execution_id.value,
            event_name="dex5_extracted",
        ).to_extra(
            document_id=analysis.source_document_id,
            extracted_invoices=len(records),
            skipped_non_invoices=len(non_invoices),
            failed_count=failed_count,
            duration_ms=duration_ms,
        ),
    )

    return Dex5BatchExtractionResult(
        manifest=manifest,
        records=tuple(records),
        non_invoice_summaries=tuple(non_invoices),
        warnings=tuple(dict.fromkeys(batch_warnings)),
        errors=tuple(batch_errors),
    )
