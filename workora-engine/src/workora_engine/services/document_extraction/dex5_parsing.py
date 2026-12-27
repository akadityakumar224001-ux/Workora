"""Safe exact-Decimal money, currency, date, and masking parsers (DEX-5).

Aligned with E5 `standardisation.py` rules:
- Zero binary floating-point arithmetic for monetary values, rates, or quantities.
- Never guesses ambiguous dates (e.g., `03/04/2026`) or ambiguous numbers (e.g., `1,234`).
- Never assumes a currency or silently converts FX.
- Never silently rounds financial values.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Final

from workora_engine.services.document_extraction.dex5_models import FieldStatus

_MONTH_MAP: Final[dict[str, int]] = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DMY_NAMED_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(\d{1,2})[\s\-/.]+([A-Za-z]{3,9})[\s\-/.,]+(\d{4})\b"
)
_MDY_NAMED_RE: Final[re.Pattern[str]] = re.compile(
    r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\b"
)
_NUM_DATE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(\d{1,2})([/\-.])(\d{1,2})\2(\d{4})\b"
)

_SYMBOL_TO_CURRENCY: Final[dict[str, tuple[str, bool]]] = {
    "€": ("EUR", False),
    "£": ("GBP", False),
    "₹": ("INR", False),
    "Rs.": ("INR", True),
    "Rs": ("INR", True),
    "$": ("USD", True),  # Ambiguous across USD/CAD/AUD unless ISO code also appears.
    "¥": ("JPY", True),  # Ambiguous across JPY/CNY unless ISO code appears.
}
_ISO_CURRENCIES: Final[frozenset[str]] = frozenset(
    {
        "USD", "EUR", "GBP", "INR", "JPY", "CNY", "CAD", "AUD", "CHF", "SGD",
        "AED", "SAR", "NZD", "ZAR", "SEK", "NOK", "DKK", "MXN", "BRL", "HKD",
    }
)
_ISO_CURR_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(" + "|".join(sorted(_ISO_CURRENCIES)) + r")\b"
)
_AMOUNT_RAW_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<paren>\()?\s*(?P<sign>[-+])?\s*"
    r"(?P<cur_pre>[$€£₹¥]|Rs\.?|[A-Z]{3})?\s*"
    r"(?P<num>\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"\s*(?P<cur_post>[$€£₹¥]|[A-Z]{3})?\s*"
    r"(?P<tail_sign>-|CR|DR)?\s*(?P<paren_end>\))?",
    re.IGNORECASE,
)


def parse_safe_date(
    raw: str, *, date_order: str = "AUTO_UNAMBIGUOUS"
) -> tuple[date | None, FieldStatus, str | None]:
    """Parse date only when unambiguous or explicitly configured; never guess DMY vs MDY."""
    text = raw.strip()
    if not text:
        return None, FieldStatus.MISSING, "Empty date value."

    m_iso = _ISO_DATE_RE.search(text)
    if m_iso:
        try:
            return (
                date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))),
                FieldStatus.EXTRACTED,
                None,
            )
        except ValueError as exc:
            return None, FieldStatus.INVALID, f"Invalid calendar date: {exc}"

    m_dmy = _DMY_NAMED_RE.search(text)
    if m_dmy and m_dmy.group(2).lower() in _MONTH_MAP:
        try:
            return date(
                int(m_dmy.group(3)), _MONTH_MAP[m_dmy.group(2).lower()], int(m_dmy.group(1))
            ), FieldStatus.EXTRACTED, None
        except ValueError as exc:
            return None, FieldStatus.INVALID, f"Invalid calendar date: {exc}"

    m_mdy = _MDY_NAMED_RE.search(text)
    if m_mdy and m_mdy.group(1).lower() in _MONTH_MAP:
        try:
            return date(
                int(m_mdy.group(3)), _MONTH_MAP[m_mdy.group(1).lower()], int(m_mdy.group(2))
            ), FieldStatus.EXTRACTED, None
        except ValueError as exc:
            return None, FieldStatus.INVALID, f"Invalid calendar date: {exc}"

    m_num = _NUM_DATE_RE.search(text)
    if m_num:
        a, b, yr = int(m_num.group(1)), int(m_num.group(3)), int(m_num.group(4))
        if a > 12 and b <= 12:
            try:
                return date(yr, b, a), FieldStatus.EXTRACTED, None
            except ValueError as exc:
                return None, FieldStatus.INVALID, f"Invalid calendar date: {exc}"
        if b > 12 and a <= 12:
            try:
                return date(yr, a, b), FieldStatus.EXTRACTED, None
            except ValueError as exc:
                return None, FieldStatus.INVALID, f"Invalid calendar date: {exc}"
        if date_order == "DMY":
            try:
                return date(yr, b, a), FieldStatus.EXTRACTED_WITH_WARNING, (
                    "Resolved numeric date using configured DMY order."
                )
            except ValueError as exc:
                return None, FieldStatus.INVALID, f"Invalid DMY date: {exc}"
        if date_order == "MDY":
            try:
                return date(yr, a, b), FieldStatus.EXTRACTED_WITH_WARNING, (
                    "Resolved numeric date using configured MDY order."
                )
            except ValueError as exc:
                return None, FieldStatus.INVALID, f"Invalid MDY date: {exc}"
        return None, FieldStatus.AMBIGUOUS, (
            f"Ambiguous numeric date '{m_num.group(0)}' (both components <= 12); "
            "explicit date_order configuration required."
        )

    return None, FieldStatus.INVALID, f"Unrecognised date format: '{text[:40]}'."


def detect_currency_in_text(raw: str) -> tuple[str | None, bool, str | None]:
    """Detect ISO currency code or symbol (flagging ambiguous bare `$`/`¥`/`Rs`)."""
    iso_matches = sorted(set(_ISO_CURR_RE.findall(raw.upper())))
    if len(iso_matches) == 1:
        return iso_matches[0], False, None
    if len(iso_matches) > 1:
        return None, True, f"Conflicting ISO currency codes found: {iso_matches}."

    for sym, (code, ambiguous) in _SYMBOL_TO_CURRENCY.items():
        if sym in raw:
            note = f"Currency symbol '{sym}' mapped heuristically to {code}." if ambiguous else None
            return code, ambiguous, note
    return None, False, None


def parse_safe_decimal(
    raw: str,
    *,
    number_locale: str = "AUTO_UNAMBIGUOUS",
) -> tuple[Decimal | None, str | None, FieldStatus, str | None]:
    """Parse monetary/numeric token to exact `Decimal` without silent guessing or rounding.

    Returns `(decimal_value, detected_currency, status, reason)`.
    """
    text = raw.strip()
    if not text:
        return None, None, FieldStatus.MISSING, "Empty numeric value."

    m = _AMOUNT_RAW_RE.search(text)
    if not m:
        return None, None, FieldStatus.INVALID, f"No numeric amount found in '{text[:40]}'."

    # Extract currency context strictly from matched prefix/suffix.
    cur_code: str | None = None
    cur_ambig = False
    for tok in (m.group("cur_pre"), m.group("cur_post")):
        if not tok:
            continue
        up = tok.upper()
        if up in _ISO_CURRENCIES:
            cur_code = up
            break
        if tok in _SYMBOL_TO_CURRENCY:
            cur_code, cur_ambig = _SYMBOL_TO_CURRENCY[tok]
            break

    num_str = m.group("num").replace(" ", "")
    negative = False
    if m.group("paren") and m.group("paren_end"):
        negative = True
    elif m.group("sign") == "-":
        negative = True
    tail = (m.group("tail_sign") or "").upper()
    if tail in {"-", "CR"}:
        negative = True

    reason: str | None = None
    status = FieldStatus.EXTRACTED

    if "," in num_str and "." in num_str:
        # Both separators present: last separator is unambiguously the decimal mark.
        if num_str.rfind(",") > num_str.rfind("."):
            normalised = num_str.replace(".", "").replace(",", ".")
        else:
            normalised = num_str.replace(",", "")
    elif "," in num_str:
        parts = num_str.split(",")
        if len(parts) > 2:
            # Multiple commas (e.g. 1,234,567) -> thousands separator.
            normalised = num_str.replace(",", "")
        elif len(parts[1]) == 3:
            # Ambiguous single comma with 3 trailing digits (e.g., "1,234")!
            if number_locale == "DOT_DECIMAL":
                normalised = num_str.replace(",", "")
                status = FieldStatus.EXTRACTED_WITH_WARNING
                reason = "Interpreted comma as thousands separator per DOT_DECIMAL locale."
            elif number_locale == "COMMA_DECIMAL":
                normalised = num_str.replace(",", ".")
                status = FieldStatus.EXTRACTED_WITH_WARNING
                reason = "Interpreted comma as decimal separator per COMMA_DECIMAL locale."
            else:
                return None, cur_code, FieldStatus.AMBIGUOUS, (
                    f"Ambiguous number format '{num_str}'; specify number_locale to disambiguate."
                )
        else:
            normalised = num_str.replace(",", ".")
    elif "." in num_str:
        parts = num_str.split(".")
        if len(parts) > 2:
            normalised = num_str.replace(".", "")
        elif len(parts[1]) == 3 and number_locale == "COMMA_DECIMAL":
            normalised = num_str.replace(".", "")
            status = FieldStatus.EXTRACTED_WITH_WARNING
            reason = "Interpreted dot as thousands separator per COMMA_DECIMAL locale."
        else:
            normalised = num_str
    else:
        normalised = num_str

    try:
        dec_val = Decimal(normalised)
    except InvalidOperation:
        return None, cur_code, FieldStatus.INVALID, f"Invalid decimal '{normalised}'."

    if negative and dec_val > 0:
        dec_val = -dec_val

    if cur_ambig and status is FieldStatus.EXTRACTED:
        status = FieldStatus.EXTRACTED_WITH_WARNING
        reason = f"Ambiguous currency symbol detected (mapped heuristically to {cur_code})."

    return dec_val, cur_code, status, reason


def parse_safe_percentage(raw: str, *, number_locale: str = "AUTO_UNAMBIGUOUS") -> Decimal | None:
    cleaned = raw.strip().replace("%", "").strip()
    val, _cur, status, _reason = parse_safe_decimal(cleaned, number_locale=number_locale)
    if status in {FieldStatus.EXTRACTED, FieldStatus.EXTRACTED_WITH_WARNING}:
        return val
    return None
