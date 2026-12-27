"""Exact-Decimal financial, tax, and line-item validation engines (DEX-6).

Every monetary calculation uses `decimal.Decimal` — zero binary floating-point arithmetic.
Never rounds or modifies source DEX-5 values to force a match; records expected value,
extracted value, exact difference, tolerance, and rule ID.

Does NOT claim country-specific legal tax compliance.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from workora_engine.services.document_extraction.dex4_models import DocumentCategory
from workora_engine.services.document_extraction.dex5_models import (
    CanonicalInvoiceRecord,
    FieldStatus,
    LineItemRecord,
)
from workora_engine.services.document_extraction.dex6_models import (
    Dex6Config,
    Dex6ExceptionCategory,
    DiscountMode,
    LineItemValidationResult,
    TaxPricingMode,
    ValidationCheckResult,
    ValidationFieldStatus,
    ValidationSeverity,
)

_ZERO = Decimal("0")
_HUNDRED = Decimal("100")


def _finite_dec(val: Decimal | None) -> bool:
    return isinstance(val, Decimal) and not val.is_nan() and not val.is_infinite()


def _quantize_expected(val: Decimal, currency: str | None, cfg: Dex6Config) -> Decimal:
    """Round ONLY the engine's computed expected value for display; never touch source values."""
    decs = cfg.rounding_policy.decimals_for(currency)
    exp = Decimal(10) ** (-decs)
    try:
        return val.quantize(exp, rounding=cfg.rounding_policy.rounding_constant())
    except InvalidOperation:
        return val


def _line_fingerprint(li: LineItemRecord) -> tuple[str, str, str, str]:
    return (
        (li.description or "").strip().lower(),
        str(li.quantity) if li.quantity is not None else "",
        str(li.unit_price) if li.unit_price is not None else "",
        str(li.line_total) if li.line_total is not None else "",
    )


