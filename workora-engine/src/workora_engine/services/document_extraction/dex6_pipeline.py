"""DEX-6 validation orchestrator and strict JSON configuration loader."""

from __future__ import annotations

import hashlib
import json
import time
import tracemalloc
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import date
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.services.document_extraction.dex5_models import (
    CanonicalInvoiceRecord,
    Dex5BatchExtractionResult,
)
from workora_engine.services.document_extraction.dex6_integrity_and_scoring import (
    assess_quality_and_review,
    build_exceptions,
    detect_duplicate_indicators,
)
from workora_engine.services.document_extraction.dex6_models import (
    CreditSignConvention,
    Dex6BatchValidationResult,
    Dex6Config,
    DiscountMode,
    DocumentValidationReport,
    FinancialCalculationProfile,
    RoundingPolicy,
    TaxPricingMode,
    ValidationOverallStatus,
    parse_config_decimal,
)
from workora_engine.services.document_extraction.dex6_rules_fields import (
    validate_cross_field_consistency,
    validate_currency_and_signs,
    validate_dates_and_references,
    validate_fields_and_evidence,
)
from workora_engine.services.document_extraction.dex6_rules_financial import (
    validate_financial_totals,
    validate_line_items,
    validate_tax_consistency,
)
from workora_engine.services.document_extraction.extraction_models import PageExtractionError

_logger = get_logger("services.document_extraction.dex6_pipeline")


def _det_run_id(seed_text: str) -> str:
    return f"val_{hashlib.sha256(seed_text.encode('utf-8')).hexdigest()[:24]}"


