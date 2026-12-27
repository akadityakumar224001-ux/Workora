"""Delivery eligibility policy enforcement & Decimal-safe consolidation (DEX-9).

Enforces:
- Zero silent inclusion of failed/rejected/unresolved-CRITICAL records in approved outputs.
- Zero silent discarding of excluded records (every document traceable).
- Zero implicit FX conversion (currency totals strictly grouped by `(invoice_type, currency)`).
- Credit-note semantics preserved verbatim (never flipped to positive invoices).
- Identifiers preserved as strings (leading zeros never stripped).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from workora_engine.services.document_extraction.dex6_models import (
    ValidationOverallStatus,
    mask_sensitive_value,
)
from workora_engine.services.document_extraction.dex7_models import (
    ReleaseEligibilityStatus,
    ReviewCaseStatus,
)
from workora_engine.services.document_extraction.dex9_models import (
    ConsolidatedDatasetBundle,
    DeliveryPolicy,
    Dex9DocumentInput,
    Dex9ExportConfig,
    ReleaseClassification,
    ReleaseDecisionRecord,
)

_ZERO = Decimal("0")


def _fmt_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, Decimal):
        return str(val)
    if isinstance(val, date):
        return val.isoformat()
    return str(val)


def _safe_id_val(val: str | None, *, sensitive: bool, include_sensitive: bool) -> str:
    if val is None:
        return ""
    if sensitive and not include_sensitive:
        return mask_sensitive_value(val) or ""
    return val


def classify_document_release(
    item: Dex9DocumentInput, config: Dex9ExportConfig
) -> tuple[ReleaseClassification, bool, bool, str]:
    """Classify one document and decide `(class, in_primary, in_review, reason)`.

    Never treats a review-completed record as approved unless the policy and release
    eligibility explicitly allow it.
    """
    rec = item.canonical_record
    rep = item.validation_report
    case = item.review_case

    if rec is None or item.processing_status in {"FAILED", "REJECTED", "CANCELLED"}:
        return (
            ReleaseClassification.REJECTED_OR_EXCLUDED,
            False,
            False,
            item.failure_reason or f"Document status '{item.processing_status}' excluded.",
        )

    has_corrections = case is not None and bool(case.corrections)
    if case is not None:
        if case.status is ReviewCaseStatus.REJECTED:
            return (
                ReleaseClassification.REJECTED_OR_EXCLUDED,
                False,
                False,
                "Human review rejected the document.",
            )
        if case.status in {ReviewCaseStatus.APPROVED, ReviewCaseStatus.CLOSED}:
            eligible = case.release_eligibility is ReleaseEligibilityStatus.ELIGIBLE_FOR_RELEASE_GATE  # noqa: E501
            if eligible:
                cls = (
                    ReleaseClassification.CORRECTED
                    if has_corrections
                    else ReleaseClassification.APPROVED_FOR_RELEASE
                )
                return cls, True, False, "Human review approved and release gate satisfied."
            if config.require_review_approval_for_reviewed:
                return (
                    ReleaseClassification.HUMAN_REVIEWED,
                    False,
                    True,
                    "Review completed but release gate was not satisfied; segregated.",
                )
        else:
            return (
                ReleaseClassification.REVIEW_REQUIRED,
                config.delivery_policy is DeliveryPolicy.DIAGNOSTIC_EXPORT,
                True,
                f"Review case still open ({case.status.value}).",
            )

    if rep is None:
        return (
            ReleaseClassification.EXTRACTED,
            config.delivery_policy is DeliveryPolicy.DIAGNOSTIC_EXPORT,
            config.delivery_policy in {DeliveryPolicy.REVIEW_EXPORT, DeliveryPolicy.DIAGNOSTIC_EXPORT},  # noqa: E501
            "No DEX-6 validation result available; cannot treat as approved.",
        )

    if rep.final_status is ValidationOverallStatus.FAILED:
        return (
            ReleaseClassification.VALIDATION_FAILED,
            config.delivery_policy is DeliveryPolicy.DIAGNOSTIC_EXPORT,
            True,
            "DEX-6 validation FAILED (critical exception present); excluded from approved outputs.",
        )
    if rep.final_status is ValidationOverallStatus.REVIEW_REQUIRED:
        return (
            ReleaseClassification.REVIEW_REQUIRED,
            config.delivery_policy is DeliveryPolicy.DIAGNOSTIC_EXPORT,
            True,
            "DEX-6 flagged document REVIEW_REQUIRED; excluded from approved outputs.",
        )
    if rep.final_status is ValidationOverallStatus.PASS_WITH_WARNINGS:
        allow_warn = config.delivery_policy in {
            DeliveryPolicy.APPROVED_WITH_WARNINGS,
            DeliveryPolicy.DIAGNOSTIC_EXPORT,
        }
        return (
            ReleaseClassification.VALIDATED_WITH_WARNINGS,
            allow_warn,
            not allow_warn,
            (
                "Validated with non-blocking warnings; included under policy."
                if allow_warn
                else "Excluded from APPROVED_ONLY due to warnings."
            ),
        )
    if rep.final_status is ValidationOverallStatus.PASS:
        return (
            ReleaseClassification.APPROVED_FOR_RELEASE,
            True,
            False,
            "Passed DEX-6 deterministic validation with zero blocking issues.",
        )
    return (
        ReleaseClassification.EXTRACTED,
        False,
        True,
        f"Validation outcome '{rep.final_status.value}' not sufficient for approval.",
    )


def consolidate_documents(
    inputs: Sequence[Dex9DocumentInput],
    config: Dex9ExportConfig,
) -> ConsolidatedDatasetBundle:
    """Consolidate single or multi-batch documents with deterministic order & deduplication."""
    inv_rows: list[dict[str, str]] = []
    line_rows: list[dict[str, str]] = []
    tax_rows: list[dict[str, str]] = []
    exc_rows: list[dict[str, str]] = []
    proc_rows: list[dict[str, str]] = []
    review_rows: list[dict[str, str]] = []
    excluded_rows: list[dict[str, str]] = []
    nested: list[dict[str, Any]] = []
    decisions: list[ReleaseDecisionRecord] = []
    counts_by_cls: dict[str, int] = {}
    currency_totals: dict[str, dict[str, Decimal]] = {}
    warnings: list[str] = []

    seen_keys: set[tuple[str, str, str]] = set()
    ordered = sorted(
        inputs,
        key=lambda x: (
            x.batch_id,
            x.document_id,
            x.canonical_record.document_info.derived_document_id if x.canonical_record else "",
        ),
    )

    for item in ordered:
        rec = item.canonical_record
        ddoc_id = rec.document_info.derived_document_id if rec is not None else ""
        dedup_key = (item.batch_id, item.document_id, ddoc_id)
        if dedup_key in seen_keys:
            warnings.append(
                f"Duplicate input record skipped during consolidation: {item.batch_id}/{item.document_id}"  # noqa: E501
            )
            continue
        seen_keys.add(dedup_key)

        cls, in_primary, in_review, reason = classify_document_release(item, config)
        counts_by_cls[cls.value] = counts_by_cls.get(cls.value, 0) + 1
        rep = item.validation_report
        case = item.review_case

        decisions.append(
            ReleaseDecisionRecord(
                batch_id=item.batch_id,
                document_id=item.document_id,
                derived_document_id=ddoc_id or None,
                classification=cls,
                included_in_primary=in_primary,
                included_in_review_export=in_review,
                excluded_from_approved=not in_primary,
                reason=reason,
            )
        )

        # Every submitted document appears in Processing Summary!
        proc_rows.append(
            {
                "batch_id": item.batch_id,
                "document_id": item.document_id,
                "processing_status": item.processing_status,
                "pages_processed": str(item.pages_processed),
                "extraction_method_summary": item.extraction_method_summary,
                "extraction_status": rec.extraction_status.value if rec is not None else "NONE",
                "validation_result": rep.final_status.value if rep is not None else "NOT_ASSESSED",
                "review_result": case.status.value if case is not None else "NONE",
                "release_eligibility": cls.value,
                "release_reason": reason,
                "processing_warnings": "; ".join(item.warnings),
                "failure_reason": item.failure_reason or "",
            }
        )

        if rec is None:
            excluded_rows.append(
                {
                    "batch_id": item.batch_id,
                    "document_id": item.document_id,
                    "processing_status": item.processing_status,
                    "release_status": cls.value,
                    "reason": reason,
                }
            )
            continue

        inv_no = rec.references.invoice_number.value or ""
        inv_type = rec.document_info.document_type.value
        cur = rec.financials.currency.value or ""
        summary_row = {
            "document_id": item.document_id,
            "batch_id": item.batch_id,
            "invoice_number": inv_no,
            "invoice_type": inv_type,
            "vendor_name": _fmt_str(rec.vendor_info.vendor_name.value),
            "vendor_identifier": _safe_id_val(
                rec.vendor_info.vendor_tax_id.value,
                sensitive=True,
                include_sensitive=config.include_sensitive_fields,
            ),
            "buyer_name": _fmt_str(rec.buyer_info.buyer_name.value),
            "buyer_identifier": _safe_id_val(
                rec.buyer_info.buyer_tax_id.value,
                sensitive=True,
                include_sensitive=config.include_sensitive_fields,
            ),
            "invoice_date": _fmt_str(rec.dates.invoice_date.value),
            "due_date": _fmt_str(rec.dates.due_date.value),
            "purchase_order_reference": _fmt_str(rec.references.purchase_order_number.value),
            "currency": cur,
            "subtotal": _fmt_str(rec.financials.subtotal.value),
            "discount": _fmt_str(rec.financials.discount_amount.value),
            "tax_total": _fmt_str(rec.financials.tax_amount.value),
            "total_amount": _fmt_str(rec.financials.total_amount.value),
            "amount_paid": _fmt_str(rec.financials.amount_paid.value),
            "balance_due": _fmt_str(rec.financials.balance_due.value),
            "extraction_status": rec.extraction_status.value,
            "validation_status": rep.final_status.value if rep is not None else "NOT_ASSESSED",
            "review_status": case.status.value if case is not None else "NOT_REQUIRED",
            "release_status": cls.value,
            "source_document_reference": f"{item.document_id}:{rec.document_info.extraction_id}",
        }

        if in_primary:
            inv_rows.append(summary_row)
            # Group monetary totals strictly by (invoice_type, currency) — zero FX!
            if cur:
                gkey = f"{inv_type}:{cur}"
                bucket = currency_totals.setdefault(
                    gkey, {"subtotal": _ZERO, "tax_total": _ZERO, "total_amount": _ZERO}
                )
                if rec.financials.subtotal.value is not None:
                    bucket["subtotal"] += rec.financials.subtotal.value
                if rec.financials.tax_amount.value is not None:
                    bucket["tax_total"] += rec.financials.tax_amount.value
                if rec.financials.total_amount.value is not None:
                    bucket["total_amount"] += rec.financials.total_amount.value

            li_val_map = (
                {li_r.line_item_id: li_r.status.value for li_r in rep.line_item_results}
                if rep is not None
                else {}
            )
            for li in rec.line_items:
                line_rows.append(
                    {
                        "document_id": item.document_id,
                        "invoice_number": inv_no,
                        "line_item_id": li.line_item_id,
                        "description": li.description or "",
                        "product_or_service_code": li.product_code or li.service_code or li.sku or "",  # noqa: E501
                        "quantity": _fmt_str(li.quantity),
                        "unit": li.unit_of_measure or "",
                        "unit_price": _fmt_str(li.unit_price),
                        "discount": _fmt_str(li.discount_amount or li.discount_rate),
                        "tax_rate": _fmt_str(li.tax_rate),
                        "tax_amount": _fmt_str(li.tax_amount),
                        "line_total": _fmt_str(li.line_total),
                        "currency": li.currency or cur,
                        "source_page": str(li.source_page),
                        "extraction_evidence_reference": li.source_row_id or li.source_table_id,
                        "validation_status": li_val_map.get(li.line_item_id, "NOT_ASSESSED"),
                    }
                )
            for te in rec.tax_entries:
                tax_rows.append(
                    {
                        "document_id": item.document_id,
                        "invoice_number": inv_no,
                        "tax_type": te.tax_type or "",
                        "tax_rate": _fmt_str(te.tax_rate),
                        "taxable_amount": _fmt_str(te.taxable_base),
                        "tax_amount": _fmt_str(te.tax_amount),
                        "currency": cur,
                        "source_evidence_reference": te.source_element_id or f"p{te.source_page}",
                    }
                )
            nested.append(
                {
                    "schema_version": config.output_schema_version,
                    "batch_id": item.batch_id,
                    "document_id": item.document_id,
                    "source_sha256": item.source_sha256,
                    "release_status": cls.value,
                    "invoice_summary": summary_row,
                    "canonical_record": rec.to_dict(mask_sensitive=not config.include_sensitive_fields),  # noqa: E501
                }
            )
        else:
            excluded_rows.append(
                {
                    "batch_id": item.batch_id,
                    "document_id": item.document_id,
                    "processing_status": item.processing_status,
                    "release_status": cls.value,
                    "reason": reason,
                }
            )
        if in_review:
            review_rows.append(summary_row)

        if rep is not None:
            exc_state_map = case.exception_states if case is not None else {}
            for exc in rep.exceptions:
                es = exc_state_map.get(exc.exception_id)
                res_st = es.status.value if es is not None else exc.status.value
                exc_rows.append(
                    {
                        "exception_id": exc.exception_id,
                        "document_id": item.document_id,
                        "invoice_reference": inv_no,
                        "exception_category": exc.category.value,
                        "severity": exc.severity.value,
                        "description": exc.description,
                        "affected_field": exc.field_or_line_ref,
                        "evidence_reference": (
                            "[REDACTED]" if exc.is_sensitive and not config.include_sensitive_fields
                            else (exc.source_evidence or "")
                        ),
                        "review_status": case.status.value if case is not None else "NOT_OPENED",
                        "resolution_status": res_st,
                        "audit_reference": case.review_case_id if case is not None else "",
                    }
                )

    return ConsolidatedDatasetBundle(
        schema_version=config.output_schema_version,
        policy=config.delivery_policy,
        invoice_summary_rows=tuple(inv_rows),
        line_item_rows=tuple(line_rows),
        tax_detail_rows=tuple(tax_rows),
        exception_rows=tuple(exc_rows),
        processing_summary_rows=tuple(proc_rows),
        review_invoice_rows=tuple(review_rows),
        excluded_document_rows=tuple(excluded_rows),
        nested_invoices=tuple(nested),
        currency_totals=currency_totals,
        release_decisions=tuple(decisions),
        counts_by_classification=counts_by_cls,
        warnings=tuple(dict.fromkeys(warnings)),
    )