def validate_line_items(
    rec: CanonicalInvoiceRecord, cfg: Dex6Config
) -> tuple[tuple[LineItemValidationResult, ...], tuple[ValidationCheckResult, ...]]:
    """Validate each line item independently (preserving service/flat-fee & credit rows)."""
    hdr_cur = rec.financials.currency.value
    line_tol = cfg.rounding_policy.effective_tolerance(cfg.rounding_policy.line_tolerance, hdr_cur)
    profile = cfg.calculation_profile
    is_credit = rec.document_info.document_type is DocumentCategory.CREDIT_NOTE

    results: list[LineItemValidationResult] = []
    batch_checks: list[ValidationCheckResult] = []
    seen_fps: dict[tuple[str, str, str, str], int] = {}
    prev_line_no: int | None = None

    for li in rec.line_items:
        checks: list[ValidationCheckResult] = []
        issues: list[str] = []
        li_cur = li.currency or hdr_cur
        li_tol = cfg.rounding_policy.effective_tolerance(cfg.rounding_policy.line_tolerance, li_cur)
        src_ref = (li.source_row_id,) if li.source_row_id else (f"p{li.source_page}",)

        if not (li.description and li.description.strip()):
            issues.append("Missing line-item description.")
            checks.append(
                ValidationCheckResult(
                    check_id=f"li_{li.source_line_number}_desc",
                    rule_id="line_description_present",
                    check_group="line_item",
                    status=ValidationFieldStatus.MISSING,
                    severity=ValidationSeverity.MEDIUM,
                    message=f"Line {li.source_line_number}: missing description.",
                    source_refs=src_ref,
                    category=Dex6ExceptionCategory.LINE_ITEM_MISMATCH,
                    recommended_action="Inspect source table row for description text.",
                )
            )

        if not li.source_row_id and not li.raw_row_text:
            issues.append("Missing line-item source evidence.")
            checks.append(
                ValidationCheckResult(
                    check_id=f"li_{li.source_line_number}_evidence",
                    rule_id="line_evidence_present",
                    check_group="line_item",
                    status=ValidationFieldStatus.VALID_WITH_WARNING,
                    severity=ValidationSeverity.MEDIUM,
                    message=f"Line {li.source_line_number}: missing source row evidence.",
                    category=Dex6ExceptionCategory.SOURCE_EVIDENCE_MISSING,
                    recommended_action="Verify line origin on source page.",
                )
            )

        if li.review_required or li.status in {FieldStatus.REVIEW_REQUIRED, FieldStatus.AMBIGUOUS}:
            issues.append("Line item flagged for review upstream by DEX-5.")
            checks.append(
                ValidationCheckResult(
                    check_id=f"li_{li.source_line_number}_upstream",
                    rule_id="line_upstream_review",
                    check_group="line_item",
                    status=ValidationFieldStatus.REVIEW_REQUIRED,
                    severity=ValidationSeverity.MEDIUM,
                    message=(
                        f"Line {li.source_line_number}: upstream DEX-5 flagged row for review "
                        f"({'; '.join(li.warnings) or 'malformed/unmapped row'})."
                    ),
                    source_refs=src_ref,
                    category=Dex6ExceptionCategory.LINE_ITEM_MISMATCH,
                    recommended_action="Inspect raw table row manually.",
                )
            )

        # Invalid discount / tax rate bounds
        if li.discount_rate is not None and (
            li.discount_rate < _ZERO or li.discount_rate > _HUNDRED
        ):
            issues.append("Line discount_rate outside 0..100%.")
            checks.append(
                ValidationCheckResult(
                    check_id=f"li_{li.source_line_number}_disc_rate",
                    rule_id="line_discount_rate_bounds",
                    check_group="line_item",
                    status=ValidationFieldStatus.INVALID,
                    severity=ValidationSeverity.HIGH,
                    message=f"Line {li.source_line_number}: discount_rate out of 0..100%.",
                    expected_value="0..100",
                    actual_value=str(li.discount_rate),
                    source_refs=src_ref,
                    category=Dex6ExceptionCategory.LINE_ITEM_MISMATCH,
                    recommended_action="Verify discount percentage on source line.",
                )
            )
        if li.tax_rate is not None and (li.tax_rate < _ZERO or li.tax_rate > _HUNDRED):
            issues.append("Line tax_rate outside 0..100%.")
            checks.append(
                ValidationCheckResult(
                    check_id=f"li_{li.source_line_number}_tax_rate",
                    rule_id="line_tax_rate_bounds",
                    check_group="line_item",
                    status=ValidationFieldStatus.INVALID,
                    severity=ValidationSeverity.HIGH,
                    message=f"Line {li.source_line_number}: tax_rate out of 0..100%.",
                    expected_value="0..100",
                    actual_value=str(li.tax_rate),
                    source_refs=src_ref,
                    category=Dex6ExceptionCategory.TAX_MISMATCH,
                    recommended_action="Verify tax rate on source line.",
                )
            )

        # Quantity-free flat-fee / service lines are legitimate when configured!
        if li.quantity is None and li.unit_price is None and li.line_total is not None:
            if profile.allow_missing_quantity_for_services:
                checks.append(
                    ValidationCheckResult(
                        check_id=f"li_{li.source_line_number}_service_flat",
                        rule_id="line_service_flat_fee",
                        check_group="line_item",
                        status=ValidationFieldStatus.VALID,
                        severity=ValidationSeverity.INFO,
                        message=(
                            f"Line {li.source_line_number}: quantity-free / flat-fee line accepted."
                        ),
                        actual_value=str(li.line_total),
                        currency=li_cur,
                        source_refs=src_ref,
                    )
                )
            else:
                issues.append("Missing quantity on line item.")
                checks.append(
                    ValidationCheckResult(
                        check_id=f"li_{li.source_line_number}_qty_missing",
                        rule_id="line_quantity_required",
                        check_group="line_item",
                        status=ValidationFieldStatus.MISSING,
                        severity=ValidationSeverity.MEDIUM,
                        message=f"Line {li.source_line_number}: quantity required by profile.",
                        source_refs=src_ref,
                        category=Dex6ExceptionCategory.LINE_ITEM_MISMATCH,
                        recommended_action="Confirm quantity or enable flat-fee service profile.",
                    )
                )

        # Line arithmetic: quantity * unit_price -> discount -> tax (exact Decimal!).
        qty = li.quantity
        u_price = li.unit_price
        if qty is not None and u_price is not None and _finite_dec(qty) and _finite_dec(u_price):
            gross = qty * u_price
            after_disc = gross
            d_amt = li.discount_amount
            d_rate = li.discount_rate
            if d_amt is not None and _finite_dec(d_amt):
                after_disc = gross - abs(d_amt) if gross >= _ZERO else gross + abs(d_amt)
            elif d_rate is not None and _finite_dec(d_rate) and _ZERO <= d_rate <= _HUNDRED:
                after_disc = gross * (_HUNDRED - d_rate) / _HUNDRED

            # Check line_subtotal if present.
            l_sub = li.line_subtotal
            if l_sub is not None and _finite_dec(l_sub):
                diff_sub = l_sub - after_disc
                if abs(diff_sub) <= li_tol:
                    checks.append(
                        ValidationCheckResult(
                            check_id=f"li_{li.source_line_number}_sub_ok",
                            rule_id="line_arithmetic_subtotal",
                            check_group="line_item",
                            status=(
                                ValidationFieldStatus.VALID
                                if diff_sub == _ZERO
                                else ValidationFieldStatus.VALID_WITH_WARNING
                            ),
                            severity=ValidationSeverity.INFO,
                            message=(
                                f"Line {li.source_line_number}: subtotal matches "
                                "qty * unit_price (after discount)."
                            ),
                            expected_value=str(_quantize_expected(after_disc, li_cur, cfg)),
                            actual_value=str(l_sub),
                            difference=diff_sub,
                            tolerance=li_tol,
                            currency=li_cur,
                            source_refs=src_ref,
                        )
                    )
                else:
                    issues.append(f"Line subtotal mismatch (diff={diff_sub}).")
                    checks.append(
                        ValidationCheckResult(
                            check_id=f"li_{li.source_line_number}_sub_bad",
                            rule_id="line_arithmetic_subtotal",
                            check_group="line_item",
                            status=ValidationFieldStatus.INVALID,
                            severity=ValidationSeverity.HIGH,
                            message=(
                                f"Line {li.source_line_number}: subtotal does not match "
                                "qty * unit_price (after discount)."
                            ),
                            expected_value=str(_quantize_expected(after_disc, li_cur, cfg)),
                            actual_value=str(l_sub),
                            difference=diff_sub,
                            tolerance=li_tol,
                            currency=li_cur,
                            source_refs=src_ref,
                            category=Dex6ExceptionCategory.LINE_ITEM_MISMATCH,
                            recommended_action="Verify quantity, unit price, discount, and subtotal.",  # noqa: E501
                        )
                    )

            # Check line_total against after_disc (+ line tax if explicit & tax-exclusive).
            l_tot = li.line_total
            if l_tot is not None and _finite_dec(l_tot):
                expected_tot = after_disc
                if profile.tax_pricing_mode is not TaxPricingMode.TAX_INCLUSIVE:
                    t_amt = li.tax_amount
                    t_rate = li.tax_rate
                    if t_amt is not None and _finite_dec(t_amt):
                        expected_tot = after_disc + t_amt
                    elif (
                        t_rate is not None
                        and _finite_dec(t_rate)
                        and _ZERO <= t_rate <= _HUNDRED
                        and abs(l_tot - after_disc) > li_tol
                    ):
                        expected_tot = after_disc + (after_disc * t_rate / _HUNDRED)

                diff_tot = l_tot - expected_tot
                if abs(diff_tot) <= li_tol:
                    checks.append(
                        ValidationCheckResult(
                            check_id=f"li_{li.source_line_number}_tot_ok",
                            rule_id="line_arithmetic_total",
                            check_group="line_item",
                            status=(
                                ValidationFieldStatus.VALID
                                if diff_tot == _ZERO
                                else ValidationFieldStatus.VALID_WITH_WARNING
                            ),
                            severity=ValidationSeverity.INFO,
                            message=(
                                f"Line {li.source_line_number}: line total matches calculation"
                                + (" within tolerance." if diff_tot != _ZERO else ".")
                            ),
                            expected_value=str(_quantize_expected(expected_tot, li_cur, cfg)),
                            actual_value=str(l_tot),
                            difference=diff_tot,
                            tolerance=li_tol,
                            currency=li_cur,
                            source_refs=src_ref,
                        )
                    )
                else:
                    # Sign contradiction check (e.g., positive qty * price with negative total).
                    if not is_credit and expected_tot > _ZERO and l_tot < _ZERO:
                        sev = ValidationSeverity.HIGH
                        msg = (
                            f"Line {li.source_line_number}: negative line_total contradicts "
                            "positive quantity and unit price."
                        )
                    else:
                        sev = ValidationSeverity.HIGH
                        msg = (
                            f"Line {li.source_line_number}: line_total differs from calculated "
                            "expected value beyond tolerance."
                        )
                    issues.append(msg)
                    checks.append(
                        ValidationCheckResult(
                            check_id=f"li_{li.source_line_number}_tot_bad",
                            rule_id="line_arithmetic_total",
                            check_group="line_item",
                            status=ValidationFieldStatus.INVALID,
                            severity=sev,
                            message=msg,
                            expected_value=str(_quantize_expected(expected_tot, li_cur, cfg)),
                            actual_value=str(l_tot),
                            difference=diff_tot,
                            tolerance=li_tol,
                            currency=li_cur,
                            source_refs=src_ref,
                            category=Dex6ExceptionCategory.LINE_ITEM_MISMATCH,
                            recommended_action="Check OCR digits, discount, or line tax handling.",
                        )
                    )
        elif li.line_total is not None:
            checks.append(
                ValidationCheckResult(
                    check_id=f"li_{li.source_line_number}_arith_na",
                    rule_id="line_arithmetic_total",
                    check_group="line_item",
                    status=ValidationFieldStatus.NOT_ASSESSED,
                    severity=ValidationSeverity.INFO,
                    message=(
                        f"Line {li.source_line_number}: arithmetic not assessed "
                        "(quantity or unit_price absent)."
                    ),
                    actual_value=str(li.line_total),
                    currency=li_cur,
                    source_refs=src_ref,
                )
            )

        # Duplicate row indicator inside the same invoice (never deleted!).
        fp = _line_fingerprint(li)
        if fp[0] or fp[3]:
            if fp in seen_fps:
                issues.append(
                    f"Possible duplicate extracted row (matches line {seen_fps[fp]})."
                )
                checks.append(
                    ValidationCheckResult(
                        check_id=f"li_{li.source_line_number}_dup_row",
                        rule_id="line_duplicate_row",
                        check_group="line_item",
                        status=ValidationFieldStatus.VALID_WITH_WARNING,
                        severity=ValidationSeverity.MEDIUM,
                        message=(
                            f"Line {li.source_line_number} duplicates line {seen_fps[fp]} "
                            "(retained; may be legitimate repeated charge or extraction dup)."
                        ),
                        actual_value=li.description,
                        source_refs=src_ref,
                        category=Dex6ExceptionCategory.DUPLICATE_INDICATOR,
                        recommended_action="Verify whether repeated charge is intentional.",
                    )
                )
            else:
                seen_fps[fp] = li.source_line_number

        # Suspicious non-monotonic line numbering.
        if prev_line_no is not None and li.source_line_number <= prev_line_no:
            batch_checks.append(
                ValidationCheckResult(
                    check_id=f"li_order_{li.source_line_number}",
                    rule_id="line_numbering_order",
                    check_group="line_item",
                    status=ValidationFieldStatus.VALID_WITH_WARNING,
                    severity=ValidationSeverity.LOW,
                    message=(
                        f"Non-increasing source_line_number ({prev_line_no} -> "
                        f"{li.source_line_number})."
                    ),
                    source_refs=src_ref,
                    category=Dex6ExceptionCategory.DOCUMENT_STRUCTURE_ERROR,
                    recommended_action="Check multi-page table stitching order.",
                )
            )
        prev_line_no = li.source_line_number

        if any(c.status is ValidationFieldStatus.INVALID for c in checks):
            row_status = ValidationFieldStatus.INVALID
        elif any(c.status is ValidationFieldStatus.MISSING for c in checks):
            row_status = ValidationFieldStatus.MISSING
        elif any(c.status is ValidationFieldStatus.REVIEW_REQUIRED for c in checks):
            row_status = ValidationFieldStatus.REVIEW_REQUIRED
        elif any(c.status is ValidationFieldStatus.VALID_WITH_WARNING for c in checks):
            row_status = ValidationFieldStatus.VALID_WITH_WARNING
        elif any(c.status is ValidationFieldStatus.VALID for c in checks):
            row_status = ValidationFieldStatus.VALID
        else:
            row_status = ValidationFieldStatus.NOT_ASSESSED

        results.append(
            LineItemValidationResult(
                line_item_id=li.line_item_id,
                source_line_number=li.source_line_number,
                status=row_status,
                checks=tuple(checks),
                issues=tuple(issues),
            )
        )

    del line_tol
    return tuple(results), tuple(batch_checks)


