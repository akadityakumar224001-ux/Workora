"""Allow-listed controlled corrections & non-destructive DEX-6 revalidation (DEX-7).

Preserves the original DEX-5 `CanonicalInvoiceRecord` untouched: every correction is stored
as an immutable `FieldCorrectionRecord` and applied strictly to a derived copy before
rerunning DEX-6 validation. Never executes submitted text.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from workora_engine.core.exceptions import DataError, ErrorCode
from workora_engine.services.document_extraction.dex5_models import (
    CanonicalInvoiceRecord,
    ExtractedField,
    FieldStatus,
    LineItemRecord,
)
from workora_engine.services.document_extraction.dex6_models import (
    Dex6Config,
    DocumentValidationReport,
)
from workora_engine.services.document_extraction.dex6_pipeline import validate_invoice_record
from workora_engine.services.document_extraction.dex7_models import (
    CorrectionType,
    FieldCorrectionRecord,
    RevalidationLink,
)

# Allow-list mapping header field -> (section_attr, field_kind).
ALLOWED_HEADER_FIELDS: Final[dict[str, tuple[str, str]]] = {
    "vendor_name": ("vendor_info", "str"),
    "vendor_legal_name": ("vendor_info", "str"),
    "vendor_tax_id": ("vendor_info", "str"),
    "vendor_registration_number": ("vendor_info", "str"),
    "vendor_address": ("vendor_info", "str"),
    "vendor_email": ("vendor_info", "str"),
    "vendor_phone": ("vendor_info", "str"),
    "vendor_country": ("vendor_info", "str"),
    "buyer_name": ("buyer_info", "str"),
    "buyer_legal_name": ("buyer_info", "str"),
    "buyer_tax_id": ("buyer_info", "str"),
    "buyer_address": ("buyer_info", "str"),
    "billing_address": ("buyer_info", "str"),
    "shipping_address": ("buyer_info", "str"),
    "invoice_number": ("references", "str"),
    "purchase_order_number": ("references", "str"),
    "delivery_note_reference": ("references", "str"),
    "vendor_reference": ("references", "str"),
    "customer_reference": ("references", "str"),
    "contract_reference": ("references", "str"),
    "invoice_date": ("dates", "date"),
    "due_date": ("dates", "date"),
    "service_date": ("dates", "date"),
    "delivery_date": ("dates", "date"),
    "order_date": ("dates", "date"),
    "tax_point_date": ("dates", "date"),
    "currency": ("financials", "currency"),
    "subtotal": ("financials", "decimal"),
    "discount_amount": ("financials", "decimal"),
    "taxable_amount": ("financials", "decimal"),
    "tax_amount": ("financials", "decimal"),
    "shipping_amount": ("financials", "decimal"),
    "other_charges": ("financials", "decimal"),
    "withholding_amount": ("financials", "decimal"),
    "rounding_amount": ("financials", "decimal"),
    "total_amount": ("financials", "decimal"),
    "amount_paid": ("financials", "decimal"),
    "balance_due": ("financials", "decimal"),
    "payment_terms": ("payment_info", "str"),
    "payment_method": ("payment_info", "str"),
    "payment_reference": ("payment_info", "str"),
    "remittance_information": ("payment_info", "str"),
    "bank_account_name": ("payment_info", "str"),
    "bank_account_number": ("payment_info", "str"),
    "bank_identifier": ("payment_info", "str"),
}

ALLOWED_LINE_FIELDS: Final[dict[str, str]] = {
    "description": "str",
    "product_code": "str",
    "sku": "str",
    "service_code": "str",
    "unit_of_measure": "str",
    "quantity": "decimal",
    "unit_price": "decimal",
    "discount_rate": "decimal",
    "discount_amount": "decimal",
    "tax_rate": "decimal",
    "tax_amount": "decimal",
    "line_subtotal": "decimal",
    "line_total": "decimal",
    "currency": "currency",
}

HIGH_RISK_VENDOR_FIELDS: Final[frozenset[str]] = frozenset(
    {"vendor_name", "vendor_legal_name", "vendor_tax_id", "bank_account_number", "bank_identifier"}
)
HIGH_RISK_TOTAL_FIELDS: Final[frozenset[str]] = frozenset(
    {"total_amount", "subtotal", "tax_amount"}
)


def _reject_control_chars(val: str, target_ref: str) -> None:
    if any(ord(ch) < 32 and ch not in {"\t", "\n", "\r"} for ch in val):
        raise DataError(
            f"Control characters are not allowed in correction for '{target_ref}'.",
            code=ErrorCode.INVALID_IDENTIFIER,
        )


def parse_and_validate_correction_value(
    target_ref: str,
    raw_value: str | None,
    correction_type: CorrectionType,
    dex6_cfg: Dex6Config,
) -> tuple[Any, str | None, str]:
    """Validate target allow-list and parse value strictly against expected canonical type.

    Returns `(typed_value, normalised_str, field_kind)`.
    """
    if correction_type is CorrectionType.LINE_ITEM_CORRECTION:
        if ":" not in target_ref:
            raise DataError(
                "LINE_ITEM_CORRECTION target_ref must be '<line_item_id>:<field_name>'.",
                code=ErrorCode.INVALID_IDENTIFIER,
            )
        _lid, lfield = target_ref.split(":", 1)
        if lfield not in ALLOWED_LINE_FIELDS:
            raise DataError(
                f"Unsupported line-item correction field: '{lfield}'.",
                code=ErrorCode.UNEXPECTED_DATA_TYPE,
            )
        fkind = ALLOWED_LINE_FIELDS[lfield]
    else:
        if target_ref not in ALLOWED_HEADER_FIELDS:
            raise DataError(
                f"Unsupported header correction field: '{target_ref}'.",
                code=ErrorCode.UNEXPECTED_DATA_TYPE,
            )
        _sec, fkind = ALLOWED_HEADER_FIELDS[target_ref]

    if correction_type in {
        CorrectionType.FIELD_MARKED_MISSING,
        CorrectionType.FIELD_MARKED_NOT_APPLICABLE,
        CorrectionType.EXTRACTION_REJECTION,
    }:
        return None, None, fkind

    if raw_value is None or not raw_value.strip():
        raise DataError(
            f"Correction for '{target_ref}' requires a non-empty value.",
            code=ErrorCode.MISSING_MANDATORY_FIELD,
        )
    cleaned = raw_value.strip()
    _reject_control_chars(cleaned, target_ref)

    if fkind == "str":
        if len(cleaned) > 500:
            raise DataError(
                f"Correction value for '{target_ref}' exceeds 500 characters.",
                code=ErrorCode.UNEXPECTED_DATA_TYPE,
            )
        return cleaned, cleaned, fkind

    if fkind == "currency":
        cur = cleaned.upper()
        if len(cur) != 3 or not cur.isalpha() or cur not in dex6_cfg.supported_currencies:
            raise DataError(
                f"Unsupported currency code '{cleaned}' for '{target_ref}'.",
                code=ErrorCode.CURRENCY_MISMATCH,
            )
        return cur, cur, fkind

    if fkind == "date":
        try:
            parsed_d = date.fromisoformat(cleaned)
        except ValueError as exc:
            raise DataError(
                f"Date corrections must use ISO YYYY-MM-DD format for '{target_ref}'.",
                code=ErrorCode.INVALID_DATE,
            ) from exc
        return parsed_d, parsed_d.isoformat(), fkind

    if fkind == "decimal":
        try:
            parsed_dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise DataError(
                f"Invalid Decimal value '{cleaned}' for '{target_ref}'.",
                code=ErrorCode.INVALID_NUMERIC,
            ) from exc
        if parsed_dec.is_nan() or parsed_dec.is_infinite():
            raise DataError(
                f"Non-finite Decimal value rejected for '{target_ref}'.",
                code=ErrorCode.INVALID_NUMERIC,
            )
        return parsed_dec, str(parsed_dec), fkind

    raise DataError(f"Unsupported field kind '{fkind}'.", code=ErrorCode.UNEXPECTED_DATA_TYPE)


def get_header_field(rec: CanonicalInvoiceRecord, field_name: str) -> ExtractedField[Any]:
    sec_name, _kind = ALLOWED_HEADER_FIELDS[field_name]
    section = getattr(rec, sec_name)
    ef: ExtractedField[Any] = getattr(section, field_name)
    return ef


def make_correction_id(case_id: str, idempotency_key: str, target_ref: str) -> str:
    seed = f"{case_id}:{idempotency_key}:{target_ref}"
    return f"cor_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]}"


def apply_corrections_to_derived_record(
    original: CanonicalInvoiceRecord,
    corrections: Sequence[FieldCorrectionRecord],
    dex6_cfg: Dex6Config,
) -> CanonicalInvoiceRecord:
    """Return a NEW immutable `CanonicalInvoiceRecord` with approved corrections applied.

    Original `CanonicalInvoiceRecord` and original `raw_value` provenance stay untouched.
    """
    derived = original
    line_map: dict[str, LineItemRecord] = {li.line_item_id: li for li in derived.line_items}
    lines_changed = False

    for cor in corrections:
        typed_val, _norm_str, _kind = parse_and_validate_correction_value(
            cor.target_ref, cor.corrected_value, cor.correction_type, dex6_cfg
        )
        if cor.correction_type is CorrectionType.LINE_ITEM_CORRECTION:
            lid, lfield = cor.target_ref.split(":", 1)
            if lid not in line_map:
                raise DataError(
                    f"Line item '{lid}' not found in derived document.",
                    code=ErrorCode.INVALID_IDENTIFIER,
                )
            li_obj = line_map[lid]
            line_map[lid] = replace(
                li_obj,
                **{lfield: typed_val},
                status=FieldStatus.EXTRACTED,
                review_required=False,
            )
            lines_changed = True
            continue

        sec_name, _fkind = ALLOWED_HEADER_FIELDS[cor.target_ref]
        sec_obj = getattr(derived, sec_name)
        old_ef: ExtractedField[Any] = getattr(sec_obj, cor.target_ref)
        new_status = {
            CorrectionType.FIELD_MARKED_MISSING: FieldStatus.MISSING,
            CorrectionType.FIELD_MARKED_NOT_APPLICABLE: FieldStatus.NOT_APPLICABLE,
            CorrectionType.EXTRACTION_REJECTION: FieldStatus.INVALID,
        }.get(cor.correction_type, FieldStatus.EXTRACTED)
        # Preserve original raw_value and source_* provenance!
        new_ef = replace(
            old_ef,
            value=typed_val,
            extraction_method=f"HUMAN_CORRECTION:{cor.correction_id}",
            status=new_status,
            review_required=False,
            uncertainty_reason=f"Corrected by reviewer ({cor.correction_id}): {cor.reason}",
        )
        new_sec = replace(sec_obj, **{cor.target_ref: new_ef})
        derived = replace(derived, **{sec_name: new_sec})
        if cor.target_ref == "invoice_number":
            derived = replace(
                derived,
                document_info=replace(
                    derived.document_info,
                    document_reference=typed_val if isinstance(typed_val, str) else None,
                ),
            )

    if lines_changed:
        new_items = tuple(line_map[li.line_item_id] for li in derived.line_items)
        derived = replace(derived, line_items=new_items)

    return derived


def revalidate_after_corrections(
    original: CanonicalInvoiceRecord,
    previous_report: DocumentValidationReport,
    corrections: Sequence[FieldCorrectionRecord],
    *,
    dex6_cfg: Dex6Config,
    duplicate_peers: Sequence[CanonicalInvoiceRecord] = (),
    reference_today: date | None = None,
) -> tuple[CanonicalInvoiceRecord, DocumentValidationReport, RevalidationLink]:
    """Build derived record and run fresh DEX-6 validation without mutating prior report."""
    derived_rec = apply_corrections_to_derived_record(original, corrections, dex6_cfg)
    new_report = validate_invoice_record(
        derived_rec,
        config=dex6_cfg,
        duplicate_peers=duplicate_peers,
        reference_today=reference_today,
    )
    prev_keys = {(e.rule_id, e.field_or_line_ref): e.exception_id for e in previous_report.exceptions}  # noqa: E501
    new_keys = {(e.rule_id, e.field_or_line_ref): e.exception_id for e in new_report.exceptions}

    resolved = tuple(sorted(eid for k, eid in prev_keys.items() if k not in new_keys))
    added = tuple(sorted(eid for k, eid in new_keys.items() if k not in prev_keys))
    unchanged = tuple(sorted(eid for k, eid in prev_keys.items() if k in new_keys))

    link = RevalidationLink(
        validation_run_id=new_report.validation_run_id,
        previous_validation_run_id=previous_report.validation_run_id,
        included_correction_ids=tuple(c.correction_id for c in corrections),
        resolved_exception_ids=resolved,
        new_exception_ids=added,
        unchanged_exception_ids=unchanged,
        final_status=new_report.final_status,
    )
    return derived_rec, new_report, link
