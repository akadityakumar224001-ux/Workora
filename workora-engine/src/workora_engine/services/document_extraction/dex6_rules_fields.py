"""Field-level, date/reference, currency/sign, and cross-field validators (DEX-6).

All validators are deterministic, read-only against DEX-5 `CanonicalInvoiceRecord` objects,
and preserve raw values separately from normalised values. Never executes extracted text and
never performs FX conversion.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from workora_engine.services.document_extraction.dex4_models import DocumentCategory
from workora_engine.services.document_extraction.dex5_models import (
    CanonicalInvoiceRecord,
    ExtractedField,
    FieldStatus,
)
from workora_engine.services.document_extraction.dex6_models import (
    CreditSignConvention,
    Dex6Config,
    Dex6ExceptionCategory,
    FieldValidationResult,
    ValidationCheckResult,
    ValidationFieldStatus,
    ValidationSeverity,
)

_SUSPICIOUS_ID_RE = re.compile(r"^[\W_]+$")
_ISO_CODE_RE = re.compile(r"^[A-Z]{3}$")


def _norm_str(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return str(val)
    if isinstance(val, date):
        return val.isoformat()
    return str(val)


def _has_evidence(ef: ExtractedField[Any]) -> bool:
    return (
        ef.source_page is not None
        or ef.source_element_id is not None
        or (ef.source_text is not None and bool(ef.source_text.strip()))
    )


def _iter_all_fields(rec: CanonicalInvoiceRecord) -> tuple[ExtractedField[Any], ...]:
    return (
        rec.vendor_info.vendor_name,
        rec.vendor_info.vendor_legal_name,
        rec.vendor_info.vendor_tax_id,
        rec.vendor_info.vendor_registration_number,
        rec.vendor_info.vendor_address,
        rec.vendor_info.vendor_email,
        rec.vendor_info.vendor_phone,
        rec.vendor_info.vendor_country,
        rec.vendor_info.vendor_bank_details,
        rec.buyer_info.buyer_name,
        rec.buyer_info.buyer_legal_name,
        rec.buyer_info.buyer_tax_id,
        rec.buyer_info.buyer_address,
        rec.buyer_info.billing_address,
        rec.buyer_info.shipping_address,
        rec.references.invoice_number,
        rec.references.purchase_order_number,
        rec.references.delivery_note_reference,
        rec.references.vendor_reference,
        rec.references.customer_reference,
        rec.references.contract_reference,
        rec.dates.invoice_date,
        rec.dates.due_date,
        rec.dates.service_date,
        rec.dates.delivery_date,
        rec.dates.order_date,
        rec.dates.tax_point_date,
        rec.financials.currency,
        rec.financials.subtotal,
        rec.financials.discount_amount,
        rec.financials.taxable_amount,
        rec.financials.tax_amount,
        rec.financials.shipping_amount,
        rec.financials.other_charges,
        rec.financials.withholding_amount,
        rec.financials.rounding_amount,
        rec.financials.total_amount,
        rec.financials.amount_paid,
        rec.financials.balance_due,
        rec.payment_info.payment_terms,
        rec.payment_info.payment_method,
        rec.payment_info.payment_reference,
        rec.payment_info.bank_account_name,
        rec.payment_info.bank_account_number,
        rec.payment_info.bank_identifier,
        rec.payment_info.remittance_information,
    )


def _required_fields_for(rec: CanonicalInvoiceRecord, cfg: Dex6Config) -> set[str]:
    doc_key = rec.document_info.document_type.value
    req = set(cfg.required_fields_by_doc_type.get(doc_key, ()))
    if cfg.require_po_for_invoice and rec.document_info.document_type is DocumentCategory.INVOICE:
        req.add("purchase_order_number")
    if (
        cfg.require_original_ref_for_credit_note
        and rec.document_info.document_type is DocumentCategory.CREDIT_NOTE
    ):
        req.add("vendor_reference")
    if (
        cfg.require_tax_amount_when_subtotal_and_total_differ
        and rec.financials.subtotal.value is not None
        and rec.financials.total_amount.value is not None
        and rec.financials.subtotal.value != rec.financials.total_amount.value
        and rec.financials.shipping_amount.value is None
        and rec.financials.other_charges.value is None
        and rec.financials.discount_amount.value is None
    ):
        req.add("tax_amount")
    return req


_DECIMAL_FIELDS: frozenset[str] = frozenset(
    {
        "subtotal", "discount_amount", "taxable_amount", "tax_amount",
        "shipping_amount", "other_charges", "withholding_amount",
        "rounding_amount", "total_amount", "amount_paid", "balance_due",
    }
)
_DATE_FIELDS: frozenset[str] = frozenset(
    {"invoice_date", "due_date", "service_date", "delivery_date", "order_date", "tax_point_date"}
)
_ID_FIELDS: frozenset[str] = frozenset(
    {
        "invoice_number", "purchase_order_number", "delivery_note_reference",
        "vendor_reference", "customer_reference", "contract_reference",
        "vendor_tax_id", "buyer_tax_id", "vendor_registration_number",
    }
)


def validate_fields_and_evidence(
    rec: CanonicalInvoiceRecord, cfg: Dex6Config
) -> tuple[tuple[FieldValidationResult, ...], tuple[ValidationCheckResult, ...]]:
    """Validate required/conditional presence, types, ambiguity, conflicts, and evidence."""
    required = _required_fields_for(rec, cfg)
    results: list[FieldValidationResult] = []
    extra_checks: list[ValidationCheckResult] = []

    for ef in _iter_all_fields(rec):
        fname = ef.field_name
        is_req = fname in required
        norm_str = _norm_str(ef.value)
        ev = _has_evidence(ef)
        rule_id = f"field_{fname}"

        if ef.status is FieldStatus.NOT_APPLICABLE:
            status = ValidationFieldStatus.NOT_APPLICABLE
            sev = ValidationSeverity.INFO
            msg = "Field marked not applicable."
        elif ef.status is FieldStatus.MISSING or (ef.value is None and ef.raw_value is None):
            if is_req:
                status = ValidationFieldStatus.MISSING
                sev = (
                    ValidationSeverity.CRITICAL
                    if fname == "total_amount"
                    else ValidationSeverity.HIGH
                )
                msg = f"Required field '{fname}' is missing."
            else:
                status = ValidationFieldStatus.NOT_ASSESSED
                sev = ValidationSeverity.INFO
                msg = f"Optional field '{fname}' not present in extracted document."
        elif ef.status is FieldStatus.AMBIGUOUS or len(ef.alternative_candidates) > 1:
            status = ValidationFieldStatus.AMBIGUOUS
            sev = ValidationSeverity.HIGH if is_req else ValidationSeverity.MEDIUM
            msg = (
                ef.uncertainty_reason
                or f"Field '{fname}' has conflicting or ambiguous extraction candidates."
            )
        elif ef.status is FieldStatus.INVALID:
            status = ValidationFieldStatus.INVALID
            sev = (
                ValidationSeverity.CRITICAL
                if fname == "total_amount"
                else (ValidationSeverity.HIGH if is_req else ValidationSeverity.MEDIUM)
            )
            msg = ef.uncertainty_reason or f"Field '{fname}' could not be parsed safely."
        elif ef.value is None or (isinstance(ef.value, str) and not ef.value.strip()):
            status = ValidationFieldStatus.INVALID if ef.raw_value else (
                ValidationFieldStatus.MISSING if is_req else ValidationFieldStatus.NOT_ASSESSED
            )
            sev = ValidationSeverity.HIGH if is_req else ValidationSeverity.LOW
            msg = f"Field '{fname}' has an empty normalised value."
        elif fname in _DECIMAL_FIELDS and (
            not isinstance(ef.value, Decimal) or ef.value.is_nan() or ef.value.is_infinite()
        ):
            status = ValidationFieldStatus.INVALID
            sev = (
                ValidationSeverity.CRITICAL if fname == "total_amount" else ValidationSeverity.HIGH
            )
            msg = f"Field '{fname}' is not a valid finite Decimal."
        elif fname in _DATE_FIELDS and not isinstance(ef.value, date):
            status = ValidationFieldStatus.INVALID
            sev = ValidationSeverity.HIGH if is_req else ValidationSeverity.MEDIUM
            msg = f"Field '{fname}' is not a valid date."
        elif fname == "currency" and (
            not isinstance(ef.value, str)
            or not _ISO_CODE_RE.match(ef.value.upper())
            or ef.value.upper() not in cfg.supported_currencies
        ):
            status = ValidationFieldStatus.INVALID
            sev = ValidationSeverity.HIGH
            msg = f"Currency code '{ef.value}' is unsupported or malformed."
        elif fname in _ID_FIELDS and (
            isinstance(ef.value, str)
            and (_SUSPICIOUS_ID_RE.match(ef.value.strip()) or len(ef.value.strip()) < 2)
        ):
            status = ValidationFieldStatus.INVALID
            sev = ValidationSeverity.MEDIUM
            msg = f"Identifier '{fname}' appears implausible or punctuation-only."
        elif ef.status is FieldStatus.REVIEW_REQUIRED or ef.review_required:
            status = ValidationFieldStatus.REVIEW_REQUIRED
            sev = ValidationSeverity.MEDIUM if is_req else ValidationSeverity.LOW
            msg = ef.uncertainty_reason or f"Field '{fname}' flagged for review by DEX-5."
        elif not ev and ef.extraction_method != "CONFIG_DEFAULT":
            status = ValidationFieldStatus.VALID_WITH_WARNING
            sev = ValidationSeverity.MEDIUM if is_req else ValidationSeverity.LOW
            msg = f"Field '{fname}' lacks traceable source evidence (page/element/text)."
            extra_checks.append(
                ValidationCheckResult(
                    check_id=f"ev_{fname}",
                    rule_id="evidence_required",
                    check_group="evidence",
                    status=ValidationFieldStatus.VALID_WITH_WARNING,
                    severity=sev,
                    message=msg,
                    actual_value=(
                        "[REDACTED]" if ef.is_sensitive else norm_str
                    ),
                    category=Dex6ExceptionCategory.SOURCE_EVIDENCE_MISSING,
                    recommended_action="Verify extracted value against the source document page.",
                )
            )
        elif ef.status is FieldStatus.EXTRACTED_WITH_WARNING:
            status = ValidationFieldStatus.VALID_WITH_WARNING
            sev = ValidationSeverity.LOW
            msg = ef.uncertainty_reason or f"Field '{fname}' extracted with warning."
        else:
            status = ValidationFieldStatus.VALID
            sev = ValidationSeverity.INFO
            msg = f"Field '{fname}' passed deterministic field validation."

        results.append(
            FieldValidationResult(
                field_name=fname,
                raw_value=ef.raw_value,
                normalised_value=norm_str,
                extraction_status=ef.status.value,
                status=status,
                rule_id=rule_id,
                severity=sev,
                message=msg,
                source_page=ef.source_page,
                source_element_id=ef.source_element_id,
                evidence_snippet=ef.source_text,
                has_source_evidence=ev,
                is_sensitive=ef.is_sensitive,
            )
        )

    return tuple(results), tuple(extra_checks)


def validate_dates_and_references(
    rec: CanonicalInvoiceRecord,
    cfg: Dex6Config,
    *,
    reference_today: date | None = None,
) -> tuple[ValidationCheckResult, ...]:
    """Check date sequences, implausible bounds, ambiguity, and document references."""
    today = reference_today if reference_today is not None else date.today()
    checks: list[ValidationCheckResult] = []
    inv_d = rec.dates.invoice_date.value
    due_d = rec.dates.due_date.value
    deliv_d = rec.dates.delivery_date.value
    svc_d = rec.dates.service_date.value

    if isinstance(inv_d, date):
        if inv_d > today + timedelta(days=cfg.max_future_invoice_days):
            checks.append(
                ValidationCheckResult(
                    check_id="date_inv_future",
                    rule_id="date_future_bound",
                    check_group="date_reference",
                    status=ValidationFieldStatus.VALID_WITH_WARNING,
                    severity=ValidationSeverity.MEDIUM,
                    message=(
                        f"Invoice date {inv_d.isoformat()} is more than "
                        f"{cfg.max_future_invoice_days} days in the future."
                    ),
                    actual_value=inv_d.isoformat(),
                    source_refs=(rec.dates.invoice_date.source_element_id or "",),
                    category=Dex6ExceptionCategory.DATE_CONFLICT,
                    recommended_action="Confirm invoice date against source document.",
                )
            )
        elif inv_d < today - timedelta(days=cfg.max_invoice_age_days):
            checks.append(
                ValidationCheckResult(
                    check_id="date_inv_old",
                    rule_id="date_age_bound",
                    check_group="date_reference",
                    status=ValidationFieldStatus.VALID_WITH_WARNING,
                    severity=ValidationSeverity.LOW,
                    message=(
                        f"Invoice date {inv_d.isoformat()} exceeds configured age window "
                        f"({cfg.max_invoice_age_days} days)."
                    ),
                    actual_value=inv_d.isoformat(),
                    category=Dex6ExceptionCategory.DATE_CONFLICT,
                    recommended_action="Confirm historical invoice date is expected.",
                )
            )
        else:
            checks.append(
                ValidationCheckResult(
                    check_id="date_inv_plausible",
                    rule_id="date_plausibility",
                    check_group="date_reference",
                    status=ValidationFieldStatus.VALID,
                    severity=ValidationSeverity.INFO,
                    message="Invoice date falls within configured plausibility bounds.",
                    actual_value=inv_d.isoformat(),
                )
            )
    elif rec.dates.invoice_date.status in {FieldStatus.AMBIGUOUS, FieldStatus.INVALID}:
        checks.append(
            ValidationCheckResult(
                check_id="date_inv_invalid_or_ambig",
                rule_id="date_parse_integrity",
                check_group="date_reference",
                status=(
                    ValidationFieldStatus.AMBIGUOUS
                    if rec.dates.invoice_date.status is FieldStatus.AMBIGUOUS
                    else ValidationFieldStatus.INVALID
                ),
                severity=ValidationSeverity.HIGH,
                message="Invoice date is ambiguous or invalid and cannot be sequence-checked.",
                actual_value=rec.dates.invoice_date.raw_value,
                category=Dex6ExceptionCategory.DATE_CONFLICT,
                recommended_action="Configure DMY/MDY or review raw date text on source page.",
            )
        )

    if isinstance(inv_d, date) and isinstance(due_d, date):
        if due_d < inv_d:
            st = (
                ValidationFieldStatus.VALID_WITH_WARNING
                if cfg.allow_due_before_invoice_date
                else ValidationFieldStatus.REVIEW_REQUIRED
            )
            sev = (
                ValidationSeverity.LOW
                if cfg.allow_due_before_invoice_date
                else ValidationSeverity.MEDIUM
            )
            checks.append(
                ValidationCheckResult(
                    check_id="date_due_before_inv",
                    rule_id="date_sequence_due_invoice",
                    check_group="date_reference",
                    status=st,
                    severity=sev,
                    message=(
                        f"Due date ({due_d.isoformat()}) precedes invoice date "
                        f"({inv_d.isoformat()}); review rather than auto-reject."
                    ),
                    expected_value=f">= {inv_d.isoformat()}",
                    actual_value=due_d.isoformat(),
                    category=Dex6ExceptionCategory.DATE_CONFLICT,
                    recommended_action="Verify payment terms or possible date-order swap.",
                )
            )
        else:
            checks.append(
                ValidationCheckResult(
                    check_id="date_due_seq",
                    rule_id="date_sequence_due_invoice",
                    check_group="date_reference",
                    status=ValidationFieldStatus.VALID,
                    severity=ValidationSeverity.INFO,
                    message="Due date is on or after invoice date.",
                    actual_value=due_d.isoformat(),
                )
            )

    if isinstance(inv_d, date) and isinstance(deliv_d, date) and deliv_d > inv_d:
        checks.append(
            ValidationCheckResult(
                check_id="date_deliv_after_inv",
                rule_id="date_sequence_delivery",
                check_group="date_reference",
                status=ValidationFieldStatus.VALID_WITH_WARNING,
                severity=ValidationSeverity.INFO,
                message=(
                    f"Delivery date ({deliv_d.isoformat()}) is after invoice date "
                    f"({inv_d.isoformat()}); may represent advance billing."
                ),
                actual_value=deliv_d.isoformat(),
                category=Dex6ExceptionCategory.DATE_CONFLICT,
                recommended_action="Confirm advance-billing arrangement if applicable.",
            )
        )
    if isinstance(inv_d, date) and isinstance(svc_d, date) and svc_d > inv_d:
        checks.append(
            ValidationCheckResult(
                check_id="date_svc_after_inv",
                rule_id="date_sequence_service",
                check_group="date_reference",
                status=ValidationFieldStatus.VALID_WITH_WARNING,
                severity=ValidationSeverity.INFO,
                message=(
                    f"Service date ({svc_d.isoformat()}) is after invoice date "
                    f"({inv_d.isoformat()}); may represent prepaid service."
                ),
                actual_value=svc_d.isoformat(),
                category=Dex6ExceptionCategory.DATE_CONFLICT,
                recommended_action="Confirm prepaid service terms if applicable.",
            )
        )

    # Reference consistency check
    inv_no = rec.references.invoice_number.value
    doc_ref = rec.document_info.document_reference
    if inv_no and doc_ref and inv_no != doc_ref:
        checks.append(
            ValidationCheckResult(
                check_id="ref_doc_mismatch",
                rule_id="reference_consistency",
                check_group="date_reference",
                status=ValidationFieldStatus.INVALID,
                severity=ValidationSeverity.HIGH,
                message="document_reference does not match references.invoice_number.",
                expected_value=inv_no,
                actual_value=doc_ref,
                category=Dex6ExceptionCategory.REFERENCE_CONFLICT,
                recommended_action="Reconcile header document reference with invoice number.",
            )
        )
    elif inv_no:
        checks.append(
            ValidationCheckResult(
                check_id="ref_inv_present",
                rule_id="reference_consistency",
                check_group="date_reference",
                status=ValidationFieldStatus.VALID,
                severity=ValidationSeverity.INFO,
                message="Document invoice reference is present and consistent.",
                actual_value=inv_no,
            )
        )

    return tuple(checks)


def validate_currency_and_signs(
    rec: CanonicalInvoiceRecord, cfg: Dex6Config
) -> tuple[ValidationCheckResult, ...]:
    """Check currency support/uniformity (zero FX conversion) and document sign conventions."""
    checks: list[ValidationCheckResult] = []
    hdr_cur = rec.financials.currency.value
    hdr_cur_up = hdr_cur.upper() if isinstance(hdr_cur, str) else None

    if rec.financials.currency.status is FieldStatus.AMBIGUOUS:
        checks.append(
            ValidationCheckResult(
                check_id="cur_ambiguous",
                rule_id="currency_unambiguous",
                check_group="currency_sign",
                status=ValidationFieldStatus.AMBIGUOUS,
                severity=ValidationSeverity.HIGH,
                message=(
                    rec.financials.currency.uncertainty_reason
                    or "Ambiguous currency symbol/indicator detected; no currency assumed."
                ),
                actual_value=rec.financials.currency.raw_value,
                category=Dex6ExceptionCategory.CURRENCY_CONFLICT,
                recommended_action="Confirm exact ISO-4217 currency code before processing.",
            )
        )
    elif hdr_cur_up is None:
        checks.append(
            ValidationCheckResult(
                check_id="cur_missing",
                rule_id="currency_present",
                check_group="currency_sign",
                status=ValidationFieldStatus.MISSING,
                severity=ValidationSeverity.HIGH,
                message="Invoice currency is missing; no silent currency assumption or FX applied.",
                category=Dex6ExceptionCategory.CURRENCY_CONFLICT,
                recommended_action="Specify explicit ISO-4217 currency code.",
            )
        )
    elif hdr_cur_up not in cfg.supported_currencies:
        checks.append(
            ValidationCheckResult(
                check_id="cur_unsupported",
                rule_id="currency_supported",
                check_group="currency_sign",
                status=ValidationFieldStatus.INVALID,
                severity=ValidationSeverity.HIGH,
                message=f"Currency '{hdr_cur_up}' is not in configured supported_currencies.",
                actual_value=hdr_cur_up,
                category=Dex6ExceptionCategory.CURRENCY_CONFLICT,
                recommended_action="Verify currency code or add to supported_currencies config.",
            )
        )
    else:
        checks.append(
            ValidationCheckResult(
                check_id="cur_supported",
                rule_id="currency_supported",
                check_group="currency_sign",
                status=(
                    ValidationFieldStatus.VALID_WITH_WARNING
                    if rec.financials.currency.extraction_method == "CONFIG_DEFAULT"
                    else ValidationFieldStatus.VALID
                ),
                severity=(
                    ValidationSeverity.LOW
                    if rec.financials.currency.extraction_method == "CONFIG_DEFAULT"
                    else ValidationSeverity.INFO
                ),
                message=(
                    "Currency populated from configured default; confirm on source document."
                    if rec.financials.currency.extraction_method == "CONFIG_DEFAULT"
                    else f"Header currency '{hdr_cur_up}' is supported."
                ),
                actual_value=hdr_cur_up,
                currency=hdr_cur_up,
            )
        )

    line_curs = sorted({li.currency.upper() for li in rec.line_items if li.currency})
    if hdr_cur_up and line_curs and any(c != hdr_cur_up for c in line_curs):
        checks.append(
            ValidationCheckResult(
                check_id="cur_mixed_lines",
                rule_id="currency_consistency",
                check_group="currency_sign",
                status=ValidationFieldStatus.INVALID,
                severity=ValidationSeverity.CRITICAL,
                message=(
                    f"Mixed currencies detected across header ({hdr_cur_up}) and line items "
                    f"({', '.join(line_curs)}); no FX conversion performed."
                ),
                expected_value=hdr_cur_up,
                actual_value=", ".join(line_curs),
                category=Dex6ExceptionCategory.CURRENCY_CONFLICT,
                recommended_action="Separate or manually verify multi-currency invoice lines.",
            )
        )
    elif hdr_cur_up and len(line_curs) > 1:
        checks.append(
            ValidationCheckResult(
                check_id="cur_mixed_only_lines",
                rule_id="currency_consistency",
                check_group="currency_sign",
                status=ValidationFieldStatus.INVALID,
                severity=ValidationSeverity.CRITICAL,
                message=f"Multiple currencies found in line items: {', '.join(line_curs)}.",
                actual_value=", ".join(line_curs),
                category=Dex6ExceptionCategory.CURRENCY_CONFLICT,
                recommended_action="Verify line-item currencies; FX conversion is never automatic.",
            )
        )

    # Sign conventions by document type (credit notes may be negative OR positive-by-type!).
    tot = rec.financials.total_amount.value
    doc_type = rec.document_info.document_type
    conv = cfg.calculation_profile.credit_sign_convention
    if isinstance(tot, Decimal):
        if doc_type is DocumentCategory.INVOICE and tot < 0:
            checks.append(
                ValidationCheckResult(
                    check_id="sign_inv_negative",
                    rule_id="sign_convention",
                    check_group="currency_sign",
                    status=ValidationFieldStatus.REVIEW_REQUIRED,
                    severity=ValidationSeverity.MEDIUM,
                    message=(
                        "Standard INVOICE has a negative total_amount; confirm whether document "
                        "is a credit note or adjustment."
                    ),
                    actual_value=str(tot),
                    currency=hdr_cur_up,
                    category=Dex6ExceptionCategory.CLASSIFICATION_CONFLICT,
                    recommended_action="Review document category vs sign of total_amount.",
                )
            )
        elif doc_type is DocumentCategory.CREDIT_NOTE:
            if conv is CreditSignConvention.NEGATIVE_ALLOWED and tot > 0:
                checks.append(
                    ValidationCheckResult(
                        check_id="sign_cn_positive_profile",
                        rule_id="sign_convention",
                        check_group="currency_sign",
                        status=ValidationFieldStatus.REVIEW_REQUIRED,
                        severity=ValidationSeverity.LOW,
                        message=(
                            "Credit note uses positive amount under NEGATIVE_ALLOWED profile; "
                            "preserved without rewriting."
                        ),
                        actual_value=str(tot),
                        currency=hdr_cur_up,
                        category=Dex6ExceptionCategory.FINANCIAL_MISMATCH,
                        recommended_action="Confirm credit-note sign convention.",
                    )
                )
            elif conv is CreditSignConvention.POSITIVE_BY_TYPE and tot < 0:
                checks.append(
                    ValidationCheckResult(
                        check_id="sign_cn_negative_profile",
                        rule_id="sign_convention",
                        check_group="currency_sign",
                        status=ValidationFieldStatus.REVIEW_REQUIRED,
                        severity=ValidationSeverity.LOW,
                        message=(
                            "Credit note uses negative amount under POSITIVE_BY_TYPE profile; "
                            "preserved without rewriting."
                        ),
                        actual_value=str(tot),
                        currency=hdr_cur_up,
                        category=Dex6ExceptionCategory.FINANCIAL_MISMATCH,
                        recommended_action="Confirm credit-note sign convention.",
                    )
                )
            else:
                checks.append(
                    ValidationCheckResult(
                        check_id="sign_cn_ok",
                        rule_id="sign_convention",
                        check_group="currency_sign",
                        status=ValidationFieldStatus.VALID,
                        severity=ValidationSeverity.INFO,
                        message=(
                            f"Credit note sign ({'negative' if tot < 0 else 'positive'}) "
                            "accepted under active convention."
                        ),
                        actual_value=str(tot),
                        currency=hdr_cur_up,
                    )
                )
        else:
            checks.append(
                ValidationCheckResult(
                    check_id="sign_standard_ok",
                    rule_id="sign_convention",
                    check_group="currency_sign",
                    status=ValidationFieldStatus.VALID,
                    severity=ValidationSeverity.INFO,
                    message="Document total sign matches document category.",
                    actual_value=str(tot),
                    currency=hdr_cur_up,
                )
            )

    return tuple(checks)


def validate_cross_field_consistency(
    rec: CanonicalInvoiceRecord, cfg: Dex6Config
) -> tuple[ValidationCheckResult, ...]:
    """Check cross-field consistency without assuming entity identity or legal compliance."""
    del cfg
    checks: list[ValidationCheckResult] = []

    if rec.vendor_info.vendor_tax_id.value and not rec.vendor_info.vendor_name.value:
        checks.append(
            ValidationCheckResult(
                check_id="xref_tax_id_no_vendor",
                rule_id="cross_vendor_tax_name",
                check_group="cross_field",
                status=ValidationFieldStatus.REVIEW_REQUIRED,
                severity=ValidationSeverity.MEDIUM,
                message="vendor_tax_id is present but vendor_name could not be extracted.",
                actual_value=rec.vendor_info.vendor_tax_id.value,
                category=Dex6ExceptionCategory.REQUIRED_FIELD_MISSING,
                recommended_action="Confirm vendor name on page 1 header.",
            )
        )

    if rec.document_info.document_type is DocumentCategory.CREDIT_NOTE:
        if not (
            rec.references.vendor_reference.value
            or rec.references.contract_reference.value
            or rec.references.other_document_references
        ):
            checks.append(
                ValidationCheckResult(
                    check_id="xref_cn_no_orig_ref",
                    rule_id="cross_credit_note_ref",
                    check_group="cross_field",
                    status=ValidationFieldStatus.VALID_WITH_WARNING,
                    severity=ValidationSeverity.LOW,
                    message=(
                        "Credit note does not cite an original invoice/vendor reference "
                        "(informational; configure require_original_ref_for_credit_note if needed)."
                    ),
                    category=Dex6ExceptionCategory.REFERENCE_CONFLICT,
                    recommended_action="Link original invoice reference during manual review.",
                )
            )

    if (
        rec.buyer_info.buyer_name.value
        and rec.vendor_info.vendor_name.value
        and rec.buyer_info.buyer_name.value.strip().lower()
        == rec.vendor_info.vendor_name.value.strip().lower()
    ):
        checks.append(
            ValidationCheckResult(
                check_id="xref_same_vendor_buyer",
                rule_id="cross_party_distinct",
                check_group="cross_field",
                status=ValidationFieldStatus.REVIEW_REQUIRED,
                severity=ValidationSeverity.MEDIUM,
                message="Extracted vendor_name and buyer_name are identical; verify party roles.",
                actual_value=rec.vendor_info.vendor_name.value,
                category=Dex6ExceptionCategory.CLASSIFICATION_CONFLICT,
                recommended_action="Inspect vendor vs buyer block assignment.",
            )
        )

    if rec.document_info.source_page_count <= 0:
        checks.append(
            ValidationCheckResult(
                check_id="xref_zero_pages",
                rule_id="document_structure_pages",
                check_group="cross_field",
                status=ValidationFieldStatus.INVALID,
                severity=ValidationSeverity.CRITICAL,
                message="Canonical invoice record reports zero source pages.",
                actual_value=str(rec.document_info.source_page_count),
                category=Dex6ExceptionCategory.DOCUMENT_STRUCTURE_ERROR,
                recommended_action="Re-inspect upstream DEX-4 segmentation output.",
            )
        )

    if rec.errors:
        checks.append(
            ValidationCheckResult(
                check_id="xref_upstream_errors",
                rule_id="upstream_extraction_errors",
                check_group="cross_field",
                status=ValidationFieldStatus.REVIEW_REQUIRED,
                severity=ValidationSeverity.HIGH,
                message=f"Upstream extraction recorded {len(rec.errors)} error(s).",
                actual_value=str(len(rec.errors)),
                category=Dex6ExceptionCategory.DOCUMENT_STRUCTURE_ERROR,
                recommended_action="Inspect upstream DEX-1..DEX-5 diagnostics.",
            )
        )

    return tuple(checks)
