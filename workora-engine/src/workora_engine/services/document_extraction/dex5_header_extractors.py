"""Modular deterministic header, party, date, reference, amount, tax, and payment extractors.

All monetary values use exact Python `Decimal`. Alternative candidates are retained
when ambiguity or multiple matches occur. Never guesses largest/last amount as total.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Final

from workora_engine.services.document_extraction.dex4_models import (
    DerivedDocument,
    DocumentCategory,
    LayoutElement,
    LayoutRegion,
    RegionType,
)
from workora_engine.services.document_extraction.dex5_models import (
    BuyerInfoSection,
    Dex5Config,
    ExtractedField,
    FieldCandidate,
    FieldStatus,
    FinancialAmountsSection,
    InvoiceDatesSection,
    InvoiceReferencesSection,
    PaymentInfoSection,
    TaxEntry,
    VendorInfoSection,
    VendorTemplate,
    missing_field,
)
from workora_engine.services.document_extraction.dex5_parsing import (
    detect_currency_in_text,
    parse_safe_date,
    parse_safe_decimal,
    parse_safe_percentage,
)

_REF_REJECT_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "DATE", "DUE", "TOTAL", "PAGE", "NUMBER", "NO", "REF", "AMOUNT", "TAX",
        "VAT", "GST", "USD", "EUR", "GBP", "INR", "NET", "PAYMENT", "ORDER", "NOTE",
    }
)
_EMAIL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"
)
_PHONE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:tel|phone|ph|mob(?:ile)?)\s*[:.#]?\s*(\+?[0-9][0-9\-\s()]{6,20})",
    re.IGNORECASE,
)
_TAX_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:gstin|vat\s*(?:id|no|reg|number)|tax\s*(?:id|no|number)|ein|tin|abn)\s*[:.#]?\s*"
    r"([A-Z0-9][A-Z0-9\-]{4,24})\b",
    re.IGNORECASE,
)
_REG_NO_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:reg(?:istration)?\s*(?:no|number)|company\s*(?:no|number)|cin)\s*[:.#]?\s*"
    r"([A-Z0-9][A-Z0-9\-]{4,24})\b",
    re.IGNORECASE,
)
_BANK_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:bank|credit\s+union|remit\s+to|tax\s+authority|internal\s+revenue|hmrc)\b",
    re.IGNORECASE,
)
_IBAN_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:iban|swift|bic|ifsc|routing\s*(?:no|number)?|sort\s+code)\s*[:.#]?\s*"
    r"([A-Z0-9][A-Z0-9\s\-]{5,34})\b",
    re.IGNORECASE,
)
_ACCT_NO_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:account|acct|a/c)\s*(?:no|number|#)?\s*[:.#]?\s*([0-9][0-9\s\-]{4,24})\b",
    re.IGNORECASE,
)
_TAX_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(VAT|GST|CGST|SGST|IGST|SALES\s+TAX|TAX)\b"
    r"(?:\s*(?:@|at)?\s*(\d+(?:[.,]\d+)?)\s*%)?"
    r"[^\n]{0,80}?([$€£₹¥]|[A-Z]{3})?\s*"
    r"(\(?\s*[-+]?\d{1,3}(?:[.,]\d{3})*(?:[.,]\d+)?|\d+(?:[.,]\d+)?\s*-?\s*\)?)",
    re.IGNORECASE,
)

_REF_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "invoice_number",
        re.compile(
            r"\b(?:invoice|inv|credit\s+note|debit\s+note)\s*(?:no|number|#|ref|id)"
            r"\s*[:.#\-]?\s*([A-Z0-9][A-Z0-9\-/]{1,30})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "purchase_order_number",
        re.compile(
            r"\b(?:purchase\s+order|p\.?o\.?)\s*(?:no|number|#|ref)"
            r"\s*[:.#\-]?\s*([A-Z0-9][A-Z0-9\-/]{1,30})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "delivery_note_reference",
        re.compile(
            r"\b(?:delivery\s+note|packing\s+slip|dn)\s*(?:no|number|#|ref)"
            r"\s*[:.#\-]?\s*([A-Z0-9][A-Z0-9\-/]{1,30})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "vendor_reference",
        re.compile(
            r"\b(?:vendor|supplier)\s+ref(?:erence)?\s*(?:no|#|number)?"
            r"\s*[:.#\-]?\s*([A-Z0-9][A-Z0-9\-/]{1,30})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "customer_reference",
        re.compile(
            r"\b(?:customer|client|buyer)\s+ref(?:erence)?\s*(?:no|#|number)?"
            r"\s*[:.#\-]?\s*([A-Z0-9][A-Z0-9\-/]{1,30})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "contract_reference",
        re.compile(
            r"\bcontract\s*(?:no|number|#|ref(?:erence)?)"
            r"\s*[:.#\-]?\s*([A-Z0-9][A-Z0-9\-/]{1,30})\b",
            re.IGNORECASE,
        ),
    ),
)

_DATE_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "invoice_date",
        re.compile(r"\b(?:invoice|issue|bill|credit\s+note|debit\s+note)\s+date\s*[:#]?\s*(.+)", re.I),  # noqa: E501
    ),
    ("due_date", re.compile(r"\b(?:due|payment\s+due)\s+date\s*[:#]?\s*(.+)", re.I)),
    ("service_date", re.compile(r"\bservice\s+date\s*[:#]?\s*(.+)", re.I)),
    ("delivery_date", re.compile(r"\bdelivery\s+date\s*[:#]?\s*(.+)", re.I)),
    ("order_date", re.compile(r"\border\s+date\s*[:#]?\s*(.+)", re.I)),
    ("tax_point_date", re.compile(r"\btax\s+point\s+date\s*[:#]?\s*(.+)", re.I)),
)

_AMOUNT_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("subtotal", re.compile(r"\b(?:sub[\s\-]?total|net\s+total)\s*[:#]?\s*(.+)", re.I)),
    (
        "discount_amount",
        re.compile(r"\b(?:total\s+)?discount(?:\s+amount)?\s*[:#]?\s*(.+)", re.I),
    ),
    ("taxable_amount", re.compile(r"\btaxable\s+(?:amount|base|value)\s*[:#]?\s*(.+)", re.I)),
    (
        "tax_amount",
        re.compile(
            r"\b(?:total\s+)?(?:tax|vat|gst)(?:\s+amount)?"
            r"(?:\s*@\s*\d+(?:\.\d+)?%)?\s*[:#]?\s*(.+)",
            re.I,
        ),
    ),
    (
        "shipping_amount",
        re.compile(r"\b(?:shipping|freight|delivery\s+charge(?:s)?)\s*[:#]?\s*(.+)", re.I),
    ),
    (
        "other_charges",
        re.compile(r"\b(?:other\s+charges?|surcharge|handling)\s*[:#]?\s*(.+)", re.I),
    ),
    (
        "withholding_amount",
        re.compile(r"\b(?:withholding|tds|wht)\s*(?:tax)?\s*[:#]?\s*(.+)", re.I),
    ),
    ("rounding_amount", re.compile(r"\brounding(?:\s+adjustment)?\s*[:#]?\s*(.+)", re.I)),
    (
        "total_amount",
        re.compile(
            r"\b(?:grand\s+total|invoice\s+total|total\s+amount|total)\s*[:#]?\s*(.+)",
            re.I,
        ),
    ),
    ("amount_paid", re.compile(r"\b(?:amount\s+paid|paid\s+amount)\s*[:#]?\s*(.+)", re.I)),
    (
        "balance_due",
        re.compile(r"\b(?:balance\s+due|amount\s+due|total\s+due)\s*[:#]?\s*(.+)", re.I),
    ),
)


def _element_region_map(regions: Sequence[LayoutRegion]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for reg in regions:
        for eid in reg.element_ids:
            mapping.setdefault(eid, reg.region_type.value)
    return mapping


def _extract_method(template: VendorTemplate | None, default: str = "RULE_PATTERN") -> str:
    return "VENDOR_TEMPLATE" if template is not None else default


def _build_field_from_candidates(
    field_name: str,
    candidates: list[tuple[FieldCandidate, Any, FieldStatus, str | None]],
    *,
    rule_version: str,
    method: str,
    sensitive: bool = False,
) -> ExtractedField[Any]:
    if not candidates:
        return missing_field(field_name, rule_version=rule_version)

    # Deduplicate identical normalised values so repeated headers don't cause false conflicts.
    unique_norms: dict[str, tuple[FieldCandidate, Any, FieldStatus, str | None]] = {}
    for cand, val, st, reason in candidates:
        key = str(val) if val is not None else f"RAW:{cand.raw_value.casefold()}"
        if key not in unique_norms:
            unique_norms[key] = (cand, val, st, reason)

    ordered = list(unique_norms.values())
    if len(ordered) == 1:
        cand, val, st, reason = ordered[0]
        return ExtractedField(
            field_name=field_name,
            raw_value=cand.raw_value,
            value=val,
            source_text=cand.source_text,
            source_page=cand.page_number,
            source_bbox=cand.bbox,
            source_region=cand.region_type,
            source_element_id=cand.source_element_id,
            extraction_method=method,
            rule_version=rule_version,
            confidence=None,
            status=st,
            review_required=st in {
                FieldStatus.AMBIGUOUS,
                FieldStatus.INVALID,
                FieldStatus.REVIEW_REQUIRED,
            },
            uncertainty_reason=reason,
            is_sensitive=sensitive,
        )

    # Multiple distinct candidate values -> AMBIGUOUS, retain ALL alternatives!
    alts = tuple(item[0] for item in ordered)
    first_cand = ordered[0][0]
    return ExtractedField(
        field_name=field_name,
        raw_value=first_cand.raw_value,
        value=None,
        source_text=first_cand.source_text,
        source_page=first_cand.page_number,
        source_bbox=first_cand.bbox,
        source_region=first_cand.region_type,
        source_element_id=first_cand.source_element_id,
        extraction_method=method,
        rule_version=rule_version,
        confidence=None,
        status=FieldStatus.AMBIGUOUS,
        review_required=True,
        uncertainty_reason=(
            f"Multiple distinct candidate values ({len(ordered)}) detected for '{field_name}'; "
            "refusing arbitrary selection."
        ),
        alternative_candidates=alts,
        is_sensitive=sensitive,
    )


def extract_references(
    elements: Sequence[LayoutElement],
    region_map: dict[str, str],
    cfg: Dex5Config,
    template: VendorTemplate | None,
) -> InvoiceReferencesSection:
    found: dict[str, list[tuple[FieldCandidate, Any, FieldStatus, str | None]]] = {
        name: [] for name, _ in _REF_PATTERNS
    }
    others: list[ExtractedField[str]] = []
    method = _extract_method(template)

    for el in elements:
        for fname, pat in _REF_PATTERNS:
            m = pat.search(el.text)
            if not m:
                continue
            token = m.group(1).strip().rstrip(".,;:")
            if token.upper() in _REF_REJECT_TOKENS or len(token) < 2:
                continue
            # Require at least one digit or separator to avoid treating ordinary words as refs.
            if not re.search(r"[\d\-/]", token):
                continue
            cand = FieldCandidate(
                raw_value=token,
                normalised_value=token.upper(),
                source_text=el.text,
                page_number=el.page_number,
                bbox=el.bbox,
                region_type=region_map.get(el.element_id),
                source_element_id=el.element_id,
                rule_id=f"ref_{fname}",
            )
            found[fname].append((cand, token, FieldStatus.EXTRACTED, None))

    # Extract explicit "Reference:" / "Ref:" tokens not already assigned above.
    other_re = re.compile(r"\bref(?:erence)?\s*[:#]\s*([A-Z0-9][A-Z0-9\-/]{2,28})\b", re.I)
    assigned_vals = {
        str(c[1]).upper() for lst in found.values() for c in lst if c[1] is not None
    }
    for el in elements:
        if any(k in el.text.lower() for k in ("vendor ref", "customer ref", "client ref", "po ")):
            continue
        m = other_re.search(el.text)
        if m:
            tok = m.group(1).strip()
            if tok.upper() not in assigned_vals and re.search(r"\d", tok):
                others.append(
                    ExtractedField(
                        field_name="other_document_reference",
                        raw_value=tok,
                        value=tok,
                        source_text=el.text,
                        source_page=el.page_number,
                        source_bbox=el.bbox,
                        source_region=region_map.get(el.element_id),
                        source_element_id=el.element_id,
                        extraction_method=method,
                        rule_version=cfg.rules_version,
                        status=FieldStatus.EXTRACTED,
                    )
                )

    def _f(name: str) -> ExtractedField[str]:
        return _build_field_from_candidates(
            name, found[name], rule_version=cfg.rules_version, method=method
        )

    return InvoiceReferencesSection(
        invoice_number=_f("invoice_number"),
        purchase_order_number=_f("purchase_order_number"),
        delivery_note_reference=_f("delivery_note_reference"),
        vendor_reference=_f("vendor_reference"),
        customer_reference=_f("customer_reference"),
        contract_reference=_f("contract_reference"),
        other_document_references=tuple(others),
    )


def extract_dates(
    elements: Sequence[LayoutElement],
    region_map: dict[str, str],
    cfg: Dex5Config,
    template: VendorTemplate | None,
) -> InvoiceDatesSection:
    date_order = (
        template.date_order if (template is not None and template.date_order) else cfg.date_order
    )
    method = _extract_method(template)
    found: dict[str, list[tuple[FieldCandidate, date | None, FieldStatus, str | None]]] = {
        name: [] for name, _ in _DATE_PATTERNS
    }
    for el in elements:
        for fname, pat in _DATE_PATTERNS:
            m = pat.search(el.text)
            if not m:
                continue
            raw_tail = m.group(1).strip().split("  ")[0][:40]
            # Stop at trailing unrelated label (e.g., "Invoice Date: 2026-01-01 Due Date: ...").
            raw_tail = re.split(
                r"\b(?:due|invoice|po|order|total|currency)\b",
                raw_tail,
                maxsplit=1,
                flags=re.I,
            )[0]
            raw_tail = raw_tail.strip(" ,;:")
            parsed, status, reason = parse_safe_date(raw_tail, date_order=date_order)
            cand = FieldCandidate(
                raw_value=raw_tail,
                normalised_value=parsed.isoformat() if parsed is not None else None,
                source_text=el.text,
                page_number=el.page_number,
                bbox=el.bbox,
                region_type=region_map.get(el.element_id),
                source_element_id=el.element_id,
                rule_id=f"date_{fname}",
            )
            found[fname].append((cand, parsed, status, reason))

    def _d(name: str) -> ExtractedField[date]:
        return _build_field_from_candidates(
            name, found[name], rule_version=cfg.rules_version, method=method
        )

    return InvoiceDatesSection(
        invoice_date=_d("invoice_date"),
        due_date=_d("due_date"),
        service_date=_d("service_date"),
        delivery_date=_d("delivery_date"),
        order_date=_d("order_date"),
        tax_point_date=_d("tax_point_date"),
    )


def _strip_label_prefix(text: str, label_re: str) -> str:
    return re.sub(label_re, "", text, count=1, flags=re.IGNORECASE).strip(" :#-")


def extract_vendor_and_buyer(
    derived: DerivedDocument,
    elements: Sequence[LayoutElement],
    region_map: dict[str, str],
    cfg: Dex5Config,
    template: VendorTemplate | None,
) -> tuple[VendorInfoSection, BuyerInfoSection, tuple[str, ...]]:
    del derived
    warnings: list[str] = []
    method = _extract_method(template, default="REGION_HEURISTIC")
    v_name_cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    b_name_cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    bill_addr_cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    ship_addr_cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    v_tax_cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    v_reg_cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    v_email_cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    v_phone_cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    bank_summary_cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []

    vendor_label_re = re.compile(r"^(?:vendor|supplier|seller|from|sold\s+by)\s*[:\-]\s*(.+)", re.I)
    buyer_label_re = re.compile(r"^(?:bill\s+to|buyer|customer|client|invoice\s+to)\s*[:\-]?\s*(.+)", re.I)  # noqa: E501
    ship_label_re = re.compile(r"^(?:ship\s+to|shipping\s+address|deliver\s+to)\s*[:\-]?\s*(.+)", re.I)  # noqa: E501
    title_skip_re = re.compile(
        r"^(?:tax\s+invoice|invoice|credit\s+note|debit\s+note|page\s+\d+)$", re.I
    )

    for el in elements:
        reg = region_map.get(el.element_id, "")
        txt = el.text.strip()
        if not txt:
            continue

        # Explicit vendor label (avoid confusing bank / tax authority / remit-to as vendor!).
        mv = vendor_label_re.match(txt)
        if mv and not _BANK_NAME_RE.search(mv.group(1)):
            val = mv.group(1).strip()
            v_name_cands.append((
                FieldCandidate(val, val, txt, el.page_number, el.bbox, reg, el.element_id, "v_lbl"),
                val, FieldStatus.EXTRACTED, None,
            ))
            continue

        # Explicit buyer / bill-to label.
        mb = buyer_label_re.match(txt)
        if mb:
            val = mb.group(1).strip()
            b_name_cands.append((
                FieldCandidate(val, val, txt, el.page_number, el.bbox, reg, el.element_id, "b_lbl"),
                val, FieldStatus.EXTRACTED, None,
            ))
            bill_addr_cands.append((
                FieldCandidate(val, val, txt, el.page_number, el.bbox, reg, el.element_id, "bill"),
                val, FieldStatus.EXTRACTED, None,
            ))
            continue

        # Explicit ship-to label (kept distinct from bill-to!).
        ms = ship_label_re.match(txt)
        if ms:
            val = ms.group(1).strip()
            ship_addr_cands.append((
                FieldCandidate(val, val, txt, el.page_number, el.bbox, reg, el.element_id, "ship"),
                val, FieldStatus.EXTRACTED, None,
            ))
            continue

        # Bank details region kept strictly separate from vendor name.
        if reg == RegionType.BANK_DETAILS.value:
            bank_summary_cands.append((
                FieldCandidate(
                    txt, txt, txt, el.page_number, el.bbox, reg, el.element_id, "bank_reg"
                ),
                txt, FieldStatus.EXTRACTED, None,
            ))
            continue

        mtax = _TAX_ID_RE.search(txt)
        if mtax:
            val = mtax.group(1).strip()
            v_tax_cands.append((
                FieldCandidate(
                    val, val, txt, el.page_number, el.bbox, reg, el.element_id, "tax_id"
                ),
                val, FieldStatus.EXTRACTED, None,
            ))
        mreg = _REG_NO_RE.search(txt)
        if mreg:
            val = mreg.group(1).strip()
            v_reg_cands.append((
                FieldCandidate(
                    val, val, txt, el.page_number, el.bbox, reg, el.element_id, "reg_no"
                ),
                val, FieldStatus.EXTRACTED, None,
            ))
        mem = _EMAIL_RE.search(txt)
        if mem:
            val = mem.group(0)
            v_email_cands.append((
                FieldCandidate(
                    val, val, txt, el.page_number, el.bbox, reg, el.element_id, "email"
                ),
                val, FieldStatus.EXTRACTED, None,
            ))
        mph = _PHONE_RE.search(txt)
        if mph:
            val = mph.group(1).strip()
            v_phone_cands.append((
                FieldCandidate(
                    val, val, txt, el.page_number, el.bbox, reg, el.element_id, "phone"
                ),
                val, FieldStatus.EXTRACTED, None,
            ))

    # Conservative fallback: only use HEADER-region text if NOT a bank/tax authority/title/buyer!
    if not v_name_cands:
        header_org = [
            el for el in elements
            if region_map.get(el.element_id) in {RegionType.HEADER.value, RegionType.PAGE_HEADER.value}  # noqa: E501
            and not title_skip_re.match(el.text.strip())
            and not _BANK_NAME_RE.search(el.text)
            and not buyer_label_re.match(el.text)
            and not ship_label_re.match(el.text)
            and len(el.text.strip()) >= 3
        ]
        if header_org:
            el = header_org[0]
            warnings.append(
                "Vendor name inferred heuristically from HEADER region; verify vendor vs buyer role."  # noqa: E501
            )
            v_name_cands.append((
                FieldCandidate(
                    el.text.strip(),
                    el.text.strip(),
                    el.text,
                    el.page_number,
                    el.bbox,
                    region_map.get(el.element_id),
                    el.element_id,
                    "header_fallback",
                ),
                el.text.strip(),
                FieldStatus.REVIEW_REQUIRED,
                "Inferred from top header position without explicit Vendor/Supplier label.",
            ))

    def _sf(name: str, cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]], *, sens: bool = False) -> ExtractedField[str]:  # noqa: E501
        return _build_field_from_candidates(
            name, cands, rule_version=cfg.rules_version, method=method, sensitive=sens
        )

    vendor = VendorInfoSection(
        vendor_name=_sf("vendor_name", v_name_cands),
        vendor_legal_name=missing_field("vendor_legal_name", rule_version=cfg.rules_version),
        vendor_tax_id=_sf("vendor_tax_id", v_tax_cands),
        vendor_registration_number=_sf("vendor_registration_number", v_reg_cands),
        vendor_address=missing_field("vendor_address", rule_version=cfg.rules_version),
        vendor_email=_sf("vendor_email", v_email_cands),
        vendor_phone=_sf("vendor_phone", v_phone_cands),
        vendor_country=missing_field("vendor_country", rule_version=cfg.rules_version),
        vendor_bank_details=_sf("vendor_bank_details", bank_summary_cands, sens=True),
    )
    buyer = BuyerInfoSection(
        buyer_name=_sf("buyer_name", b_name_cands),
        buyer_legal_name=missing_field("buyer_legal_name", rule_version=cfg.rules_version),
        buyer_tax_id=missing_field("buyer_tax_id", rule_version=cfg.rules_version),
        buyer_address=missing_field("buyer_address", rule_version=cfg.rules_version),
        billing_address=_sf("billing_address", bill_addr_cands),
        shipping_address=_sf("shipping_address", ship_addr_cands),
    )
    return vendor, buyer, tuple(warnings)


def extract_financial_amounts(
    elements: Sequence[LayoutElement],
    region_map: dict[str, str],
    doc_type: DocumentCategory,
    cfg: Dex5Config,
    template: VendorTemplate | None,
) -> tuple[FinancialAmountsSection, tuple[TaxEntry, ...], tuple[str, ...]]:
    locale = (
        template.number_locale
        if (template is not None and template.number_locale)
        else cfg.number_locale
    )
    default_cur = (
        template.default_currency
        if (template is not None and template.default_currency)
        else cfg.configured_currency
    )
    method = _extract_method(template)
    warnings: list[str] = []

    found: dict[str, list[tuple[FieldCandidate, Decimal | None, FieldStatus, str | None]]] = {
        name: [] for name, _ in _AMOUNT_PATTERNS
    }
    currency_cands: list[tuple[FieldCandidate, str | None, FieldStatus, str | None]] = []
    tax_entries: list[TaxEntry] = []
    tax_inclusive: str | None = None

    for el in elements:
        txt = el.text.strip()
        low = txt.lower()
        if "tax inclusive" in low or "incl. tax" in low or "inclusive of tax" in low:
            tax_inclusive = "TAX_INCLUSIVE"
        elif "tax exclusive" in low or "excl. tax" in low or "plus tax" in low:
            tax_inclusive = "TAX_EXCLUSIVE"

        cur_found, cur_ambig, cur_note = detect_currency_in_text(txt)
        if cur_found is not None or cur_ambig:
            st = (
                FieldStatus.AMBIGUOUS
                if cur_found is None
                else (FieldStatus.EXTRACTED_WITH_WARNING if cur_ambig else FieldStatus.EXTRACTED)
            )
            currency_cands.append((
                FieldCandidate(
                    cur_found or txt[:12],
                    cur_found,
                    txt,
                    el.page_number,
                    el.bbox,
                    region_map.get(el.element_id),
                    el.element_id,
                    "currency_detect",
                ),
                cur_found,
                st,
                cur_note,
            ))

        # Match amount labels most-specific first (avoid subtotal matching total!).
        if re.match(
            r"^(?:tax\s+invoice|vat\s+(?:no|id|reg|number)"
            r"|tax\s+(?:id|no|reg|number|point\s+date))\b",
            txt,
            re.I,
        ):
            continue
        for fname, pat in _AMOUNT_PATTERNS:
            if fname == "total_amount" and re.search(
                r"\b(?:sub[\s\-]?total|line\s+total|total\s+(?:tax|vat|gst|discount|pages|items|qty|quantity|hours|units))\b",  # noqa: E501
                txt,
                re.I,
            ):
                continue
            m = pat.search(txt)
            if not m:
                continue
            tail = m.group(1).strip()
            # Ignore label-like prose without ":"/"#" or any digit (e.g., "Tax jurisdiction").
            prefix_seg = txt[m.start():m.start(1)]
            if ":" not in prefix_seg and "#" not in prefix_seg and not re.search(r"\d", tail):
                continue
            val, amt_cur, st, reason = parse_safe_decimal(tail, number_locale=locale)
            if amt_cur is not None and not currency_cands:
                currency_cands.append((
                    FieldCandidate(
                        amt_cur, amt_cur, txt, el.page_number, el.bbox,
                        region_map.get(el.element_id), el.element_id, "amount_currency",
                    ),
                    amt_cur,
                    FieldStatus.EXTRACTED,
                    None,
                ))
            cand = FieldCandidate(
                tail[:40],
                str(val) if val is not None else None,
                txt,
                el.page_number,
                el.bbox,
                region_map.get(el.element_id),
                el.element_id,
                f"amt_{fname}",
            )
            found[fname].append((cand, val, st, reason))
            # Prevent a single line (e.g., "Subtotal: 100") matching broader patterns too.
            break

        # Multi-rate tax entries (no tax calculation performed!).
        if not re.match(r"^(?:vendor|supplier|vat\s+(?:no|id|reg)|gstin)\b", txt, re.I):
            mt = _TAX_LINE_RE.search(txt)
            if mt and ("%" in txt or re.search(r"\b(?:vat|gst|cgst|sgst|igst|sales\s+tax)\b", txt, re.I)):  # noqa: E501
                t_rate = parse_safe_percentage(mt.group(2), number_locale=locale) if mt.group(2) else None  # noqa: E501
                t_amt, _tcur, t_st, _tr = parse_safe_decimal(mt.group(4), number_locale=locale)
                if t_amt is not None or t_rate is not None:
                    tax_entries.append(
                        TaxEntry(
                            tax_type=mt.group(1).upper().replace("  ", " "),
                            tax_rate=t_rate,
                            taxable_base=None,
                            tax_amount=t_amt,
                            tax_jurisdiction=None,
                            tax_registration_reference=None,
                            source_page=el.page_number,
                            source_element_id=el.element_id,
                            raw_text=txt,
                            status=t_st,
                        )
                    )

    if currency_cands:
        cur_field: ExtractedField[str] = _build_field_from_candidates(
            "currency", currency_cands, rule_version=cfg.rules_version, method=method
        )
    elif default_cur is not None:
        cur_field = ExtractedField(
            field_name="currency",
            raw_value=None,
            value=default_cur,
            extraction_method="CONFIG_DEFAULT",
            rule_version=cfg.rules_version,
            status=FieldStatus.EXTRACTED_WITH_WARNING,
            review_required=False,
            uncertainty_reason="No explicit currency in document; used configured default.",
        )
    else:
        cur_field = missing_field("currency", rule_version=cfg.rules_version)
        warnings.append("No explicit currency found; refusing silent currency assumption.")

    def _af(name: str) -> ExtractedField[Decimal]:
        return _build_field_from_candidates(
            name, found[name], rule_version=cfg.rules_version, method=method
        )

    sign_ctx = (
        "CREDIT"
        if doc_type is DocumentCategory.CREDIT_NOTE
        else ("DEBIT" if doc_type is DocumentCategory.DEBIT_NOTE else "STANDARD")
    )
    amounts = FinancialAmountsSection(
        currency=cur_field,
        subtotal=_af("subtotal"),
        discount_amount=_af("discount_amount"),
        taxable_amount=_af("taxable_amount"),
        tax_amount=_af("tax_amount"),
        shipping_amount=_af("shipping_amount"),
        other_charges=_af("other_charges"),
        withholding_amount=_af("withholding_amount"),
        rounding_amount=_af("rounding_amount"),
        total_amount=_af("total_amount"),
        amount_paid=_af("amount_paid"),
        balance_due=_af("balance_due"),
        tax_inclusive_indicator=tax_inclusive,
        sign_context=sign_ctx,
    )
    return amounts, tuple(tax_entries), tuple(warnings)


def extract_payment_info(
    elements: Sequence[LayoutElement],
    region_map: dict[str, str],
    cfg: Dex5Config,
    template: VendorTemplate | None,
) -> PaymentInfoSection:
    method = _extract_method(template)
    terms_re = re.compile(r"\b(?:payment\s+terms|terms)\s*[:#]?\s*(.+)", re.I)
    method_re = re.compile(r"\bpayment\s+method\s*[:#]?\s*(.+)", re.I)
    pay_ref_re = re.compile(r"\bpayment\s+ref(?:erence)?\s*[:#]?\s*([A-Z0-9\-/]{3,32})", re.I)
    remit_re = re.compile(r"\bremit(?:tance)?\s+(?:to|info(?:rmation)?)\s*[:#]?\s*(.+)", re.I)

    terms_c: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    pmeth_c: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    pref_c: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    iban_c: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    acct_c: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []
    remit_c: list[tuple[FieldCandidate, Any, FieldStatus, str | None]] = []

    for el in elements:
        txt = el.text.strip()
        reg = region_map.get(el.element_id, "")
        for pat, target, rid in (
            (terms_re, terms_c, "pay_terms"),
            (method_re, pmeth_c, "pay_method"),
            (pay_ref_re, pref_c, "pay_ref"),
            (remit_re, remit_c, "remit"),
        ):
            m = pat.search(txt)
            if m:
                val = m.group(1).strip()
                if rid == "pay_terms" and "conditions" in val.lower():
                    continue
                target.append((
                    FieldCandidate(val, val, txt, el.page_number, el.bbox, reg, el.element_id, rid),
                    val, FieldStatus.EXTRACTED, None,
                ))
        mi = _IBAN_RE.search(txt)
        if mi:
            val = mi.group(1).strip()
            iban_c.append((
                FieldCandidate(val, val, txt, el.page_number, el.bbox, reg, el.element_id, "iban"),
                val, FieldStatus.EXTRACTED, None,
            ))
        ma = _ACCT_NO_RE.search(txt)
        if ma:
            val = ma.group(1).strip()
            acct_c.append((
                FieldCandidate(val, val, txt, el.page_number, el.bbox, reg, el.element_id, "acct"),
                val, FieldStatus.EXTRACTED, None,
            ))

    def _pf(
        name: str,
        cands: list[tuple[FieldCandidate, Any, FieldStatus, str | None]],
        *,
        sensitive: bool = False,
    ) -> ExtractedField[str]:
        return _build_field_from_candidates(
            name, cands, rule_version=cfg.rules_version, method=method, sensitive=sensitive
        )

    return PaymentInfoSection(
        payment_terms=_pf("payment_terms", terms_c),
        payment_method=_pf("payment_method", pmeth_c),
        payment_reference=_pf("payment_reference", pref_c),
        bank_account_name=missing_field("bank_account_name", rule_version=cfg.rules_version),
        bank_account_number=_pf("bank_account_number", acct_c, sensitive=True),
        bank_identifier=_pf("bank_identifier", iban_c, sensitive=True),
        remittance_information=_pf("remittance_information", remit_c),
    )
