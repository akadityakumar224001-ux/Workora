"""Cautious, explainable data-type inference with explicit ambiguity reporting."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Final

from workora_engine.schema.models import (
    DEFAULT_NULL_TOKENS,
    EvidenceLevel,
    InferredDataType,
    TypeInferenceResult,
)

_BOOLEAN_TOKENS: Final[frozenset[str]] = frozenset({"true", "false", "yes", "no", "y", "n"})
_INT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[+-]?(?:0|[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)$"
)
_LEADING_ZERO_INT_PATTERN: Final[re.Pattern[str]] = re.compile(r"^0[0-9]+$")
_DECIMAL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[+-]?(?:(?:[0-9]+|[1-9][0-9]{0,2}(?:,[0-9]{3})+)\.[0-9]+"
    r"|[0-9]+(?:\.[0-9]+)?[eE][+-]?[0-9]+)$"
)
_PERCENT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[+-]?(?:[0-9]+|[1-9][0-9]{0,2}(?:,[0-9]{3})+)(?:\.[0-9]+)?\s*%$"
)
_CURRENCY_SYMBOL_MAP: Final[dict[str, str]] = {
    "$": "USD_OR_DOLLAR",
    "€": "EUR",
    "£": "GBP",
    "₹": "INR",
    "¥": "JPY_OR_CNY",
}
_ISO_CURRENCIES: Final[frozenset[str]] = frozenset(
    {"USD", "EUR", "GBP", "INR", "JPY", "CNY", "CAD", "AUD", "CHF", "SGD", "AED"}
)
_CURRENCY_PREFIX_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?P<paren>\()?\s*(?P<sign>[+-])?\s*(?P<cur>[$€£₹¥]|[A-Z]{3})\s*"
    r"(?P<num>(?:[0-9]+|[1-9][0-9]{0,2}(?:,[0-9]{3})+)(?:\.[0-9]{1,6})?)\s*(?P<cparen>\))?$"
)
_CURRENCY_SUFFIX_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?P<paren>\()?\s*(?P<sign>[+-])?\s*"
    r"(?P<num>(?:[0-9]+|[1-9][0-9]{0,2}(?:,[0-9]{3})+)(?:\.[0-9]{1,6})?)\s*"
    r"(?P<cur>[$€£₹¥]|[A-Z]{3})\s*(?P<cparen>\))?$"
)
_ISO_DATE_PATTERN: Final[re.Pattern[str]] = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$")
_ISO_DATETIME_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})[T ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-][0-9]{2}:?[0-9]{2})?$"
)
_SLASH_DATE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^([0-9]{1,2})([/\-.])([0-9]{1,2})\2([0-9]{4})$"
)
_TIME_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.[0-9]{1,6})?)?$"
)
_ALPHANUM_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?=[A-Za-z0-9\-_/]*\d{2,})[A-Za-z]{1,8}(?:[-_/]?[A-Za-z0-9]{1,10}){1,4}$"
)
_ID_COLUMN_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "code",
        "ref",
        "reference",
        "key",
        "sku",
        "upc",
        "ean",
        "isbn",
        "zip",
        "zipcode",
        "postal",
        "postcode",
        "phone",
        "tel",
        "telephone",
        "mobile",
        "account",
        "acct",
        "iban",
        "number",
        "num",
        "no",
        "invoice_no",
        "po_no",
        "pan",
        "gstin",
        "ssn",
        "tin",
    }
)


def is_null_token(value: str, null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS) -> bool:
    """Return True if a stripped string matches a configured null marker."""
    return value.strip().casefold() in null_tokens


def column_name_hints_identifier(normalised_name: str) -> bool:
    """Return True if a normalised column name strongly suggests an identifier field."""
    tokens = set(normalised_name.split("_"))
    if tokens & _ID_COLUMN_TOKENS:
        return True
    return normalised_name.endswith(("_id", "_code", "_no", "_num", "_ref", "_key", "_sku"))


def parse_currency_value(raw: str) -> tuple[Decimal, str] | None:
    """Parse a currency-formatted string and return `(Decimal, currency_label)`."""
    text = raw.strip()
    match = _CURRENCY_PREFIX_PATTERN.fullmatch(text) or _CURRENCY_SUFFIX_PATTERN.fullmatch(text)
    if match is None:
        return None
    paren = match.group("paren")
    cparen = match.group("cparen")
    if bool(paren) != bool(cparen):
        return None
    cur_raw = match.group("cur")
    if cur_raw in _CURRENCY_SYMBOL_MAP:
        cur_label = _CURRENCY_SYMBOL_MAP[cur_raw]
    elif cur_raw in _ISO_CURRENCIES:
        cur_label = cur_raw
    else:
        return None
    num_text = match.group("num").replace(",", "")
    try:
        dec = Decimal(num_text)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    if match.group("sign") == "-" or paren:
        dec = -dec
    return dec, cur_label


def parse_percentage_value(raw: str) -> Decimal | None:
    """Parse a percentage-formatted string (e.g. `12.5%`) as Decimal."""
    text = raw.strip()
    if not _PERCENT_PATTERN.fullmatch(text):
        return None
    body = text[:-1].strip().replace(",", "")
    try:
        val = Decimal(body)
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


def parse_numeric_decimal(raw: str) -> Decimal | None:
    """Parse an integer or decimal string (no leading-zero IDs) as finite Decimal."""
    text = raw.strip()
    if _LEADING_ZERO_INT_PATTERN.fullmatch(text):
        return None
    if _INT_PATTERN.fullmatch(text) or _DECIMAL_PATTERN.fullmatch(text):
        try:
            val = Decimal(text.replace(",", ""))
        except InvalidOperation:
            return None
        return val if val.is_finite() else None
    return None


def _is_valid_calendar_date(year: int, month: int, day: int) -> bool:
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


def _classify_single_value(
    raw: str,
) -> tuple[InferredDataType, str | None, str | None, bool]:
    """Return `(type, currency_label, date_format_tag, has_leading_zero)` for one non-null cell."""
    text = raw.strip()
    folded = text.casefold()

    if folded in _BOOLEAN_TOKENS:
        return InferredDataType.BOOLEAN, None, None, False

    if _LEADING_ZERO_INT_PATTERN.fullmatch(text):
        return InferredDataType.IDENTIFIER, None, None, True

    cur_parsed = parse_currency_value(text)
    if cur_parsed is not None:
        return InferredDataType.CURRENCY, cur_parsed[1], None, False

    if _PERCENT_PATTERN.fullmatch(text):
        return InferredDataType.PERCENTAGE, None, None, False

    if _INT_PATTERN.fullmatch(text):
        return InferredDataType.INTEGER, None, None, False

    if _DECIMAL_PATTERN.fullmatch(text):
        dec = parse_numeric_decimal(text)
        if dec is not None:
            return InferredDataType.DECIMAL, None, None, False

    dt_match = _ISO_DATETIME_PATTERN.fullmatch(text)
    if dt_match is not None:
        y, m, d, hh, mm = (int(dt_match.group(i)) for i in range(1, 6))
        ss = int(dt_match.group(6)) if dt_match.group(6) is not None else 0
        if _is_valid_calendar_date(y, m, d) and 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
            return InferredDataType.DATETIME, None, "ISO_DATETIME", False

    iso_match = _ISO_DATE_PATTERN.fullmatch(text)
    if iso_match is not None:
        y, m, d = int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
        if _is_valid_calendar_date(y, m, d):
            return InferredDataType.DATE, None, "ISO_YYYY_MM_DD", False

    slash_match = _SLASH_DATE_PATTERN.fullmatch(text)
    if slash_match is not None:
        p1, sep, p2, year_s = (
            int(slash_match.group(1)),
            slash_match.group(2),
            int(slash_match.group(3)),
            int(slash_match.group(4)),
        )
        dmy_ok = _is_valid_calendar_date(year_s, p2, p1)
        mdy_ok = _is_valid_calendar_date(year_s, p1, p2)
        if dmy_ok and mdy_ok:
            return InferredDataType.DATE, None, f"AMBIGUOUS_DMY_OR_MDY({sep})", False
        if dmy_ok:
            return InferredDataType.DATE, None, f"DMY({sep})", False
        if mdy_ok:
            return InferredDataType.DATE, None, f"MDY({sep})", False

    tm_match = _TIME_PATTERN.fullmatch(text)
    if tm_match is not None:
        hh, mm = int(tm_match.group(1)), int(tm_match.group(2))
        ss = int(tm_match.group(3)) if tm_match.group(3) is not None else 0
        try:
            time(hh, mm, ss)
            return InferredDataType.TIME, None, None, False
        except ValueError:
            pass

    if _ALPHANUM_ID_PATTERN.fullmatch(text):
        return InferredDataType.IDENTIFIER, None, None, False

    return InferredDataType.TEXT, None, None, False


def _evidence_for_count(
    non_null_count: int, min_evidence_rows: int, *, clean: bool
) -> EvidenceLevel:
    if non_null_count == 0:
        return EvidenceLevel.NONE
    if not clean:
        return EvidenceLevel.WEAK
    if non_null_count >= max(min_evidence_rows * 2, 10):
        return EvidenceLevel.STRONG
    if non_null_count >= min_evidence_rows:
        return EvidenceLevel.MODERATE
    return EvidenceLevel.WEAK


def infer_column_type(
    values: Sequence[str],
    *,
    normalised_name: str = "",
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
    min_evidence_rows: int = 5,
) -> TypeInferenceResult:
    """Infer column type conservatively while preserving ambiguity and identifier safety."""
    sample_size = len(values)
    counts: Counter[InferredDataType] = Counter()
    currencies: set[str] = set()
    date_formats: set[str] = set()
    has_leading_zeros = False
    non_null = 0
    numeric_notes: list[str] = []
    ambiguities: list[str] = []

    for raw in values:
        if is_null_token(raw, null_tokens):
            continue
        non_null += 1
        inferred, cur_label, fmt_tag, leading_zero = _classify_single_value(raw)
        counts[inferred] += 1
        if cur_label is not None:
            currencies.add(cur_label)
        if fmt_tag is not None:
            date_formats.add(fmt_tag)
        if leading_zero:
            has_leading_zeros = True

    if non_null == 0:
        return TypeInferenceResult(
            inferred_type=InferredDataType.UNKNOWN,
            evidence_level=EvidenceLevel.NONE,
            detection_method="no_non_null_values",
            sample_size=sample_size,
            non_null_sample_size=0,
        )

    observed = set(counts.keys())
    id_hint = column_name_hints_identifier(normalised_name) if normalised_name else False
    type_counts_dict = {t.value: c for t, c in sorted(counts.items(), key=lambda kv: kv[0].value)}

    # Protect leading-zero and ID-hinted integer columns from numeric coercion.
    if has_leading_zeros:
        numeric_notes.append("leading_zeros_preserved_as_identifier")
        if observed <= {InferredDataType.IDENTIFIER, InferredDataType.INTEGER}:
            return TypeInferenceResult(
                inferred_type=InferredDataType.IDENTIFIER,
                evidence_level=_evidence_for_count(non_null, min_evidence_rows, clean=True),
                detection_method="leading_zero_identifier_guard",
                sample_size=sample_size,
                non_null_sample_size=non_null,
                type_counts=type_counts_dict,
                has_leading_zeros=True,
                numeric_pattern_notes=tuple(numeric_notes),
            )

    if id_hint and observed <= {InferredDataType.IDENTIFIER, InferredDataType.INTEGER}:
        numeric_notes.append("column_name_hints_identifier_not_numeric_quantity")
        return TypeInferenceResult(
            inferred_type=InferredDataType.IDENTIFIER,
            evidence_level=_evidence_for_count(non_null, min_evidence_rows, clean=False)
            if observed == {InferredDataType.INTEGER}
            else _evidence_for_count(non_null, min_evidence_rows, clean=True),
            detection_method="identifier_name_and_pattern_guard",
            sample_size=sample_size,
            non_null_sample_size=non_null,
            ambiguity_indicators=(
                ("numeric_values_in_identifier_named_column",)
                if InferredDataType.INTEGER in observed
                else ()
            ),
            type_counts=type_counts_dict,
            has_leading_zeros=has_leading_zeros,
            numeric_pattern_notes=tuple(numeric_notes),
        )

    # Disambiguate slash/dash dates across the entire sample before declaring a format.
    if observed == {InferredDataType.DATE}:
        has_dmy = any(f.startswith("DMY(") for f in date_formats)
        has_mdy = any(f.startswith("MDY(") for f in date_formats)
        only_ambig = all(f.startswith("AMBIGUOUS_") for f in date_formats)
        resolved_formats = sorted(date_formats)
        if has_dmy and has_mdy:
            ambiguities.append("conflicting_DMY_and_MDY_date_orders_observed")
            return TypeInferenceResult(
                inferred_type=InferredDataType.DATE,
                evidence_level=EvidenceLevel.WEAK,
                detection_method="pattern_date_with_conflict",
                sample_size=sample_size,
                non_null_sample_size=non_null,
                ambiguity_indicators=tuple(ambiguities),
                detected_date_formats=tuple(resolved_formats),
                type_counts=type_counts_dict,
            )
        if only_ambig:
            ambiguities.append("ambiguous_day_month_order_DMY_vs_MDY")
            return TypeInferenceResult(
                inferred_type=InferredDataType.DATE,
                evidence_level=EvidenceLevel.WEAK,
                detection_method="pattern_date_ambiguous",
                sample_size=sample_size,
                non_null_sample_size=non_null,
                ambiguity_indicators=tuple(ambiguities),
                detected_date_formats=tuple(resolved_formats),
                type_counts=type_counts_dict,
            )
        if has_dmy:
            resolved_formats = [f for f in resolved_formats if not f.startswith("AMBIGUOUS_")]
        elif has_mdy:
            resolved_formats = [f for f in resolved_formats if not f.startswith("AMBIGUOUS_")]
        return TypeInferenceResult(
            inferred_type=InferredDataType.DATE,
            evidence_level=_evidence_for_count(non_null, min_evidence_rows, clean=True),
            detection_method="pattern_date",
            sample_size=sample_size,
            non_null_sample_size=non_null,
            detected_date_formats=tuple(resolved_formats),
            type_counts=type_counts_dict,
        )

    # Combine integer + decimal cautiously into DECIMAL with explicit note.
    if observed == {InferredDataType.INTEGER, InferredDataType.DECIMAL}:
        numeric_notes.append("integer_and_decimal_combined")
        return TypeInferenceResult(
            inferred_type=InferredDataType.DECIMAL,
            evidence_level=_evidence_for_count(non_null, min_evidence_rows, clean=True),
            detection_method="numeric_promotion_int_decimal",
            sample_size=sample_size,
            non_null_sample_size=non_null,
            type_counts=type_counts_dict,
            numeric_pattern_notes=tuple(numeric_notes),
        )

    # Single pure type observed.
    if len(observed) == 1:
        sole_type = next(iter(observed))
        if sole_type is InferredDataType.CURRENCY and len(currencies) > 1:
            ambiguities.append(f"multiple_currencies_detected:{','.join(sorted(currencies))}")
        if sole_type is InferredDataType.INTEGER:
            numeric_notes.append("integer_values_do_not_imply_quantity_without_context")
        return TypeInferenceResult(
            inferred_type=sole_type,
            evidence_level=_evidence_for_count(
                non_null, min_evidence_rows, clean=(len(ambiguities) == 0)
            ),
            detection_method=f"uniform_pattern_{sole_type.value.lower()}",
            sample_size=sample_size,
            non_null_sample_size=non_null,
            ambiguity_indicators=tuple(ambiguities),
            detected_date_formats=tuple(sorted(date_formats)),
            detected_currencies=tuple(sorted(currencies)),
            type_counts=type_counts_dict,
            has_leading_zeros=has_leading_zeros,
            numeric_pattern_notes=tuple(numeric_notes),
        )

    # Multiple incompatible concrete types observed → MIXED (explicitly reported).
    observed_names = sorted(t.value for t in observed)
    ambiguities.append(f"mixed_types_observed:{','.join(observed_names)}")
    if len(currencies) > 1:
        ambiguities.append(f"multiple_currencies_detected:{','.join(sorted(currencies))}")
    return TypeInferenceResult(
        inferred_type=InferredDataType.MIXED,
        evidence_level=EvidenceLevel.WEAK,
        detection_method="mixed_value_patterns",
        sample_size=sample_size,
        non_null_sample_size=non_null,
        ambiguity_indicators=tuple(ambiguities),
        detected_date_formats=tuple(sorted(date_formats)),
        detected_currencies=tuple(sorted(currencies)),
        type_counts=type_counts_dict,
        has_leading_zeros=has_leading_zeros,
        numeric_pattern_notes=tuple(numeric_notes),
    )


def parse_comparable_date(raw: str, detected_formats: tuple[str, ...]) -> date | None:
    """Parse a date string strictly when format is unambiguous."""
    text = raw.strip()
    dt_match = _ISO_DATETIME_PATTERN.fullmatch(text)
    if dt_match is not None:
        try:
            return datetime(
                int(dt_match.group(1)),
                int(dt_match.group(2)),
                int(dt_match.group(3)),
            ).date()
        except ValueError:
            return None
    iso_match = _ISO_DATE_PATTERN.fullmatch(text)
    if iso_match is not None:
        try:
            return date(
                int(iso_match.group(1)),
                int(iso_match.group(2)),
                int(iso_match.group(3)),
            )
        except ValueError:
            return None
    slash_match = _SLASH_DATE_PATTERN.fullmatch(text)
    if slash_match is None:
        return None
    has_dmy = any(f.startswith("DMY(") for f in detected_formats)
    has_mdy = any(f.startswith("MDY(") for f in detected_formats)
    if has_dmy and not has_mdy:
        try:
            return date(
                int(slash_match.group(4)),
                int(slash_match.group(3)),
                int(slash_match.group(1)),
            )
        except ValueError:
            return None
    if has_mdy and not has_dmy:
        try:
            return date(
                int(slash_match.group(4)),
                int(slash_match.group(1)),
                int(slash_match.group(3)),
            )
        except ValueError:
            return None
    return None