def validate_tax_consistency(
    rec: CanonicalInvoiceRecord, cfg: Dex6Config
) -> tuple[ValidationCheckResult, ...]:
    """Validate internal tax-entry consistency without claiming legal tax compliance."""
    checks: list[ValidationCheckResult] = []
    cur = rec.financials.currency.value
    tax_tol = cfg.rounding_policy.effective_tolerance(cfg.rounding_policy.tax_tolerance, cur)
    hdr_tax = rec.financials.tax_amount.value
    tax_entries = rec.tax_entries

    if not tax_entries and hdr_tax is None:
        return (
            ValidationCheckResult(
                check_id="tax_not_assessed",
                rule_id="tax_internal_consistency",
                check_group="tax",
                status=ValidationFieldStatus.NOT_ASSESSED,
                severity=ValidationSeverity.INFO,
                message=(
                    "No tax breakdown or header tax amount present; tax consistency not assessed. "
                    "Legal tax compliance is not verified by DEX-6."
                ),
            ),
        )

    sum_entry_tax = _ZERO
    has_any_entry_amt = False
    for idx, te in enumerate(tax_entries, start=1):
        src_ref = (te.source_element_id,) if te.source_element_id else (f"p{te.source_page}",)
        if te.tax_rate is not None:
            if not _finite_dec(te.tax_rate) or te.tax_rate < _ZERO or te.tax_rate > _HUNDRED:
                checks.append(
                    ValidationCheckResult(
                        check_id=f"tax_{idx}_rate_bad",
                        rule_id="tax_rate_bounds",
                        check_group="tax",
                        status=ValidationFieldStatus.INVALID,
                        severity=ValidationSeverity.HIGH,
                        message=f"Tax entry {idx} ({te.tax_type or 'TAX'}): rate out of 0..100%.",
                        expected_value="0..100",
                        actual_value=str(te.tax_rate),
                        source_refs=src_ref,
                        category=Dex6ExceptionCategory.TAX_MISMATCH,
                        recommended_action="Verify extracted tax rate.",
                    )
                )
            elif (
                cfg.tax_profile_configured
                and cfg.configured_tax_rates
                and te.tax_rate not in cfg.configured_tax_rates
            ):
                checks.append(
                    ValidationCheckResult(
                        check_id=f"tax_{idx}_rate_unconfigured",
                        rule_id="tax_rate_configured_profile",
                        check_group="tax",
                        status=ValidationFieldStatus.REVIEW_REQUIRED,
                        severity=ValidationSeverity.MEDIUM,
                        message=(
                            f"Tax rate {te.tax_rate}% is not in configured tax profile rates "
                            "(does not assert legal invalidity)."
                        ),
                        actual_value=str(te.tax_rate),
                        source_refs=src_ref,
                        category=Dex6ExceptionCategory.TAX_MISMATCH,
                        recommended_action=(
                            "Confirm tax rate against configured jurisdiction profile."
                        ),
                    )
                )

        te_amt = te.tax_amount
        if te_amt is not None and _finite_dec(te_amt):
            sum_entry_tax += te_amt
            has_any_entry_amt = True

        te_base = te.taxable_base
        te_rate = te.tax_rate
        if (
            te_base is not None
            and te_rate is not None
            and te_amt is not None
            and _finite_dec(te_base)
            and _finite_dec(te_rate)
            and _finite_dec(te_amt)
        ):
            expected_t = te_base * te_rate / _HUNDRED
            diff_t = te_amt - expected_t
            if abs(diff_t) <= tax_tol:
                checks.append(
                    ValidationCheckResult(
                        check_id=f"tax_{idx}_calc_ok",
                        rule_id="tax_entry_arithmetic",
                        check_group="tax",
                        status=(
                            ValidationFieldStatus.VALID
                            if diff_t == _ZERO
                            else ValidationFieldStatus.VALID_WITH_WARNING
                        ),
                        severity=ValidationSeverity.INFO,
                        message=(
                            f"Tax entry {idx}: taxable_base * rate/100 matches tax_amount"
                            + (" within tolerance." if diff_t != _ZERO else ".")
                        ),
                        expected_value=str(_quantize_expected(expected_t, cur, cfg)),
                        actual_value=str(te_amt),
                        difference=diff_t,
                        tolerance=tax_tol,
                        currency=cur,
                        source_refs=src_ref,
                    )
                )
            else:
                checks.append(
                    ValidationCheckResult(
                        check_id=f"tax_{idx}_calc_bad",
                        rule_id="tax_entry_arithmetic",
                        check_group="tax",
                        status=ValidationFieldStatus.INVALID,
                        severity=ValidationSeverity.HIGH,
                        message=(
                            f"Tax entry {idx}: tax_amount does not match "
                            "taxable_base * tax_rate / 100."
                        ),
                        expected_value=str(_quantize_expected(expected_t, cur, cfg)),
                        actual_value=str(te_amt),
                        difference=diff_t,
                        tolerance=tax_tol,
                        currency=cur,
                        source_refs=src_ref,
                        category=Dex6ExceptionCategory.TAX_MISMATCH,
                        recommended_action="Verify taxable base, tax rate, and tax amount.",
                    )
                )

    # Compare sum of tax entries against header tax_amount.
    if has_any_entry_amt and hdr_tax is not None and _finite_dec(hdr_tax):
        diff_hdr = hdr_tax - sum_entry_tax
        if abs(diff_hdr) <= tax_tol:
            checks.append(
                ValidationCheckResult(
                    check_id="tax_sum_vs_header_ok",
                    rule_id="tax_breakdown_reconciles_header",
                    check_group="tax",
                    status=(
                        ValidationFieldStatus.VALID
                        if diff_hdr == _ZERO
                        else ValidationFieldStatus.VALID_WITH_WARNING
                    ),
                    severity=ValidationSeverity.INFO,
                    message="Tax breakdown entries match header tax_amount.",
                    expected_value=str(_quantize_expected(sum_entry_tax, cur, cfg)),
                    actual_value=str(hdr_tax),
                    difference=diff_hdr,
                    tolerance=tax_tol,
                    currency=cur,
                )
            )
        else:
            checks.append(
                ValidationCheckResult(
                    check_id="tax_sum_vs_header_bad",
                    rule_id="tax_breakdown_reconciles_header",
                    check_group="tax",
                    status=ValidationFieldStatus.INVALID,
                    severity=ValidationSeverity.HIGH,
                    message="Sum of extracted tax entries does not match header tax_amount.",
                    expected_value=str(_quantize_expected(sum_entry_tax, cur, cfg)),
                    actual_value=str(hdr_tax),
                    difference=diff_hdr,
                    tolerance=tax_tol,
                    currency=cur,
                    category=Dex6ExceptionCategory.TAX_MISMATCH,
                    recommended_action="Review multi-rate tax breakdown lines vs header tax.",
                )
            )

    # Cross-check header tax rate vs taxable_amount when both exist.
    taxable = rec.financials.taxable_amount.value
    first_rate = tax_entries[0].tax_rate if len(tax_entries) == 1 else None
    if (
        taxable is not None
        and hdr_tax is not None
        and first_rate is not None
        and _finite_dec(taxable)
        and _finite_dec(hdr_tax)
        and _finite_dec(first_rate)
    ):
        exp = taxable * first_rate / _HUNDRED
        diff = hdr_tax - exp
        if abs(diff) > tax_tol:
            checks.append(
                ValidationCheckResult(
                    check_id="tax_header_taxable_mismatch",
                    rule_id="tax_header_vs_taxable_base",
                    check_group="tax",
                    status=ValidationFieldStatus.INVALID,
                    severity=ValidationSeverity.HIGH,
                    message="Header tax_amount differs from taxable_amount * tax_rate / 100.",
                    expected_value=str(_quantize_expected(exp, cur, cfg)),
                    actual_value=str(hdr_tax),
                    difference=diff,
                    tolerance=tax_tol,
                    currency=cur,
                    category=Dex6ExceptionCategory.TAX_MISMATCH,
                    recommended_action="Verify tax base and rounding convention.",
                )
            )

    if not checks:
        checks.append(
            ValidationCheckResult(
                check_id="tax_insufficient_data",
                rule_id="tax_internal_consistency",
                check_group="tax",
                status=ValidationFieldStatus.NOT_ASSESSED,
                severity=ValidationSeverity.INFO,
                message=(
                    "Insufficient tax breakdown fields to verify tax arithmetic; "
                    "not assessed (legal tax compliance is outside DEX-6)."
                ),
            )
        )
    return tuple(checks)


