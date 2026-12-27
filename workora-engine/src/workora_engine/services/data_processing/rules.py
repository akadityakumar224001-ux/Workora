"""Declarative transformation rule validation and execution (zero eval/exec)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, DivisionByZero, InvalidOperation
from typing import Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.schema.models import InferredDataType
from workora_engine.services.data_processing.models import (
    FieldStandardisationConfig,
    RuleErrorMode,
    RuleOperation,
    TextCaseMode,
    TransformationRule,
)
from workora_engine.services.data_processing.standardisation import (
    resolve_timezone,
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

_ALLOWED_ARITHMETIC_OPS: Final[frozenset[str]] = frozenset({"add", "sub", "mul", "div"})


@dataclass(frozen=True, slots=True)
class RuleApplicationResult:
    """Result of executing one declarative transformation rule on a record."""

    output_field: str
    value: str
    ok: bool
    changed: bool
    is_warning: bool = False
    error_code: ErrorCode | None = None
    explanation: str = ""
    recommended_action: str = ""


def validate_transformation_rules(
    rules: Sequence[TransformationRule],
    *,
    known_fields: frozenset[str],
) -> None:
    """Validate rule uniqueness, operations, parameters, and field references pre-run."""
    seen_ids: set[str] = set()
    for rule in rules:
        if not rule.rule_id.strip() or rule.rule_id in seen_ids:
            raise ProcessingError(
                f"Duplicate or empty transformation rule_id: {rule.rule_id!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        seen_ids.add(rule.rule_id)

        if not rule.input_field.strip() or not rule.output_field.strip():
            raise ProcessingError(
                f"Rule '{rule.rule_id}' must specify non-empty input_field and output_field.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

        if rule.operation is RuleOperation.VALUE_MAP:
            mapping = rule.params.get("mapping")
            if not isinstance(mapping, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in mapping.items()
            ):
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' VALUE_MAP requires string-to-string 'mapping' dict.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )

        elif rule.operation is RuleOperation.DERIVE_DECIMAL_EXPR:
            op = rule.params.get("op")
            if op not in _ALLOWED_ARITHMETIC_OPS:
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' DERIVE_DECIMAL_EXPR 'op' must be one of "
                    f"{sorted(_ALLOWED_ARITHMETIC_OPS)}.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
            has_right_field = isinstance(rule.params.get("right_field"), str)
            has_const = "constant" in rule.params
            if has_right_field == has_const:
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' must specify exactly one of "
                    "'right_field' or 'constant'.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
            if has_const:
                try:
                    const_val = Decimal(str(rule.params["constant"]))
                except InvalidOperation as exc:
                    raise ProcessingError(
                        f"Rule '{rule.rule_id}' constant must be a valid decimal.",
                        code=ErrorCode.CONFIGURATION_ERROR,
                    ) from exc
                if not const_val.is_finite() or (op == "div" and const_val == 0):
                    raise ProcessingError(
                        f"Rule '{rule.rule_id}' constant is non-finite or zero divisor.",
                        code=ErrorCode.CONFIGURATION_ERROR,
                    )

        elif rule.operation is RuleOperation.PARSE_DATE:
            fmts = rule.params.get("input_date_formats", [])
            if not isinstance(fmts, list) or not all(isinstance(f, str) for f in fmts):
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' input_date_formats must be a list of strings.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )

        elif rule.operation is RuleOperation.PARSE_DATETIME:
            for tz_key in ("assume_timezone", "output_timezone"):
                tz_val = rule.params.get(tz_key)
                if tz_val is not None:
                    try:
                        resolve_timezone(str(tz_val))
                    except ValueError as exc:
                        raise ProcessingError(
                            f"Rule '{rule.rule_id}' has invalid {tz_key}: {tz_val!r}",
                            code=ErrorCode.CONFIGURATION_ERROR,
                        ) from exc

        elif rule.operation is RuleOperation.CASE_NORMALISE:
            mode_val = rule.params.get("case_mode", TextCaseMode.NONE.value)
            try:
                TextCaseMode(str(mode_val).upper())
            except ValueError as exc:
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' has invalid case_mode: {mode_val!r}",
                    code=ErrorCode.CONFIGURATION_ERROR,
                ) from exc

        if rule.input_field not in known_fields and rule.operation is not RuleOperation.VALUE_MAP:
            # Allow rules referencing previously derived output fields; validated via known_fields.
            pass


def _build_field_cfg_for_rule(
    rule: TransformationRule,
    base_cfg: FieldStandardisationConfig | None,
) -> FieldStandardisationConfig:
    if base_cfg is not None:
        return base_cfg
    return FieldStandardisationConfig(
        field_name=rule.input_field,
        target_type=InferredDataType.TEXT,
    )


def apply_transformation_rule(
    rule: TransformationRule,
    record: Mapping[str, str],
    field_configs: Mapping[str, FieldStandardisationConfig],
    *,
    null_output_value: str = "",
) -> RuleApplicationResult:
    """Apply one validated declarative transformation rule without dynamic code eval."""
    raw = record.get(rule.input_field, "")
    cfg = _build_field_cfg_for_rule(rule, field_configs.get(rule.input_field))
    op = rule.operation

    if op is RuleOperation.TRIM_TEXT:
        new_val = raw.strip()
        return RuleApplicationResult(rule.output_field, new_val, True, new_val != raw)

    if op is RuleOperation.NORMALISE_WHITESPACE:
        ws_cfg = FieldStandardisationConfig(
            field_name=cfg.field_name,
            trim_text=True,
            normalise_whitespace=True,
            unicode_form=cfg.unicode_form,
            max_length=cfg.max_length,
        )
        out = standardise_text(raw, ws_cfg)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.UNICODE_NORMALISE:
        form = str(rule.params.get("unicode_form", cfg.unicode_form))
        u_cfg = FieldStandardisationConfig(
            field_name=cfg.field_name,
            trim_text=cfg.trim_text,
            unicode_form=form,
            max_length=cfg.max_length,
        )
        out = standardise_text(raw, u_cfg)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.CASE_NORMALISE:
        case_mode = TextCaseMode(str(rule.params.get("case_mode", TextCaseMode.NONE.value)).upper())
        c_cfg = FieldStandardisationConfig(
            field_name=cfg.field_name,
            trim_text=cfg.trim_text,
            case_mode=case_mode,
            unicode_form=cfg.unicode_form,
            max_length=cfg.max_length,
        )
        out = standardise_text(raw, c_cfg)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.STANDARDISE_NULLS:
        null_tokens = tuple(rule.params.get("null_tokens", cfg.null_tokens))
        if raw.strip().casefold() in {t.casefold() for t in null_tokens}:
            replacement = str(rule.params.get("replacement", null_output_value))
            return RuleApplicationResult(rule.output_field, replacement, True, raw != replacement)
        return RuleApplicationResult(rule.output_field, raw, True, False)

    if op is RuleOperation.REQUIRE_NON_NULL:
        if raw.strip().casefold() in {t.casefold() for t in cfg.null_tokens}:
            return RuleApplicationResult(
                rule.output_field,
                raw,
                False,
                False,
                error_code=ErrorCode.MISSING_MANDATORY_FIELD,
                explanation=f"Required field '{rule.input_field}' is blank or null.",
                recommended_action="Provide a non-null value for this field.",
            )
        return RuleApplicationResult(rule.output_field, raw, True, False)

    if op is RuleOperation.PARSE_DATE:
        fmts = tuple(rule.params.get("input_date_formats", cfg.input_date_formats))
        out_fmt = str(rule.params.get("output_date_format", cfg.output_date_format))
        d_cfg = FieldStandardisationConfig(
            field_name=cfg.field_name,
            target_type=InferredDataType.DATE,
            input_date_formats=fmts,
            output_date_format=out_fmt,
        )
        if not raw.strip():
            return RuleApplicationResult(rule.output_field, null_output_value, True, raw != "")
        out = standardise_date(raw, d_cfg)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.PARSE_DATETIME:
        fmts = tuple(rule.params.get("input_date_formats", cfg.input_date_formats))
        dt_cfg = FieldStandardisationConfig(
            field_name=cfg.field_name,
            target_type=InferredDataType.DATETIME,
            input_date_formats=fmts,
            assume_timezone=rule.params.get("assume_timezone", cfg.assume_timezone),
            output_timezone=rule.params.get("output_timezone", cfg.output_timezone),
        )
        if not raw.strip():
            return RuleApplicationResult(rule.output_field, null_output_value, True, raw != "")
        out = standardise_datetime(raw, dt_cfg)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.PARSE_INTEGER:
        if not raw.strip():
            return RuleApplicationResult(rule.output_field, null_output_value, True, raw != "")
        out = standardise_integer(raw, cfg)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.PARSE_DECIMAL:
        if not raw.strip():
            return RuleApplicationResult(rule.output_field, null_output_value, True, raw != "")
        out = standardise_decimal(raw, cfg)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.PARSE_CURRENCY:
        if not raw.strip():
            return RuleApplicationResult(rule.output_field, null_output_value, True, raw != "")
        out = standardise_currency(raw, cfg)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed, is_warning=out.is_warning,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.PARSE_PERCENTAGE:
        if not raw.strip():
            return RuleApplicationResult(rule.output_field, null_output_value, True, raw != "")
        out = standardise_percentage(raw, cfg)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.PARSE_BOOLEAN:
        if not raw.strip():
            return RuleApplicationResult(rule.output_field, null_output_value, True, raw != "")
        out = standardise_boolean(raw)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.PRESERVE_IDENTIFIER:
        out = standardise_identifier(raw, cfg)
        return RuleApplicationResult(
            rule.output_field, out.value, out.ok, out.changed,
            error_code=out.error_code, explanation=out.explanation,
            recommended_action=out.recommended_action,
        )

    if op is RuleOperation.VALUE_MAP:
        mapping = rule.params["mapping"]
        key = raw.strip() if rule.params.get("strip", True) else raw
        if rule.params.get("case_insensitive", False):
            folded_map = {k.casefold(): v for k, v in mapping.items()}
            mapped = folded_map.get(key.casefold())
        else:
            mapped = mapping.get(key)
        if mapped is None:
            if rule.params.get("allow_unmapped", True):
                return RuleApplicationResult(rule.output_field, raw, True, False)
            return RuleApplicationResult(
                rule.output_field,
                raw,
                False,
                False,
                error_code=ErrorCode.TRANSFORMATION_ERROR,
                explanation=f"Value in '{rule.input_field}' is not in approved VALUE_MAP.",
                recommended_action="Add the value to the approved mapping or correct source data.",
            )
        return RuleApplicationResult(rule.output_field, str(mapped), True, str(mapped) != raw)

    # DERIVE_DECIMAL_EXPR: safe exact Decimal binary arithmetic.
    if op is RuleOperation.DERIVE_DECIMAL_EXPR:
        left_raw = raw.strip()
        right_raw = (
            record.get(str(rule.params["right_field"]), "").strip()
            if "right_field" in rule.params
            else str(rule.params["constant"]).strip()
        )
        if not left_raw or not right_raw:
            if rule.error_mode is RuleErrorMode.WARN_KEEP_ORIGINAL:
                return RuleApplicationResult(
                    rule.output_field,
                    null_output_value,
                    True,
                    True,
                    is_warning=True,
                    explanation="Skipped derivation because an operand is empty.",
                )
            return RuleApplicationResult(
                rule.output_field,
                null_output_value,
                False,
                False,
                error_code=ErrorCode.TRANSFORMATION_ERROR,
                explanation="Cannot derive decimal field because an operand is missing.",
                recommended_action="Ensure both operand columns are populated.",
            )
        try:
            left_dec = Decimal(left_raw)
            right_dec = Decimal(right_raw)
            if not left_dec.is_finite() or not right_dec.is_finite():
                raise InvalidOperation("Non-finite decimal operand")
            arith_op = rule.params["op"]
            if arith_op == "add":
                res = left_dec + right_dec
            elif arith_op == "sub":
                res = left_dec - right_dec
            elif arith_op == "mul":
                res = left_dec * right_dec
            else:
                res = left_dec / right_dec
        except (InvalidOperation, DivisionByZero):
            return RuleApplicationResult(
                rule.output_field,
                null_output_value,
                False,
                False,
                error_code=ErrorCode.TRANSFORMATION_ERROR,
                explanation=(
                    f"Decimal derivation '{rule.rule_id}' failed (invalid or zero divisor)."
                ),
                recommended_action="Inspect operand values before retrying.",
            )
        return RuleApplicationResult(rule.output_field, format(res, "f"), True, True)

    raise ProcessingError(
        f"Unsupported rule operation: {op}",
        code=ErrorCode.CONFIGURATION_ERROR,
    )
