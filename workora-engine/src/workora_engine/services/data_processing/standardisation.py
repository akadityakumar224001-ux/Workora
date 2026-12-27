"""Pure, deterministic value standardisers using exact Decimal and explicit date rules."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    ROUND_UP,
    Decimal,
    InvalidOperation,
)
from typing import Final, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from workora_engine.core.exceptions import ErrorCode
from workora_engine.schema.models import InferredDataType
from workora_engine.schema.type_inference import is_null_token
from workora_engine.services.data_processing.models import (
    FieldStandardisationConfig,
    RoundingMode,
    TextCaseMode,
)

_WHITESPACE_RUN: Final[re.Pattern[str]] = re.compile(r"\s+")
_LEADING_ZERO_INT: Final[re.Pattern[str]] = re.compile(r"^0[0-9]+$")
_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_ISO_DATETIME_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-][0-9]{2}:?[0-9]{2})?$"
)
_AMBIGUOUS_SLASH_DATE_RE: Final[re.Pattern[str]] = re.compile(
    r"^([0-9]{1,2})[/\-.]([0-9]{1,2})[/\-.]([0-9]{4})$"
)
_CURRENCY_SYMBOLS: Final[dict[str, str]] = {
    "$": "USD_OR_DOLLAR",
    "€": "EUR",
    "£": "GBP",
    "₹": "INR",
    "¥": "JPY_OR_CNY",
}
_ISO_CURRENCIES: Final[frozenset[str]] = frozenset(
    {"USD", "EUR", "GBP", "INR", "JPY", "CNY", "CAD", "AUD", "CHF", "SGD", "AED"}
)
_CURRENCY_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<prefix>[$€£₹¥]|[A-Z]{3})?(?P<body>[^A-Za-z$€£₹¥]+)(?P<suffix>[$€£₹¥]|[A-Z]{3})?"
)
_ROUNDING_MAP: Final[dict[RoundingMode, str]] = {
    RoundingMode.HALF_UP: ROUND_HALF_UP,
    RoundingMode.HALF_EVEN: ROUND_HALF_EVEN,
    RoundingMode.DOWN: ROUND_DOWN,
    RoundingMode.UP: ROUND_UP,
}
_BOOL_TRUE: Final[frozenset[str]] = frozenset({"true", "yes", "y"})
_BOOL_FALSE: Final[frozenset[str]] = frozenset({"false", "no", "n"})
_VALID_UNICODE_FORMS: Final[frozenset[str]] = frozenset({"NFC", "NFKC", "NFD", "NFKD"})


@dataclass(frozen=True, slots=True)
class StandardisationOutcome:
    """Result of standardising one cell value."""

    value: str
    ok: bool
    changed: bool = False
    is_null: bool = False
    detected_currency: str | None = None
    error_code: ErrorCode | None = None
    explanation: str = ""
    recommended_action: str = ""
    is_warning: bool = False


def resolve_timezone(name: str | None) -> tzinfo | None:
    if name is None:
        return None
    if name.upper() == "UTC":
        return UTC
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown timezone: {name!r}") from exc


def standardise_text(raw: str, cfg: FieldStandardisationConfig) -> StandardisationOutcome:
    """Normalise Unicode, whitespace, optional case, and check max_length without truncation."""
    if cfg.unicode_form not in _VALID_UNICODE_FORMS:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.CONFIGURATION_ERROR,
            explanation=f"Unsupported Unicode normalisation form: {cfg.unicode_form!r}.",
            recommended_action="Use NFC, NFKC, NFD, or NFKD in field configuration.",
        )
    unicode_form = cast(Literal["NFC", "NFKC", "NFD", "NFKD"], cfg.unicode_form)
    text = unicodedata.normalize(unicode_form, raw)
    if cfg.trim_text:
        text = text.strip()
    if cfg.normalise_whitespace:
        text = _WHITESPACE_RUN.sub(" ", text)
    if cfg.case_mode is TextCaseMode.LOWER:
        text = text.lower()
    elif cfg.case_mode is TextCaseMode.UPPER:
        text = text.upper()
    elif cfg.case_mode is TextCaseMode.TITLE:
        text = text.title()

    if cfg.max_length is not None and len(text) > cfg.max_length:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.UNEXPECTED_DATA_TYPE,
            explanation=(
                f"Text length {len(text)} exceeds configured maximum {cfg.max_length}; "
                "refusing silent truncation."
            ),
            recommended_action="Review value or increase max_length explicitly.",
        )
    return StandardisationOutcome(value=text, ok=True, changed=(text != raw))


def standardise_identifier(raw: str, cfg: FieldStandardisationConfig) -> StandardisationOutcome:
    """Preserve leading zeros and exact business casing for identifier strings."""
    cleaned = unicodedata.normalize("NFKC", raw).strip() if cfg.trim_text else raw
    if cfg.max_length is not None and len(cleaned) > cfg.max_length:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_IDENTIFIER,
            explanation=f"Identifier length {len(cleaned)} exceeds max_length {cfg.max_length}.",
            recommended_action="Verify identifier format or update max_length.",
        )
    return StandardisationOutcome(value=cleaned, ok=True, changed=(cleaned != raw))


def _is_ambiguous_slash_date(text: str) -> bool:
    match = _AMBIGUOUS_SLASH_DATE_RE.fullmatch(text)
    if match is None:
        return False
    p1, p2 = int(match.group(1)), int(match.group(2))
    return 1 <= p1 <= 12 and 1 <= p2 <= 12


def standardise_date(raw: str, cfg: FieldStandardisationConfig) -> StandardisationOutcome:
    """Parse unambiguous ISO dates or explicitly configured formats into ISO output."""
    text = raw.strip()
    parsed: date | None = None

    if _ISO_DATE_RE.fullmatch(text):
        try:
            parsed = date.fromisoformat(text)
        except ValueError:
            return StandardisationOutcome(
                value=raw,
                ok=False,
                error_code=ErrorCode.INVALID_DATE,
                explanation="Calendar date is invalid.",
                recommended_action="Correct the source date value.",
            )
    elif cfg.input_date_formats:
        for fmt in cfg.input_date_formats:
            try:
                parsed = datetime.strptime(text, fmt).date()
                break
            except ValueError:
                continue
        if parsed is None:
            return StandardisationOutcome(
                value=raw,
                ok=False,
                error_code=ErrorCode.INVALID_DATE,
                explanation="Date does not match any configured input_date_formats.",
                recommended_action="Correct the date or explicitly approve its format.",
            )
    elif _is_ambiguous_slash_date(text):
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.TYPE_INFERENCE_AMBIGUOUS,
            explanation=(
                "Ambiguous day/month date order (e.g., DMY vs MDY) with no explicit "
                "input_date_formats configured."
            ),
            recommended_action="Configure an explicit input_date_formats rule before retrying.",
        )
    else:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_DATE,
            explanation="Unrecognised date format and no explicit input_date_formats configured.",
            recommended_action="Correct the value or configure an explicit source date format.",
        )

    output = parsed.strftime(cfg.output_date_format)
    return StandardisationOutcome(value=output, ok=True, changed=(output != raw))


def standardise_datetime(raw: str, cfg: FieldStandardisationConfig) -> StandardisationOutcome:
    """Parse ISO or explicitly configured datetimes with controlled timezone handling."""
    text = raw.strip()
    parsed: datetime | None = None

    if _ISO_DATETIME_RE.fullmatch(text):
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(iso_text)
        except ValueError:
            parsed = None

    if parsed is None and cfg.input_date_formats:
        for fmt in cfg.input_date_formats:
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue

    if parsed is None:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_DATE,
            explanation="Datetime value could not be parsed under configured rules.",
            recommended_action="Provide an ISO-8601 datetime or configure input_date_formats.",
        )

    if parsed.tzinfo is None and cfg.assume_timezone is not None:
        try:
            tz = resolve_timezone(cfg.assume_timezone)
        except ValueError as exc:
            return StandardisationOutcome(
                value=raw,
                ok=False,
                error_code=ErrorCode.CONFIGURATION_ERROR,
                explanation=str(exc),
                recommended_action="Configure a valid IANA timezone name or 'UTC'.",
            )
        parsed = parsed.replace(tzinfo=tz)

    if cfg.output_timezone is not None:
        if parsed.tzinfo is None:
            return StandardisationOutcome(
                value=raw,
                ok=False,
                error_code=ErrorCode.INVALID_DATE,
                explanation=(
                    "Cannot convert naive datetime to output_timezone without assume_timezone."
                ),
                recommended_action="Set assume_timezone explicitly or supply timezone offsets.",
            )
        try:
            out_tz = resolve_timezone(cfg.output_timezone)
        except ValueError as exc:
            return StandardisationOutcome(
                value=raw,
                ok=False,
                error_code=ErrorCode.CONFIGURATION_ERROR,
                explanation=str(exc),
                recommended_action="Configure a valid IANA timezone name or 'UTC'.",
            )
        if out_tz is not None:
            parsed = parsed.astimezone(out_tz)

    output = parsed.isoformat()
    return StandardisationOutcome(value=output, ok=True, changed=(output != raw))


def _parse_decimal_body(text: str, cfg: FieldStandardisationConfig) -> Decimal | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1].strip()
    if cleaned.startswith("-"):
        negative = True
        cleaned = cleaned[1:].strip()
    elif cleaned.startswith("+"):
        cleaned = cleaned[1:].strip()

    if cfg.thousands_separator:
        cleaned = cleaned.replace(cfg.thousands_separator, "")
    if cfg.decimal_separator != ".":
        if "." in cleaned:
            return None
        cleaned = cleaned.replace(cfg.decimal_separator, ".")

    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    if negative:
        dec = -dec
    return dec


def _apply_decimal_scale(
    value: Decimal, cfg: FieldStandardisationConfig
) -> tuple[Decimal | None, ErrorCode | None, str]:
    if cfg.decimal_places is None:
        return value, None, ""
    quant = Decimal(10) ** (-cfg.decimal_places)
    # Determine actual fractional digits without scientific notation loss.
    normalised_str = format(value, "f")
    frac_digits = len(normalised_str.split(".", 1)[1]) if "." in normalised_str else 0
    if cfg.rounding_mode is RoundingMode.NONE:
        if frac_digits > cfg.decimal_places:
            return (
                None,
                ErrorCode.INVALID_NUMERIC,
                (
                    f"Value has {frac_digits} decimal places, exceeding configured "
                    f"{cfg.decimal_places} with rounding_mode=NONE."
                ),
            )
        return value.quantize(quant), None, ""
    rounding = _ROUNDING_MAP[cfg.rounding_mode]
    return value.quantize(quant, rounding=rounding), None, ""


def standardise_decimal(raw: str, cfg: FieldStandardisationConfig) -> StandardisationOutcome:
    """Parse exact Decimal values without binary float conversion or silent rounding."""
    text = raw.strip()
    if cfg.preserve_leading_zeros and _LEADING_ZERO_INT.fullmatch(text):
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_IDENTIFIER,
            explanation=(
                "Value contains leading zeros and may be an identifier; refusing numeric coercion."
            ),
            recommended_action="Configure column as IDENTIFIER or disable preserve_leading_zeros.",
        )
    dec = _parse_decimal_body(text, cfg)
    if dec is None:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_NUMERIC,
            explanation="Value is not a valid finite decimal number under configured separators.",
            recommended_action="Correct the numeric value or verify decimal/thousands separators.",
        )
    scaled, err_code, err_msg = _apply_decimal_scale(dec, cfg)
    if scaled is None:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=err_code,
            explanation=err_msg,
            recommended_action="Configure an explicit rounding_mode or increase decimal_places.",
        )
    output = format(scaled, "f")
    return StandardisationOutcome(value=output, ok=True, changed=(output != raw))


def standardise_integer(raw: str, cfg: FieldStandardisationConfig) -> StandardisationOutcome:
    """Parse exact integer values (rejecting fractions and leading-zero identifiers)."""
    text = raw.strip()
    if cfg.preserve_leading_zeros and _LEADING_ZERO_INT.fullmatch(text):
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_IDENTIFIER,
            explanation="Leading-zero value rejected from integer coercion to preserve IDs.",
            recommended_action="Set target_type=IDENTIFIER for code/ZIP/account fields.",
        )
    dec = _parse_decimal_body(text, cfg)
    if dec is None or dec != dec.to_integral_value():
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_NUMERIC,
            explanation="Value is not a valid integer.",
            recommended_action="Correct the value or configure target_type=DECIMAL.",
        )
    output = str(int(dec))
    return StandardisationOutcome(value=output, ok=True, changed=(output != raw))


def standardise_currency(raw: str, cfg: FieldStandardisationConfig) -> StandardisationOutcome:
    """Parse exact currency amount preserving detected currency code (no FX conversion)."""
    text = raw.strip()
    match = _CURRENCY_TOKEN_RE.fullmatch(text)
    if match is None:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_NUMERIC,
            explanation="Currency value could not be parsed.",
            recommended_action="Check currency symbol/ISO code and numeric formatting.",
        )
    prefix = match.group("prefix")
    suffix = match.group("suffix")
    body = match.group("body")
    if prefix and suffix:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_NUMERIC,
            explanation="Ambiguous value contains both leading and trailing currency tokens.",
            recommended_action="Retain only one currency symbol or ISO code.",
        )

    cur_token = prefix or suffix
    detected_currency: str | None = None
    if cur_token is not None:
        if cur_token in _CURRENCY_SYMBOLS:
            detected_currency = _CURRENCY_SYMBOLS[cur_token]
        elif cur_token in _ISO_CURRENCIES:
            detected_currency = cur_token
        else:
            return StandardisationOutcome(
                value=raw,
                ok=False,
                error_code=ErrorCode.INVALID_NUMERIC,
                explanation=f"Unrecognised currency code '{cur_token}'.",
                recommended_action="Supply a supported ISO-4217 code or currency symbol.",
            )
    elif cfg.default_currency is not None:
        detected_currency = cfg.default_currency
    elif cfg.require_currency:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.MISSING_MANDATORY_FIELD,
            explanation="Currency code is missing and no default_currency is configured.",
            recommended_action="Provide currency codes or explicitly configure default_currency.",
        )

    dec = _parse_decimal_body(body, cfg)
    if dec is None:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_NUMERIC,
            explanation="Numeric portion of currency value is invalid.",
            recommended_action="Correct the monetary amount.",
        )
    scaled, err_code, err_msg = _apply_decimal_scale(dec, cfg)
    if scaled is None:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=err_code,
            explanation=err_msg,
            recommended_action="Configure rounding_mode explicitly or adjust decimal_places.",
        )
    output = format(scaled, "f")
    is_warn = detected_currency is None and cfg.default_currency is None
    return StandardisationOutcome(
        value=output,
        ok=True,
        changed=(output != raw),
        detected_currency=detected_currency,
        is_warning=is_warn,
        explanation=("Currency code was not present in source value." if is_warn else ""),
        recommended_action=("Confirm currency context for this column." if is_warn else ""),
    )


def standardise_percentage(raw: str, cfg: FieldStandardisationConfig) -> StandardisationOutcome:
    """Parse percentage string into exact Decimal numeric representation (e.g. `12.5%` → `12.5`)."""
    text = raw.strip()
    if not text.endswith("%"):
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_NUMERIC,
            explanation="Percentage value must end with '%'.",
            recommended_action="Format percentage consistently or use DECIMAL target type.",
        )
    dec = _parse_decimal_body(text[:-1], cfg)
    if dec is None:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=ErrorCode.INVALID_NUMERIC,
            explanation="Percentage numeric body is invalid.",
            recommended_action="Correct the percentage value.",
        )
    scaled, err_code, err_msg = _apply_decimal_scale(dec, cfg)
    if scaled is None:
        return StandardisationOutcome(
            value=raw,
            ok=False,
            error_code=err_code,
            explanation=err_msg,
            recommended_action="Configure rounding_mode explicitly or adjust decimal_places.",
        )
    output = format(scaled, "f")
    return StandardisationOutcome(value=output, ok=True, changed=(output != raw))


def standardise_boolean(raw: str) -> StandardisationOutcome:
    """Normalise boolean tokens strictly to `'true'` / `'false'`."""
    folded = raw.strip().casefold()
    if folded in _BOOL_TRUE:
        return StandardisationOutcome(value="true", ok=True, changed=(raw != "true"))
    if folded in _BOOL_FALSE:
        return StandardisationOutcome(value="false", ok=True, changed=(raw != "false"))
    return StandardisationOutcome(
        value=raw,
        ok=False,
        error_code=ErrorCode.UNEXPECTED_DATA_TYPE,
        explanation="Value is not a recognised boolean token.",
        recommended_action="Use true/false or yes/no values.",
    )


def standardise_field_value(
    raw: str,
    cfg: FieldStandardisationConfig,
    *,
    null_output_value: str = "",
) -> StandardisationOutcome:
    """Dispatch field standardisation according to explicit FieldStandardisationConfig."""
    if is_null_token(raw, cfg.null_tokens):
        if cfg.required or not cfg.allow_null:
            return StandardisationOutcome(
                value=raw,
                ok=False,
                is_null=True,
                error_code=ErrorCode.MISSING_MANDATORY_FIELD,
                explanation=f"Mandatory field '{cfg.field_name}' is missing or null.",
                recommended_action="Supply a value for this required field.",
            )
        return StandardisationOutcome(
            value=null_output_value,
            ok=True,
            is_null=True,
            changed=(raw != null_output_value),
        )

    target = cfg.target_type
    if target is InferredDataType.IDENTIFIER:
        return standardise_identifier(raw, cfg)
    if target is InferredDataType.DATE:
        return standardise_date(raw, cfg)
    if target is InferredDataType.DATETIME:
        return standardise_datetime(raw, cfg)
    if target is InferredDataType.INTEGER:
        return standardise_integer(raw, cfg)
    if target is InferredDataType.DECIMAL:
        return standardise_decimal(raw, cfg)
    if target is InferredDataType.CURRENCY:
        return standardise_currency(raw, cfg)
    if target is InferredDataType.PERCENTAGE:
        return standardise_percentage(raw, cfg)
    if target is InferredDataType.BOOLEAN:
        return standardise_boolean(raw)
    return standardise_text(raw, cfg)