def load_dex6_config(path: Path) -> Dex6Config:
    """Load and strictly validate a DEX-6 JSON config (no arbitrary code execution)."""
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported DEX-6 config extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "DEX-6 configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse DEX-6 config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(parsed, dict):
        raise ProcessingError(
            "DEX-6 config root must be a JSON object.", code=ErrorCode.CONFIGURATION_ERROR
        )

    defaults = Dex6Config()
    allowed = set(defaults.to_canonical_dict().keys())
    unknown = sorted(set(parsed.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown DEX-6 config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    # Parse RoundingPolicy
    rp = defaults.rounding_policy
    if "rounding_policy" in parsed:
        rp_raw = parsed["rounding_policy"]
        if not isinstance(rp_raw, dict):
            raise ProcessingError(
                "rounding_policy must be an object.", code=ErrorCode.CONFIGURATION_ERROR
            )
        rp = RoundingPolicy(
            rounding_method=str(rp_raw.get("rounding_method", rp.rounding_method)),
            default_currency_decimals=int(
                rp_raw.get("default_currency_decimals", rp.default_currency_decimals)
            ),
            currency_decimals={
                str(k).upper(): int(v)
                for k, v in rp_raw.get("currency_decimals", rp.currency_decimals).items()
            },
            line_tolerance=parse_config_decimal(
                rp_raw.get("line_tolerance", rp.line_tolerance), "rounding_policy.line_tolerance"
            ),
            invoice_tolerance=parse_config_decimal(
                rp_raw.get("invoice_tolerance", rp.invoice_tolerance),
                "rounding_policy.invoice_tolerance",
            ),
            tax_tolerance=parse_config_decimal(
                rp_raw.get("tax_tolerance", rp.tax_tolerance), "rounding_policy.tax_tolerance"
            ),
        )

    # Parse FinancialCalculationProfile
    cp = defaults.calculation_profile
    if "calculation_profile" in parsed:
        cp_raw = parsed["calculation_profile"]
        if not isinstance(cp_raw, dict):
            raise ProcessingError(
                "calculation_profile must be an object.", code=ErrorCode.CONFIGURATION_ERROR
            )
        try:
            cp = FinancialCalculationProfile(
                profile_id=str(cp_raw.get("profile_id", cp.profile_id)),
                tax_pricing_mode=TaxPricingMode(
                    cp_raw.get("tax_pricing_mode", cp.tax_pricing_mode.value)
                ),
                discount_mode=DiscountMode(cp_raw.get("discount_mode", cp.discount_mode.value)),
                credit_sign_convention=CreditSignConvention(
                    cp_raw.get("credit_sign_convention", cp.credit_sign_convention.value)
                ),
                allow_missing_quantity_for_services=bool(
                    cp_raw.get(
                        "allow_missing_quantity_for_services",
                        cp.allow_missing_quantity_for_services,
                    )
                ),
                withholding_deducts_from_total=bool(
                    cp_raw.get(
                        "withholding_deducts_from_total", cp.withholding_deducts_from_total
                    )
                ),
                include_shipping_in_total=bool(
                    cp_raw.get("include_shipping_in_total", cp.include_shipping_in_total)
                ),
                include_other_charges_in_total=bool(
                    cp_raw.get(
                        "include_other_charges_in_total", cp.include_other_charges_in_total
                    )
                ),
                include_rounding_in_total=bool(
                    cp_raw.get("include_rounding_in_total", cp.include_rounding_in_total)
                ),
            )
        except ValueError as exc:
            raise ProcessingError(
                f"Invalid enum value in calculation_profile: {exc}",
                code=ErrorCode.CONFIGURATION_ERROR,
            ) from exc

    req_map = defaults.required_fields_by_doc_type
    if "required_fields_by_doc_type" in parsed:
        raw_req = parsed["required_fields_by_doc_type"]
        if not isinstance(raw_req, dict):
            raise ProcessingError(
                "required_fields_by_doc_type must be an object.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        req_map = {str(k): tuple(str(x) for x in v) for k, v in raw_req.items()}

    currencies = (
        frozenset(str(c).upper() for c in parsed["supported_currencies"])
        if "supported_currencies" in parsed
        else defaults.supported_currencies
    )
    tax_rates = (
        frozenset(
            parse_config_decimal(r, "configured_tax_rates") for r in parsed["configured_tax_rates"]
        )
        if "configured_tax_rates" in parsed
        else defaults.configured_tax_rates
    )
    weights = (
        {str(k): float(v) for k, v in parsed["dimension_weights"].items()}
        if "dimension_weights" in parsed
        else defaults.dimension_weights
    )
    dup_tol = parse_config_decimal(
        parsed.get("duplicate_amount_tolerance", defaults.duplicate_amount_tolerance),
        "duplicate_amount_tolerance",
    )

    passthrough_keys = (
        "validation_version",
        "config_version",
        "require_po_for_invoice",
        "require_original_ref_for_credit_note",
        "require_tax_amount_when_subtotal_and_total_differ",
        "tax_profile_configured",
        "min_coverage_checks",
        "pass_score_threshold",
        "warning_score_threshold",
        "allow_due_before_invoice_date",
        "max_future_invoice_days",
        "max_invoice_age_days",
        "enable_duplicate_detection",
        "max_concurrency",
        "validation_timeout_seconds",
        "mask_sensitive_in_outputs",
    )
    kwargs: dict[str, Any] = {k: parsed.get(k, getattr(defaults, k)) for k in passthrough_keys}
    return Dex6Config(
        required_fields_by_doc_type=req_map,
        calculation_profile=cp,
        rounding_policy=rp,
        supported_currencies=currencies,
        configured_tax_rates=tax_rates,
        dimension_weights=weights,
        duplicate_amount_tolerance=dup_tol,
        **kwargs,
    )


def validate_invoice_record(
    record: CanonicalInvoiceRecord,
    *,
    config: Dex6Config | None = None,
    duplicate_peers: Sequence[CanonicalInvoiceRecord] = (),
    reference_today: date | None = None,
    measure_memory: bool = False,
) -> DocumentValidationReport:
    """Independently validate one immutable DEX-5 `CanonicalInvoiceRecord`."""
    active_cfg = config if config is not None else Dex6Config()
    started = time.monotonic()
    tracing_here = False
    if measure_memory and not tracemalloc.is_tracing():
        tracemalloc.start()
        tracing_here = True

    run_id = _det_run_id(
        f"{record.document_info.extraction_id}:{active_cfg.validation_version}:"
        f"{active_cfg.config_version}:{active_cfg.calculation_profile.profile_id}"
    )

    field_results, evidence_checks = validate_fields_and_evidence(record, active_cfg)
    date_ref_checks = validate_dates_and_references(
        record, active_cfg, reference_today=reference_today
    )
    cur_sign_checks = validate_currency_and_signs(record, active_cfg)
    cross_checks = validate_cross_field_consistency(record, active_cfg)
    line_results, line_order_checks = validate_line_items(record, active_cfg)
    tax_checks = validate_tax_consistency(record, active_cfg)
    fin_checks = validate_financial_totals(record, active_cfg)
    dup_indicators = detect_duplicate_indicators(record, duplicate_peers, active_cfg)

    all_header_checks = (
        list(evidence_checks)
        + list(date_ref_checks)
        + list(cur_sign_checks)
        + list(cross_checks)
        + list(line_order_checks)
        + list(tax_checks)
        + list(fin_checks)
    )
    exceptions = build_exceptions(
        record, field_results, all_header_checks, line_results, dup_indicators
    )
    quality, review_rec, review_reasons = assess_quality_and_review(
        record,
        field_results,
        fin_checks,
        tax_checks,
        line_results,
        date_ref_checks,
        cur_sign_checks,
        list(cross_checks) + list(evidence_checks) + list(line_order_checks),
        dup_indicators,
        exceptions,
        active_cfg,
    )

    warnings: list[str] = []
    if record.warnings:
        warnings.extend(record.warnings)
    if not active_cfg.tax_profile_configured:
        warnings.append(
            "No jurisdiction tax profile configured; tax checks verify internal math only."
        )

    peak_mem: int | None = None
    if measure_memory and tracemalloc.is_tracing():
        _cur, peak_mem = tracemalloc.get_traced_memory()
        if tracing_here:
            tracemalloc.stop()

    duration_ms = int((time.monotonic() - started) * 1000)

    # Zero sensitive financial or bank/IBAN values in routine logs!
    _logger.info(
        "DEX-6 document validation completed.",
        extra=LogContext(
            component="document_extraction.dex6_pipeline",
            event_name="dex6_validated_document",
        ).to_extra(
            document_id=record.document_info.document_id,
            extraction_id=record.document_info.extraction_id,
            validation_run_id=run_id,
            final_status=quality.overall_status.value,
            review_recommendation=review_rec.value,
            exception_count=len(exceptions),
            duration_ms=duration_ms,
        ),
    )

    return DocumentValidationReport(
        document_id=record.document_info.document_id,
        derived_document_id=record.document_info.derived_document_id,
        extraction_id=record.document_info.extraction_id,
        validation_run_id=run_id,
        validation_version=active_cfg.validation_version,
        config_version=active_cfg.config_version,
        calculation_profile_id=active_cfg.calculation_profile.profile_id,
        document_type=record.document_info.document_type.value,
        field_results=field_results,
        financial_checks=fin_checks,
        tax_checks=tax_checks,
        line_item_results=line_results,
        cross_field_checks=tuple(list(cross_checks) + list(evidence_checks)),
        date_reference_checks=date_ref_checks,
        currency_sign_checks=cur_sign_checks,
        duplicate_indicators=dup_indicators,
        exceptions=exceptions,
        quality_assessment=quality,
        review_recommendation=review_rec,
        review_reasons=review_reasons,
        warnings=tuple(dict.fromkeys(warnings)),
        system_errors=(),
        final_status=quality.overall_status,
        duration_ms=duration_ms,
        peak_traced_memory_bytes=peak_mem,
    )


def validate_documents_dex6(
    extraction_result: Dex5BatchExtractionResult | None,
    *,
    config: Dex6Config | None = None,
    extra_reference_records: Sequence[CanonicalInvoiceRecord] = (),
    reference_today: date | None = None,
    measure_memory: bool = False,
) -> Dex6BatchValidationResult:
    """Validate all extracted DEX-5 invoice records with bounded concurrency & error isolation."""
    if extraction_result is None:
        raise ProcessingError(
            "DEX-6 requires a non-None Dex5BatchExtractionResult.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )

    active_cfg = config if config is not None else Dex6Config()
    started = time.monotonic()
    tracing_here = False
    if measure_memory and not tracemalloc.is_tracing():
        tracemalloc.start()
        tracing_here = True

    records = extraction_result.records
    peers = tuple(records) + tuple(extra_reference_records)
    reports: list[DocumentValidationReport] = []
    batch_warnings: list[str] = []
    sys_errors: list[PageExtractionError] = []

    if not records:
        batch_warnings.append("No extracted invoice records present in DEX-5 result.")

    def _run_one(rec: CanonicalInvoiceRecord) -> DocumentValidationReport:
        return validate_invoice_record(
            rec,
            config=active_cfg,
            duplicate_peers=peers,
            reference_today=reference_today,
        )

    if active_cfg.max_concurrency <= 1 or len(records) <= 1:
        for rec in records:
            try:
                reports.append(_run_one(rec))
            except Exception as exc:
                sys_errors.append(
                    PageExtractionError(
                        ErrorCode.UNEXPECTED_ERROR,
                        "Unexpected system error during document validation.",
                        f"{type(exc).__name__}",
                    )
                )
    else:
        with ThreadPoolExecutor(max_workers=active_cfg.max_concurrency) as pool:
            futures = [(rec, pool.submit(_run_one, rec)) for rec in records]
            for _rec, fut in futures:
                try:
                    reports.append(fut.result(timeout=active_cfg.validation_timeout_seconds))
                except FutureTimeoutError:
                    sys_errors.append(
                        PageExtractionError(
                            ErrorCode.TIMEOUT_ERROR,
                            "Document validation exceeded configured timeout.",
                            f"timeout={active_cfg.validation_timeout_seconds}s",
                        )
                    )
                except Exception as exc:
                    sys_errors.append(
                        PageExtractionError(
                            ErrorCode.UNEXPECTED_ERROR,
                            "Unexpected system error during document validation.",
                            f"{type(exc).__name__}",
                        )
                    )

    if sys_errors:
        batch_warnings.append(
            f"{len(sys_errors)} record(s) encountered system errors during validation; "
            "completed reports preserved separately."
        )

    peak_mem: int | None = None
    if measure_memory and tracemalloc.is_tracing():
        _cur, peak_mem = tracemalloc.get_traced_memory()
        if tracing_here:
            tracemalloc.stop()

    duration_ms = int((time.monotonic() - started) * 1000)
    batch_run_id = _det_run_id(
        f"batch:{extraction_result.manifest.extraction_id}:"
        f"{active_cfg.validation_version}:{active_cfg.config_version}:{len(records)}"
    )

    _logger.info(
        "DEX-6 batch validation completed.",
        extra=LogContext(
            component="document_extraction.dex6_pipeline",
            event_name="dex6_validated_batch",
        ).to_extra(
            batch_run_id=batch_run_id,
            report_count=len(reports),
            system_error_count=len(sys_errors),
            failed_count=sum(
                1 for r in reports if r.final_status is ValidationOverallStatus.FAILED
            ),
            duration_ms=duration_ms,
        ),
    )

    return Dex6BatchValidationResult(
        batch_run_id=batch_run_id,
        validation_version=active_cfg.validation_version,
        config_version=active_cfg.config_version,
        duplicate_scope="BATCH_ONLY",
        reports=tuple(reports),
        batch_warnings=tuple(dict.fromkeys(batch_warnings)),
        system_errors=tuple(sys_errors),
        duration_ms=duration_ms,
        peak_traced_memory_bytes=peak_mem,
    )