def _infer_tax_mode(rec: CanonicalInvoiceRecord, cfg: Dex6Config) -> TaxPricingMode:
    configured = cfg.calculation_profile.tax_pricing_mode
    if configured is not TaxPricingMode.AUTO:
        return configured
    ind = (rec.financials.tax_inclusive_indicator or "").upper()
    if ind == "TAX_INCLUSIVE":
        return TaxPricingMode.TAX_INCLUSIVE
    if ind == "TAX_EXCLUSIVE":
        return TaxPricingMode.TAX_EXCLUSIVE
    return TaxPricingMode.TAX_EXCLUSIVE


def validate_financial_totals(
    rec: CanonicalInvoiceRecord, cfg: Dex6Config
) -> tuple[ValidationCheckResult, ...]:
    """Validate line-sum vs subtotal, grand total under profile, and payment balance."""
    checks: list[ValidationCheckResult] = []
    fin = rec.financials
    cur = fin.currency.value
    inv_tol = cfg.rounding_policy.effective_tolerance(cfg.rounding_policy.invoice_tolerance, cur)
    profile = cfg.calculation_profile
    tax_mode = _infer_tax_mode(rec, cfg)

    subtotal = fin.subtotal.value
    tax = fin.tax_amount.value
    disc = fin.discount_amount.value
    ship = fin.shipping_amount.value
    other = fin.other_charges.value
    wh = fin.withholding_amount.value
    rnd = fin.rounding_amount.value
    total = fin.total_amount.value
    paid = fin.amount_paid.value
    bal = fin.balance_due.value

    # A. Sum of line items vs header subtotal (only when lines are clean & single-currency!).
    line_curs = {li.currency.upper() for li in rec.line_items if li.currency}
    mixed_cur = len(line_curs) > 1 or (
        cur is not None and any(c != cur.upper() for c in line_curs)
    )
    if rec.line_items and not mixed_cur and subtotal is not None and _finite_dec(subtotal):
        sub_vals = [li.line_subtotal for li in rec.line_items if _finite_dec(li.line_subtotal)]
        tot_vals = [li.line_total for li in rec.line_items if _finite_dec(li.line_total)]
        has_missing_line = False
        chosen_sum: Decimal | None = None
        basis = ""
        if len(sub_vals) == len(rec.line_items):
            chosen_sum = sum((v for v in sub_vals if v is not None), _ZERO)
            basis = "sum(line_subtotal)"
        elif len(tot_vals) == len(rec.line_items):
            chosen_sum = sum((v for v in tot_vals if v is not None), _ZERO)
            basis = "sum(line_total)"
        else:
            has_missing_line = True

        if chosen_sum is not None and not has_missing_line:
            diff_lsub = subtotal - chosen_sum
            if abs(diff_lsub) <= inv_tol:
                checks.append(
                    ValidationCheckResult(
                        check_id="fin_lines_vs_subtotal_ok",
                        rule_id="subtotal_matches_lines",
                        check_group="financial",
                        status=(
                            ValidationFieldStatus.VALID
                            if diff_lsub == _ZERO
                            else ValidationFieldStatus.VALID_WITH_WARNING
                        ),
                        severity=ValidationSeverity.INFO,
                        message=(
                            f"Header subtotal matches {basis}"
                            + (" within tolerance." if diff_lsub != _ZERO else ".")
                        ),
                        expected_value=str(_quantize_expected(chosen_sum, cur, cfg)),
                        actual_value=str(subtotal),
                        difference=diff_lsub,
                        tolerance=inv_tol,
                        currency=cur,
                    )
                )
            else:
                # Could be tax-inclusive line totals summed vs pre-tax subtotal!
                checks.append(
                    ValidationCheckResult(
                        check_id="fin_lines_vs_subtotal_bad",
                        rule_id="subtotal_matches_lines",
                        check_group="financial",
                        status=ValidationFieldStatus.INVALID,
                        severity=ValidationSeverity.HIGH,
                        message=(
                            f"Header subtotal differs from {basis} beyond tolerance "
                            f"(active tax_mode={tax_mode.value})."
                        ),
                        expected_value=str(_quantize_expected(chosen_sum, cur, cfg)),
                        actual_value=str(subtotal),
                        difference=diff_lsub,
                        tolerance=inv_tol,
                        currency=cur,
                        category=Dex6ExceptionCategory.FINANCIAL_MISMATCH,
                        recommended_action=(
                            "Verify missing/malformed rows, discounts, or tax-inclusive pricing."
                        ),
                    )
                )
        else:
            checks.append(
                ValidationCheckResult(
                    check_id="fin_lines_vs_subtotal_na",
                    rule_id="subtotal_matches_lines",
                    check_group="financial",
                    status=ValidationFieldStatus.NOT_ASSESSED,
                    severity=ValidationSeverity.INFO,
                    message="Line-sum vs subtotal not assessed: one or more lines lack amounts.",
                    currency=cur,
                )
            )
    elif rec.line_items and mixed_cur:
        checks.append(
            ValidationCheckResult(
                check_id="fin_lines_vs_subtotal_mixed_cur",
                rule_id="subtotal_matches_lines",
                check_group="financial",
                status=ValidationFieldStatus.NOT_ASSESSED,
                severity=ValidationSeverity.INFO,
                message="Skipped line summation due to mixed currencies (zero FX conversion).",
            )
        )

    # B. Grand total formula under explicit FinancialCalculationProfile.
    if subtotal is not None and total is not None and _finite_dec(subtotal) and _finite_dec(total):
        expected = subtotal
        if disc is not None and _finite_dec(disc):
            if profile.discount_mode is DiscountMode.BEFORE_TAX:
                expected = expected - abs(disc)
        if tax_mode is TaxPricingMode.TAX_EXCLUSIVE and tax is not None and _finite_dec(tax):
            expected = expected + tax
        if (
            disc is not None
            and _finite_dec(disc)
            and profile.discount_mode is DiscountMode.AFTER_TAX
        ):
            expected = expected - abs(disc)
        if profile.include_shipping_in_total and ship is not None and _finite_dec(ship):
            expected = expected + ship
        if profile.include_other_charges_in_total and other is not None and _finite_dec(other):
            expected = expected + other
        if profile.include_rounding_in_total and rnd is not None and _finite_dec(rnd):
            expected = expected + rnd
        if profile.withholding_deducts_from_total and wh is not None and _finite_dec(wh):
            expected = expected - abs(wh)

        diff_gt = total - expected
        if abs(diff_gt) <= inv_tol:
            checks.append(
                ValidationCheckResult(
                    check_id="fin_grand_total_ok",
                    rule_id="grand_total_formula",
                    check_group="financial",
                    status=(
                        ValidationFieldStatus.VALID
                        if diff_gt == _ZERO
                        else ValidationFieldStatus.VALID_WITH_WARNING
                    ),
                    severity=ValidationSeverity.INFO,
                    message=(
                        f"Grand total matches {tax_mode.value} / {profile.discount_mode.value} "
                        f"formula ({profile.profile_id})"
                        + (" within rounding tolerance." if diff_gt != _ZERO else ".")
                    ),
                    expected_value=str(_quantize_expected(expected, cur, cfg)),
                    actual_value=str(total),
                    difference=diff_gt,
                    tolerance=inv_tol,
                    currency=cur,
                )
            )
        else:
            # Large unexplained variance -> CRITICAL; smaller mismatch -> HIGH.
            sev = (
                ValidationSeverity.CRITICAL
                if abs(diff_gt) > max(Decimal("1.00"), inv_tol * Decimal("10"))
                else ValidationSeverity.HIGH
            )
            checks.append(
                ValidationCheckResult(
                    check_id="fin_grand_total_bad",
                    rule_id="grand_total_formula",
                    check_group="financial",
                    status=ValidationFieldStatus.INVALID,
                    severity=sev,
                    message=(
                        f"Grand total differs from calculated {tax_mode.value} / "
                        f"{profile.discount_mode.value} total beyond tolerance ({inv_tol})."
                    ),
                    expected_value=str(_quantize_expected(expected, cur, cfg)),
                    actual_value=str(total),
                    difference=diff_gt,
                    tolerance=inv_tol,
                    currency=cur,
                    category=Dex6ExceptionCategory.FINANCIAL_MISMATCH,
                    recommended_action=(
                        "Verify tax-inclusive/exclusive pricing, missing charges, or OCR digits."
                    ),
                )
            )
    else:
        checks.append(
            ValidationCheckResult(
                check_id="fin_grand_total_na",
                rule_id="grand_total_formula",
                check_group="financial",
                status=ValidationFieldStatus.NOT_ASSESSED,
                severity=ValidationSeverity.INFO,
                message="Grand total arithmetic not assessed (subtotal or total_amount missing).",
                currency=cur,
            )
        )

    # C. Tax-inclusive internal check: taxable_amount + tax_amount == total_amount (when present).
    taxable_val = fin.taxable_amount.value
    if (
        tax_mode is TaxPricingMode.TAX_INCLUSIVE
        and taxable_val is not None
        and tax is not None
        and total is not None
        and _finite_dec(taxable_val)
        and _finite_dec(tax)
        and _finite_dec(total)
    ):
        exp_incl = taxable_val + tax
        diff_incl = total - exp_incl
        if abs(diff_incl) > inv_tol:
            checks.append(
                ValidationCheckResult(
                    check_id="fin_tax_incl_base_bad",
                    rule_id="tax_inclusive_base_check",
                    check_group="financial",
                    status=ValidationFieldStatus.INVALID,
                    severity=ValidationSeverity.HIGH,
                    message="Tax-inclusive total differs from taxable_amount + tax_amount.",
                    expected_value=str(_quantize_expected(exp_incl, cur, cfg)),
                    actual_value=str(total),
                    difference=diff_incl,
                    tolerance=inv_tol,
                    currency=cur,
                    category=Dex6ExceptionCategory.FINANCIAL_MISMATCH,
                    recommended_action="Confirm tax-inclusive base and tax breakdown.",
                )
            )

    # D. Payment balance consistency: total_amount - amount_paid == balance_due.
    if (
        total is not None
        and paid is not None
        and bal is not None
        and _finite_dec(total)
        and _finite_dec(paid)
        and _finite_dec(bal)
    ):
        exp_bal = total - paid
        diff_bal = bal - exp_bal
        if abs(diff_bal) <= inv_tol:
            checks.append(
                ValidationCheckResult(
                    check_id="fin_balance_ok",
                    rule_id="payment_balance_formula",
                    check_group="financial",
                    status=(
                        ValidationFieldStatus.VALID
                        if diff_bal == _ZERO
                        else ValidationFieldStatus.VALID_WITH_WARNING
                    ),
                    severity=ValidationSeverity.INFO,
                    message="balance_due matches total_amount - amount_paid.",
                    expected_value=str(_quantize_expected(exp_bal, cur, cfg)),
                    actual_value=str(bal),
                    difference=diff_bal,
                    tolerance=inv_tol,
                    currency=cur,
                )
            )
        else:
            checks.append(
                ValidationCheckResult(
                    check_id="fin_balance_bad",
                    rule_id="payment_balance_formula",
                    check_group="financial",
                    status=ValidationFieldStatus.INVALID,
                    severity=ValidationSeverity.HIGH,
                    message="balance_due does not match total_amount - amount_paid.",
                    expected_value=str(_quantize_expected(exp_bal, cur, cfg)),
                    actual_value=str(bal),
                    difference=diff_bal,
                    tolerance=inv_tol,
                    currency=cur,
                    category=Dex6ExceptionCategory.FINANCIAL_MISMATCH,
                    recommended_action="Verify partial payment, deposit, or credit applied.",
                )
            )

    return tuple(checks)
