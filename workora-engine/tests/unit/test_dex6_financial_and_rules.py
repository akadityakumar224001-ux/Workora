"""Comprehensive unit tests for DEX-6 field, financial, tax, line, currency, and date rules."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from workora_engine.services.document_extraction import (
    BuyerInfoSection,
    CanonicalInvoiceRecord,
    CreditSignConvention,
    Dex6Config,
    DiscountMode,
    DocumentCategory,
    DocumentInfoSection,
    ExtractedField,
    ExtractionStatus,
    FieldCandidate,
    FieldStatus,
    FinancialAmountsSection,
    FinancialCalculationProfile,
    InvoiceDatesSection,
    InvoiceReferencesSection,
    LineItemRecord,
    PaymentInfoSection,
    ReviewRecommendation,
    RoundingPolicy,
    TaxEntry,
    ValidationFieldStatus,
    ValidationOverallStatus,
    ValidationSeverity,
    VendorInfoSection,
    validate_invoice_record,
)


def _ef(
    name: str,
    val: Any,
    *,
    raw: str | None = None,
    status: FieldStatus | None = None,
    page: int | None = 1,
    elem: str | None = "p1_el1",
    src_text: str | None = "src",
    cands: tuple[FieldCandidate, ...] = (),
    sensitive: bool = False,
    method: str = "RULE_PATTERN",
    reason: str | None = None,
) -> ExtractedField[Any]:
    st = status if status is not None else (FieldStatus.EXTRACTED if val is not None else FieldStatus.MISSING)  # noqa: E501
    return ExtractedField(
        field_name=name,
        raw_value=raw if raw is not None else (str(val) if val is not None else None),
        value=val,
        source_text=src_text,
        source_page=page,
        source_element_id=elem,
        extraction_method=method,
        status=st,
        alternative_candidates=cands,
        is_sensitive=sensitive,
        uncertainty_reason=reason,
    )


def _make_record(
    *,
    doc_id: str = "doc_1",
    ddoc_id: str = "ddoc_1",
    ext_id: str = "ext_1",
    doc_type: DocumentCategory = DocumentCategory.INVOICE,
    vendor_name: str | None = "Acme Corp",
    vendor_tax_id: str | None = "GB123456789",
    buyer_name: str | None = "Beta Ltd",
    inv_no: str | None = "INV-100",
    doc_ref: str | None = "INV-100",
    inv_date: date | None = date(2026, 2, 10),
    due_date: date | None = date(2026, 3, 12),
    deliv_date: date | None = None,
    currency: str | None = "GBP",
    currency_status: FieldStatus | None = None,
    subtotal: Decimal | None = Decimal("100.00"),
    discount: Decimal | None = None,
    taxable: Decimal | None = None,
    tax: Decimal | None = Decimal("20.00"),
    shipping: Decimal | None = None,
    other: Decimal | None = None,
    withholding: Decimal | None = None,
    rounding: Decimal | None = None,
    total: Decimal | None = Decimal("120.00"),
    paid: Decimal | None = None,
    balance: Decimal | None = None,
    tax_inclusive: str | None = None,
    tax_entries: tuple[TaxEntry, ...] = (),
    line_items: tuple[LineItemRecord, ...] = (),
    iban: str | None = None,
    sha256: str = "a" * 64,
    page_count: int = 1,
    inv_no_extra: dict[str, Any] | None = None,
    inv_date_extra: dict[str, Any] | None = None,
    vendor_extra: dict[str, Any] | None = None,
) -> CanonicalInvoiceRecord:
    return CanonicalInvoiceRecord(
        document_info=DocumentInfoSection(
            document_id=doc_id,
            source_file_id="file_1",
            derived_document_id=ddoc_id,
            document_type=doc_type,
            document_reference=doc_ref,
            extraction_id=ext_id,
            extraction_version="dex5.rules.v1",
            schema_version="dex5.v1",
            source_page_count=page_count,
        ),
        vendor_info=VendorInfoSection(
            vendor_name=_ef("vendor_name", vendor_name, **(vendor_extra or {})),
            vendor_legal_name=_ef("vendor_legal_name", None),
            vendor_tax_id=_ef("vendor_tax_id", vendor_tax_id),
            vendor_registration_number=_ef("vendor_registration_number", None),
            vendor_address=_ef("vendor_address", None),
            vendor_email=_ef("vendor_email", None),
            vendor_phone=_ef("vendor_phone", None),
            vendor_country=_ef("vendor_country", None),
            vendor_bank_details=_ef("vendor_bank_details", iban, sensitive=True),
        ),
        buyer_info=BuyerInfoSection(
            buyer_name=_ef("buyer_name", buyer_name),
            buyer_legal_name=_ef("buyer_legal_name", None),
            buyer_tax_id=_ef("buyer_tax_id", None),
            buyer_address=_ef("buyer_address", None),
            billing_address=_ef("billing_address", None),
            shipping_address=_ef("shipping_address", None),
        ),
        references=InvoiceReferencesSection(
            invoice_number=_ef("invoice_number", inv_no, **(inv_no_extra or {})),
            purchase_order_number=_ef("purchase_order_number", None),
            delivery_note_reference=_ef("delivery_note_reference", None),
            vendor_reference=_ef("vendor_reference", None),
            customer_reference=_ef("customer_reference", None),
            contract_reference=_ef("contract_reference", None),
        ),
        dates=InvoiceDatesSection(
            invoice_date=_ef("invoice_date", inv_date, **(inv_date_extra or {})),
            due_date=_ef("due_date", due_date),
            service_date=_ef("service_date", None),
            delivery_date=_ef("delivery_date", deliv_date),
            order_date=_ef("order_date", None),
            tax_point_date=_ef("tax_point_date", None),
        ),
        financials=FinancialAmountsSection(
            currency=_ef("currency", currency, status=currency_status),
            subtotal=_ef("subtotal", subtotal),
            discount_amount=_ef("discount_amount", discount),
            taxable_amount=_ef("taxable_amount", taxable),
            tax_amount=_ef("tax_amount", tax),
            shipping_amount=_ef("shipping_amount", shipping),
            other_charges=_ef("other_charges", other),
            withholding_amount=_ef("withholding_amount", withholding),
            rounding_amount=_ef("rounding_amount", rounding),
            total_amount=_ef("total_amount", total),
            amount_paid=_ef("amount_paid", paid),
            balance_due=_ef("balance_due", balance),
            tax_inclusive_indicator=tax_inclusive,
        ),
        tax_entries=tax_entries,
        payment_info=PaymentInfoSection(
            payment_terms=_ef("payment_terms", "Net 30"),
            payment_method=_ef("payment_method", None),
            payment_reference=_ef("payment_reference", None),
            bank_account_name=_ef("bank_account_name", None, sensitive=True),
            bank_account_number=_ef("bank_account_number", None, sensitive=True),
            bank_identifier=_ef("bank_identifier", None, sensitive=True),
            remittance_information=_ef("remittance_information", None),
        ),
        line_items=line_items,
        extraction_status=ExtractionStatus.EXTRACTED,
        review_required=False,
        review_reasons=(),
        warnings=(),
        errors=(),
        source_sha256=sha256,
        page_numbers=(1,),
    )


def _li(
    idx: int,
    desc: str | None = "Item",
    qty: Decimal | None = Decimal("2"),
    price: Decimal | None = Decimal("50.00"),
    tot: Decimal | None = Decimal("100.00"),
    sub: Decimal | None = None,
    disc_amt: Decimal | None = None,
    disc_rate: Decimal | None = None,
    tax_rate: Decimal | None = None,
    tax_amt: Decimal | None = None,
    cur: str | None = "GBP",
    review: bool = False,
) -> LineItemRecord:
    return LineItemRecord(
        line_item_id=f"li_{idx}",
        source_line_number=idx,
        description=desc,
        product_code=None,
        sku=None,
        service_code=None,
        quantity=qty,
        unit_of_measure=None,
        unit_price=price,
        discount_rate=disc_rate,
        discount_amount=disc_amt,
        tax_rate=tax_rate,
        tax_amount=tax_amt,
        line_subtotal=sub,
        line_total=tot,
        currency=cur,
        source_page=1,
        source_table_id="t1",
        source_row_id=f"r{idx}",
        raw_row_text=f"{desc} {tot}",
        status=FieldStatus.REVIEW_REQUIRED if review else FieldStatus.EXTRACTED,
        review_required=review,
    )


def test_field_validation_missing_ambiguous_evidence_and_masking() -> None:
    c1 = FieldCandidate("INV-1", "INV-1", "INV-1", 1, None, "HEADER", "e1", "r1")
    c2 = FieldCandidate("INV-2", "INV-2", "INV-2", 1, None, "HEADER", "e2", "r2")
    rec = _make_record(
        total=None,
        inv_no="INV-1",
        inv_no_extra={"status": FieldStatus.AMBIGUOUS, "cands": (c1, c2)},
        vendor_extra={"page": None, "elem": None, "src_text": None},
        iban="GB29NWBK60161331926819",
    )
    rep = validate_invoice_record(rec, reference_today=date(2026, 3, 1))
    fmap = {f.field_name: f for f in rep.field_results}
    assert fmap["total_amount"].status is ValidationFieldStatus.MISSING
    assert fmap["total_amount"].severity is ValidationSeverity.CRITICAL
    assert fmap["invoice_number"].status is ValidationFieldStatus.AMBIGUOUS
    assert fmap["vendor_name"].status is ValidationFieldStatus.VALID_WITH_WARNING
    assert fmap["vendor_address"].status is ValidationFieldStatus.NOT_ASSESSED
    # CRITICAL overrides any strong dimension scores -> FAILED & REVIEW_REQUIRED!
    assert rep.final_status is ValidationOverallStatus.FAILED
    assert rep.review_recommendation is ReviewRecommendation.REVIEW_REQUIRED
    assert "GB29NWBK60161331926819" not in str(rep.to_public_dict())


def test_financial_arithmetic_profiles_tax_precision_and_balances() -> None:
    # 1. Exact large Decimal precision + shipping + rounding + partial payment.
    rec_ok = _make_record(
        subtotal=Decimal("9999999999999.99"),
        tax=Decimal("0.01"),
        shipping=Decimal("10.00"),
        other=Decimal("2.50"),
        rounding=Decimal("-0.01"),
        total=Decimal("10000000000012.49"),
        paid=Decimal("10000000000000.00"),
        balance=Decimal("12.49"),
        tax_entries=(
            TaxEntry("VAT", Decimal("20"), Decimal("0.05"), Decimal("0.01"), None, None, 1, "e", "t", FieldStatus.EXTRACTED),  # noqa: E501
        ),
    )
    rep_ok = validate_invoice_record(rec_ok, reference_today=date(2026, 3, 1))
    assert rep_ok.final_status is ValidationOverallStatus.PASS
    assert rep_ok.review_recommendation is ReviewRecommendation.NO_REVIEW_REQUIRED

    # 2. Minor rounding variance inside tolerance -> PASS_WITH_WARNINGS (not CRITICAL).
    rec_rnd = _make_record(subtotal=Decimal("100.00"), tax=Decimal("20.00"), total=Decimal("120.01"))  # noqa: E501
    rep_rnd = validate_invoice_record(
        rec_rnd,
        config=Dex6Config(rounding_policy=RoundingPolicy(invoice_tolerance=Decimal("0.02"))),
        reference_today=date(2026, 3, 1),
    )
    gt_chk = next(c for c in rep_rnd.financial_checks if c.rule_id == "grand_total_formula")
    assert gt_chk.status is ValidationFieldStatus.VALID_WITH_WARNING
    assert gt_chk.difference == Decimal("0.01")

    # 3. Large unexplained mismatch -> CRITICAL / FAILED.
    rec_bad = _make_record(subtotal=Decimal("100.00"), tax=Decimal("20.00"), total=Decimal("199.00"))  # noqa: E501
    rep_bad = validate_invoice_record(rec_bad, reference_today=date(2026, 3, 1))
    assert rep_bad.final_status is ValidationOverallStatus.FAILED
    assert rep_bad.quality_assessment.critical_exception_count >= 1

    # 4. Tax-inclusive invoice with taxable_amount + tax_amount == total_amount.
    rec_incl = _make_record(
        subtotal=Decimal("120.00"),
        taxable=Decimal("100.00"),
        tax=Decimal("20.00"),
        total=Decimal("120.00"),
        tax_inclusive="TAX_INCLUSIVE",
    )
    rep_incl = validate_invoice_record(rec_incl, reference_today=date(2026, 3, 1))
    assert rep_incl.final_status is ValidationOverallStatus.PASS

    # 5. Discount BEFORE_TAX vs AFTER_TAX & withholding tax deduction.
    rec_disc = _make_record(
        subtotal=Decimal("100.00"),
        discount=Decimal("10.00"),
        tax=Decimal("20.00"),
        withholding=Decimal("5.00"),
        total=Decimal("105.00"),
    )
    cfg_after = Dex6Config(
        calculation_profile=FinancialCalculationProfile(
            profile_id="after_tax_wh",
            discount_mode=DiscountMode.AFTER_TAX,
            withholding_deducts_from_total=True,
        )
    )
    rep_disc = validate_invoice_record(rec_disc, config=cfg_after, reference_today=date(2026, 3, 1))  # noqa: E501
    assert rep_disc.final_status is ValidationOverallStatus.PASS

    # 6. Multi-rate tax mismatch vs header tax_amount.
    rec_tax_bad = _make_record(
        tax=Decimal("30.00"),
        subtotal=Decimal("100.00"),
        total=Decimal("130.00"),
        tax_entries=(
            TaxEntry("VAT", Decimal("20"), Decimal("50"), Decimal("10.00"), None, None, 1, "e1", "t", FieldStatus.EXTRACTED),  # noqa: E501
            TaxEntry("VAT", Decimal("5"), Decimal("100"), Decimal("5.00"), None, None, 1, "e2", "t", FieldStatus.EXTRACTED),  # noqa: E501
        ),
    )
    rep_tax_bad = validate_invoice_record(rec_tax_bad, reference_today=date(2026, 3, 1))
    assert any(c.rule_id == "tax_breakdown_reconciles_header" and c.status is ValidationFieldStatus.INVALID for c in rep_tax_bad.tax_checks)  # noqa: E501

    # 7. Payment balance mismatch.
    rec_bal_bad = _make_record(paid=Decimal("20.00"), balance=Decimal("50.00"))
    rep_bal_bad = validate_invoice_record(rec_bal_bad, reference_today=date(2026, 3, 1))
    assert any(c.rule_id == "payment_balance_formula" and c.status is ValidationFieldStatus.INVALID for c in rep_bal_bad.financial_checks)  # noqa: E501


def test_line_items_currency_dates_and_credit_note_signs() -> None:
    # Flat-fee service line allowed, duplicate row flagged (never deleted), bad calc caught.
    rec_li = _make_record(
        subtotal=Decimal("160.00"),
        tax=Decimal("32.00"),
        total=Decimal("192.00"),
        line_items=(
            _li(1, "Consulting Retainer", qty=None, price=None, tot=Decimal("50.00")),
            _li(2, "Consulting Retainer", qty=None, price=None, tot=Decimal("50.00")),  # dup!
            _li(3, "Widget", qty=Decimal("2"), price=Decimal("30.00"), tot=Decimal("99.00")),
            _li(4, "Bad Tax Rate", qty=Decimal("1"), price=Decimal("10.00"), tot=Decimal("10.00"), tax_rate=Decimal("150")),  # noqa: E501
        ),
    )
    rep_li = validate_invoice_record(rec_li, reference_today=date(2026, 3, 1))
    assert rep_li.line_item_results[0].status is ValidationFieldStatus.VALID
    assert any(c.rule_id == "line_duplicate_row" for c in rep_li.line_item_results[1].checks)
    assert rep_li.line_item_results[2].status is ValidationFieldStatus.INVALID
    assert rep_li.line_item_results[3].status is ValidationFieldStatus.INVALID

    # Mixed currency -> CRITICAL, no FX conversion!
    rec_fx = _make_record(line_items=(_li(1, "Cross Cur", cur="EUR"),))
    rep_fx = validate_invoice_record(rec_fx, reference_today=date(2026, 3, 1))
    assert rep_fx.final_status is ValidationOverallStatus.FAILED
    assert any(c.rule_id == "currency_consistency" and c.status is ValidationFieldStatus.INVALID for c in rep_fx.currency_sign_checks)  # noqa: E501

    # Unsupported currency & ambiguous currency symbol.
    rec_unsup = _make_record(currency="ZZZ")
    rep_unsup = validate_invoice_record(rec_unsup, reference_today=date(2026, 3, 1))
    assert any(c.rule_id == "currency_supported" and c.status is ValidationFieldStatus.INVALID for c in rep_unsup.currency_sign_checks)  # noqa: E501

    # Credit note negative allowed vs positive_by_type warning without rewriting value!
    rec_cn_neg = _make_record(
        doc_type=DocumentCategory.CREDIT_NOTE,
        subtotal=Decimal("-100.00"),
        tax=Decimal("-20.00"),
        total=Decimal("-120.00"),
    )
    rep_cn_ok = validate_invoice_record(rec_cn_neg, reference_today=date(2026, 3, 1))
    assert any(c.rule_id == "sign_convention" and c.status is ValidationFieldStatus.VALID for c in rep_cn_ok.currency_sign_checks)  # noqa: E501
    rep_cn_pos_cfg = validate_invoice_record(
        rec_cn_neg,
        config=Dex6Config(
            calculation_profile=FinancialCalculationProfile(
                credit_sign_convention=CreditSignConvention.POSITIVE_BY_TYPE
            )
        ),
        reference_today=date(2026, 3, 1),
    )
    assert any(c.rule_id == "sign_convention" and c.status is ValidationFieldStatus.REVIEW_REQUIRED for c in rep_cn_pos_cfg.currency_sign_checks)  # noqa: E501
    assert rec_cn_neg.financials.total_amount.value == Decimal("-120.00")  # Never mutated!

    # Date sequence: due before invoice -> REVIEW_REQUIRED by default, warning if allowed.
    rec_dt = _make_record(
        inv_date=date(2026, 3, 10), due_date=date(2026, 3, 1), deliv_date=date(2026, 3, 15)
    )
    rep_dt = validate_invoice_record(rec_dt, reference_today=date(2026, 3, 20))
    assert any(
        c.check_id == "date_due_before_inv" and c.status is ValidationFieldStatus.REVIEW_REQUIRED
        for c in rep_dt.date_reference_checks
    )
    assert any(c.check_id == "date_deliv_after_inv" for c in rep_dt.date_reference_checks)
    rep_dt_allow = validate_invoice_record(
        rec_dt,
        config=Dex6Config(allow_due_before_invoice_date=True),
        reference_today=date(2026, 3, 20),
    )
    assert any(
        c.check_id == "date_due_before_inv"
        and c.status is ValidationFieldStatus.VALID_WITH_WARNING
        for c in rep_dt_allow.date_reference_checks
    )

    # Ambiguous date + ref mismatch.
    rec_ambig_dt = _make_record(
        inv_date=None,
        inv_date_extra={"status": FieldStatus.AMBIGUOUS, "raw": "03/04/2026"},
        doc_ref="OTHER-REF",
    )
    rep_ambig_dt = validate_invoice_record(rec_ambig_dt, reference_today=date(2026, 3, 20))
    assert any(c.check_id == "date_inv_invalid_or_ambig" for c in rep_ambig_dt.date_reference_checks)  # noqa: E501
    assert any(c.check_id == "ref_doc_mismatch" for c in rep_ambig_dt.date_reference_checks)
