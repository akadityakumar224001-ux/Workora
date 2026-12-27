"""Unit tests for deterministic text, date, numeric, currency, and ID standardisation."""

from decimal import Decimal

from workora_engine.core.exceptions import ErrorCode
from workora_engine.schema import InferredDataType
from workora_engine.services.data_processing import (
    FieldStandardisationConfig,
    RoundingMode,
    TextCaseMode,
    sanitize_spreadsheet_cell,
    standardise_boolean,
    standardise_currency,
    standardise_date,
    standardise_datetime,
    standardise_decimal,
    standardise_identifier,
    standardise_integer,
    standardise_percentage,
    standardise_text,
)


def test_text_unicode_whitespace_case_and_no_truncation() -> None:
    cfg = FieldStandardisationConfig(
        field_name="name",
        trim_text=True,
        normalise_whitespace=True,
        case_mode=TextCaseMode.NONE,
        max_length=15,
    )
    out = standardise_text("  Caf\u0065\u0301   Ltd  ", cfg)
    assert out.ok is True
    assert out.value == "Café Ltd"

    too_long = standardise_text("A" * 20, cfg)
    assert too_long.ok is False
    assert too_long.error_code is ErrorCode.UNEXPECTED_DATA_TYPE

    upper_cfg = FieldStandardisationConfig(field_name="code", case_mode=TextCaseMode.UPPER)
    assert standardise_text("abc", upper_cfg).value == "ABC"


def test_dates_ambiguous_explicit_and_timezones() -> None:
    # Ambiguous slash date MUST fail without explicit format!
    no_fmt = FieldStandardisationConfig(field_name="dt", target_type=InferredDataType.DATE)
    ambig = standardise_date("03/04/2026", no_fmt)
    assert ambig.ok is False
    assert ambig.error_code is ErrorCode.TYPE_INFERENCE_AMBIGUOUS

    dmy = FieldStandardisationConfig(
        field_name="dt",
        target_type=InferredDataType.DATE,
        input_date_formats=("%d/%m/%Y",),
    )
    assert standardise_date("03/04/2026", dmy).value == "2026-04-03"

    mdy = FieldStandardisationConfig(
        field_name="dt",
        target_type=InferredDataType.DATE,
        input_date_formats=("%m/%d/%Y",),
    )
    assert standardise_date("03/04/2026", mdy).value == "2026-03-04"

    bad_iso = standardise_date("2026-02-30", no_fmt)
    assert bad_iso.ok is False
    assert bad_iso.error_code is ErrorCode.INVALID_DATE

    dt_cfg = FieldStandardisationConfig(
        field_name="ts",
        target_type=InferredDataType.DATETIME,
        assume_timezone="UTC",
        output_timezone="UTC",
    )
    dt_out = standardise_datetime("2026-04-03T10:30:00", dt_cfg)
    assert dt_out.ok is True
    assert dt_out.value == "2026-04-03T10:30:00+00:00"

    naive_reject = FieldStandardisationConfig(
        field_name="ts",
        target_type=InferredDataType.DATETIME,
        output_timezone="UTC",
    )
    assert standardise_datetime("2026-04-03T10:30:00", naive_reject).ok is False


def test_decimal_precision_no_silent_rounding_currency_and_leading_zeros() -> None:
    eu_cfg = FieldStandardisationConfig(
        field_name="amt",
        target_type=InferredDataType.DECIMAL,
        decimal_separator=",",
        thousands_separator=".",
        decimal_places=2,
        rounding_mode=RoundingMode.NONE,
    )
    assert standardise_decimal("1.234,56", eu_cfg).value == "1234.56"
    assert standardise_decimal("(1.234,56)", eu_cfg).value == "-1234.56"

    # Must NOT silently round financial value!
    unrounded = standardise_decimal("12,345", eu_cfg)
    assert unrounded.ok is False
    assert unrounded.error_code is ErrorCode.INVALID_NUMERIC

    # Exact rounding only when explicitly configured.
    half_up = FieldStandardisationConfig(
        field_name="amt",
        target_type=InferredDataType.DECIMAL,
        decimal_places=2,
        rounding_mode=RoundingMode.HALF_UP,
    )
    assert standardise_decimal("0.105", half_up).value == "0.11"
    # Verify exact decimal addition avoids binary float drift (0.1 + 0.2 == 0.3).
    d1 = Decimal(standardise_decimal("0.10", half_up).value)
    d2 = Decimal(standardise_decimal("0.20", half_up).value)
    assert d1 + d2 == Decimal("0.30")

    # Leading zeros rejected from numeric coercion and preserved as identifier.
    assert standardise_integer("00123", FieldStandardisationConfig("zip")).ok is False
    assert standardise_decimal("00123", FieldStandardisationConfig("zip")).ok is False
    id_out = standardise_identifier(" 00123 ", FieldStandardisationConfig("zip"))
    assert id_out.ok is True and id_out.value == "00123"

    # Currency preserves detected code and flags missing currency without default.
    cur_cfg = FieldStandardisationConfig(field_name="price", target_type=InferredDataType.CURRENCY)
    cur_out = standardise_currency("EUR 1,250.50", cur_cfg)
    assert cur_out.ok is True and cur_out.value == "1250.50"
    assert cur_out.detected_currency == "EUR"
    cur_warn = standardise_currency("100.00", cur_cfg)
    assert cur_warn.ok is True and cur_warn.is_warning is True

    # Percentage and boolean.
    pct_cfg = FieldStandardisationConfig(field_name="rate", target_type=InferredDataType.PERCENTAGE)
    assert standardise_percentage("12.5%", pct_cfg).value == "12.5"
    assert standardise_boolean("YES").value == "true"
    assert standardise_boolean("maybe").ok is False

    # Formula injection sanitisation only mutates non-numeric untrusted text.
    assert sanitize_spreadsheet_cell("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
    assert sanitize_spreadsheet_cell("-42.50", is_numeric=True) == "-42.50"
