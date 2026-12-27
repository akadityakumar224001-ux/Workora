"""Configurable quality rule validation, custom validator registry, and evaluation."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.exceptions.models import ExceptionCategory
from workora_engine.validation.models import QualityRule, RuleType

CustomValidatorFn = Callable[[Mapping[str, str], QualityRule], tuple[bool, str, str]]

_NULL_TOKENS: Final[frozenset[str]] = frozenset({"", "null", "n/a", "na", "none", "nil"})
_CROSS_FIELD_OPS: Final[frozenset[str]] = frozenset({"eq", "ne", "lt", "le", "gt", "ge"})
_VALID_DATA_TYPES: Final[frozenset[str]] = frozenset(
    {"INTEGER", "DECIMAL", "DATE", "BOOLEAN", "CURRENCY", "PERCENTAGE", "IDENTIFIER", "TEXT"}
)
_ISO_CURRENCIES: Final[frozenset[str]] = frozenset(
    {"USD", "EUR", "GBP", "INR", "JPY", "CNY", "CAD", "AUD", "CHF", "SGD", "AED"}
)
_BOOL_TOKENS: Final[frozenset[str]] = frozenset({"true", "false", "yes", "no", "y", "n"})
_MAX_REGEX_LEN: Final[int] = 256


class CustomValidatorRegistry:
    """Code-only registry for internally developed business validators (no config eval)."""

    def __init__(self) -> None:
        self._validators: dict[str, CustomValidatorFn] = {}

    def register(self, name: str, fn: CustomValidatorFn) -> None:
        if not name.strip() or name in self._validators:
            raise ProcessingError(
                f"Invalid or duplicate custom validator name: {name!r}",
                code=ErrorCode.INVALID_QUALITY_RULE,
            )
        self._validators[name] = fn

    def get(self, name: str) -> CustomValidatorFn | None:
        return self._validators.get(name)


@dataclass(frozen=True, slots=True)
class RuleEvalOutcome:
    """Result of evaluating one QualityRule against one record."""

    passed: bool
    skipped: bool = False
    error_code: ErrorCode = ErrorCode.UNEXPECTED_DATA_TYPE
    category: ExceptionCategory = ExceptionCategory.BUSINESS_RULE_FAILURE
    message: str = ""
    expected_condition: str = ""
    suggested_action: str = ""
    proposed_value: str | None = None


def _compare_ordered_dec(op: str, lhs: Decimal, rhs: Decimal) -> bool:
    return (
        (op == "eq" and lhs == rhs)
        or (op == "ne" and lhs != rhs)
        or (op == "lt" and lhs < rhs)
        or (op == "le" and lhs <= rhs)
        or (op == "gt" and lhs > rhs)
        or (op == "ge" and lhs >= rhs)
    )


def _compare_ordered_date(op: str, lhs: date, rhs: date) -> bool:
    return (
        (op == "eq" and lhs == rhs)
        or (op == "ne" and lhs != rhs)
        or (op == "lt" and lhs < rhs)
        or (op == "le" and lhs <= rhs)
        or (op == "gt" and lhs > rhs)
        or (op == "ge" and lhs >= rhs)
    )


def _compare_ordered_str(op: str, lhs: str, rhs: str) -> bool:
    return (
        (op == "eq" and lhs == rhs)
        or (op == "ne" and lhs != rhs)
        or (op == "lt" and lhs < rhs)
        or (op == "le" and lhs <= rhs)
        or (op == "gt" and lhs > rhs)
        or (op == "ge" and lhs >= rhs)
    )


def _is_null(value: str) -> bool:
    return value.strip().casefold() in _NULL_TOKENS


def _parse_dec(raw: str) -> Decimal | None:
    text = raw.strip().replace(",", "")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _parse_date(raw: str) -> date | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def validate_quality_rules(
    rules: Sequence[QualityRule],
    *,
    validator_registry: CustomValidatorRegistry | None = None,
) -> dict[str, re.Pattern[str]]:
    """Validate all rule definitions pre-run; return compiled regex cache."""
    seen_ids: set[str] = set()
    compiled_regex: dict[str, re.Pattern[str]] = {}

    for rule in rules:
        if not rule.rule_id.strip() or rule.rule_id in seen_ids:
            raise ProcessingError(
                f"Duplicate or empty quality rule_id: {rule.rule_id!r}",
                code=ErrorCode.INVALID_QUALITY_RULE,
            )
        seen_ids.add(rule.rule_id)

        if not rule.target_columns and rule.rule_type is not RuleType.CUSTOM_BUSINESS_RULE:
            raise ProcessingError(
                f"Quality rule '{rule.rule_id}' must specify at least one target column.",
                code=ErrorCode.INVALID_QUALITY_RULE,
            )

        rt = rule.rule_type
        if rt is RuleType.REGEX:
            pattern = rule.params.get("pattern")
            if not isinstance(pattern, str) or not pattern or len(pattern) > _MAX_REGEX_LEN:
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' requires regex pattern <= {_MAX_REGEX_LEN} chars.",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                )
            try:
                compiled_regex[rule.rule_id] = re.compile(pattern)
            except re.error as exc:
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' has invalid regex: {exc}",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                ) from exc

        elif rt is RuleType.DATA_TYPE:
            dtype = str(rule.params.get("expected_type", "")).upper()
            if dtype not in _VALID_DATA_TYPES:
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' invalid expected_type '{dtype}'.",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                )

        elif rt is RuleType.NUMERIC_RANGE:
            if "min" not in rule.params and "max" not in rule.params:
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' NUMERIC_RANGE requires 'min' and/or 'max'.",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                )
            for bound in ("min", "max"):
                if bound in rule.params and _parse_dec(str(rule.params[bound])) is None:
                    raise ProcessingError(
                        f"Rule '{rule.rule_id}' invalid numeric bound '{bound}'.",
                        code=ErrorCode.INVALID_QUALITY_RULE,
                    )

        elif rt is RuleType.DATE_RANGE:
            if "min" not in rule.params and "max" not in rule.params:
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' DATE_RANGE requires 'min' and/or 'max'.",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                )
            for bound in ("min", "max"):
                if bound in rule.params and _parse_date(str(rule.params[bound])) is None:
                    raise ProcessingError(
                        f"Rule '{rule.rule_id}' invalid ISO date bound '{bound}'.",
                        code=ErrorCode.INVALID_QUALITY_RULE,
                    )

        elif rt is RuleType.ALLOWED_VALUES:
            vals = rule.params.get("values")
            if not isinstance(vals, list) or not vals:
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' ALLOWED_VALUES requires non-empty 'values' list.",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                )

        elif rt is RuleType.CROSS_FIELD_VALIDATION:
            op = rule.params.get("op")
            if op not in _CROSS_FIELD_OPS or len(rule.target_columns) != 2:
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' CROSS_FIELD_VALIDATION requires 2 columns and "
                    f"op in {sorted(_CROSS_FIELD_OPS)}.",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                )

        elif rt is RuleType.CONDITIONAL_REQUIRED:
            when_field = rule.condition.get("field")
            if not isinstance(when_field, str) or not when_field.strip():
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' CONDITIONAL_REQUIRED requires condition.field.",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                )

        elif rt is RuleType.REFERENTIAL_INTEGRITY:
            if not isinstance(rule.params.get("reference_dataset"), str) or not isinstance(
                rule.params.get("reference_column"), str
            ):
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' REFERENTIAL_INTEGRITY requires "
                    "'reference_dataset' and 'reference_column'.",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                )

        elif rt is RuleType.CUSTOM_BUSINESS_RULE:
            v_name = rule.params.get("validator_name")
            if not isinstance(v_name, str) or not v_name.strip():
                raise ProcessingError(
                    f"Rule '{rule.rule_id}' CUSTOM_BUSINESS_RULE requires 'validator_name'.",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                )
            if rule.enabled and (
                validator_registry is None or validator_registry.get(v_name) is None
            ):
                raise ProcessingError(
                    f"Custom validator '{v_name}' is not registered in CustomValidatorRegistry.",
                    code=ErrorCode.INVALID_QUALITY_RULE,
                )

    return compiled_regex


def condition_matches(record: Mapping[str, str], condition: Mapping[str, Any]) -> bool:
    """Evaluate a simple declarative condition dict (zero eval)."""
    if not condition:
        return True
    field_name = condition.get("field")
    if not isinstance(field_name, str):
        return True
    val = record.get(field_name, "").strip()
    if "not_null" in condition and condition["not_null"]:
        return not _is_null(val)
    if "equals" in condition:
        return val.casefold() == str(condition["equals"]).strip().casefold()
    if "in" in condition and isinstance(condition["in"], list):
        return val.casefold() in {str(x).strip().casefold() for x in condition["in"]}
    return True


def evaluate_rule_on_record(
    rule: QualityRule,
    record: Mapping[str, str],
    *,
    compiled_regex: Mapping[str, re.Pattern[str]],
    seen_unique: dict[str, set[tuple[str, ...]]],
    reference_index: Mapping[tuple[str, str], frozenset[str]],
    validator_registry: CustomValidatorRegistry | None,
) -> RuleEvalOutcome:
    """Evaluate one declarative QualityRule against one record without mutating source data."""
    if not condition_matches(record, rule.condition):
        return RuleEvalOutcome(passed=True, skipped=True)

    rt = rule.rule_type
    cols = rule.target_columns
    primary_col = cols[0] if cols else ""
    raw = record.get(primary_col, "") if primary_col else ""

    if rt is RuleType.NOT_NULL:
        if _is_null(raw):
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.MISSING_MANDATORY_FIELD,
                category=ExceptionCategory.MISSING_DATA,
                message=f"Required field '{primary_col}' is missing or null.",
                expected_condition="Non-null value",
                suggested_action=rule.suggested_action or "Populate the missing mandatory value.",
            )
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.NOT_EMPTY:
        if raw.strip() == "":
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.MISSING_MANDATORY_FIELD,
                category=ExceptionCategory.MISSING_DATA,
                message=f"Field '{primary_col}' is empty or whitespace only.",
                expected_condition="Non-empty string",
                suggested_action=rule.suggested_action or "Populate a non-empty value.",
            )
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.CONDITIONAL_REQUIRED:
        if _is_null(raw):
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.MISSING_MANDATORY_FIELD,
                category=ExceptionCategory.MISSING_DATA,
                message=f"Conditionally required field '{primary_col}' is missing.",
                expected_condition=f"Required when {dict(rule.condition)}",
                suggested_action=(
                    rule.suggested_action or "Supply the conditional required value."
                ),
            )
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.UNIQUE:
        key = tuple(record.get(c, "").strip().casefold() for c in cols)
        if all(p == "" for p in key):
            return RuleEvalOutcome(passed=True, skipped=True)
        bucket = seen_unique.setdefault(rule.rule_id, set())
        if key in bucket:
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.CONFLICTING_RECORDS,
                category=ExceptionCategory.DUPLICATE_RECORD,
                message=f"Duplicate value detected for unique field(s): {', '.join(cols)}.",
                expected_condition="Unique value across dataset",
                suggested_action=rule.suggested_action or "Review duplicate candidate records.",
            )
        bucket.add(key)
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.REGEX:
        if _is_null(raw):
            return RuleEvalOutcome(passed=True, skipped=True)
        pat = compiled_regex[rule.rule_id]
        if pat.fullmatch(raw.strip()) is None:
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.UNEXPECTED_DATA_TYPE,
                category=ExceptionCategory.FORMAT_ERROR,
                message=f"Field '{primary_col}' does not match required format pattern.",
                expected_condition=f"Matches regex {pat.pattern}",
                suggested_action=rule.suggested_action or "Correct the field format.",
            )
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.DATA_TYPE:
        if _is_null(raw):
            return RuleEvalOutcome(passed=True, skipped=True)
        dtype = str(rule.params["expected_type"]).upper()
        text = raw.strip()
        ok = True
        err = ErrorCode.UNEXPECTED_DATA_TYPE
        if dtype == "INTEGER":
            d = _parse_dec(text)
            ok = d is not None and d == d.to_integral_value()
            err = ErrorCode.INVALID_NUMERIC
        elif dtype == "DECIMAL":
            ok = _parse_dec(text) is not None
            err = ErrorCode.INVALID_NUMERIC
        elif dtype == "DATE":
            ok = _parse_date(text) is not None
            err = ErrorCode.INVALID_DATE
        elif dtype == "BOOLEAN":
            ok = text.casefold() in _BOOL_TOKENS
        elif dtype == "CURRENCY":
            ok = text.upper() in _ISO_CURRENCIES
            err = ErrorCode.CURRENCY_MISMATCH
        elif dtype == "PERCENTAGE":
            ok = text.endswith("%") and _parse_dec(text[:-1]) is not None
            err = ErrorCode.INVALID_NUMERIC
        elif dtype == "IDENTIFIER":
            ok = text != "" and " " not in text
            err = ErrorCode.INVALID_IDENTIFIER
        if not ok:
            return RuleEvalOutcome(
                passed=False,
                error_code=err,
                category=ExceptionCategory.INVALID_DATA,
                message=f"Field '{primary_col}' is not a valid {dtype}.",
                expected_condition=f"Valid {dtype}",
                suggested_action=rule.suggested_action or f"Correct value to valid {dtype}.",
            )
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.NUMERIC_RANGE:
        if _is_null(raw):
            return RuleEvalOutcome(passed=True, skipped=True)
        val = _parse_dec(raw)
        if val is None:
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.INVALID_NUMERIC,
                category=ExceptionCategory.INVALID_DATA,
                message=f"Field '{primary_col}' is not a valid numeric value for range check.",
                expected_condition=(
                    f"Numeric in [{rule.params.get('min')}, {rule.params.get('max')}]"
                ),
                suggested_action="Correct the numeric representation.",
            )
        min_b = _parse_dec(str(rule.params["min"])) if "min" in rule.params else None
        max_b = _parse_dec(str(rule.params["max"])) if "max" in rule.params else None
        if (min_b is not None and val < min_b) or (max_b is not None and val > max_b):
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.INVALID_NUMERIC,
                category=ExceptionCategory.BUSINESS_RULE_FAILURE,
                message=f"Field '{primary_col}' is outside allowed numeric range.",
                expected_condition=f"[{rule.params.get('min')}, {rule.params.get('max')}]",
                suggested_action=rule.suggested_action or "Verify out-of-range value.",
            )
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.DATE_RANGE:
        if _is_null(raw):
            return RuleEvalOutcome(passed=True, skipped=True)
        dt = _parse_date(raw)
        if dt is None:
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.INVALID_DATE,
                category=ExceptionCategory.INVALID_DATA,
                message=f"Field '{primary_col}' is not a valid ISO date.",
                expected_condition=(
                    f"ISO date in [{rule.params.get('min')}, {rule.params.get('max')}]"
                ),
                suggested_action="Standardise date format to YYYY-MM-DD.",
            )
        min_d = _parse_date(str(rule.params["min"])) if "min" in rule.params else None
        max_d = _parse_date(str(rule.params["max"])) if "max" in rule.params else None
        if (min_d is not None and dt < min_d) or (max_d is not None and dt > max_d):
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.INVALID_DATE,
                category=ExceptionCategory.BUSINESS_RULE_FAILURE,
                message=f"Field '{primary_col}' is outside allowed date range.",
                expected_condition=f"[{rule.params.get('min')}, {rule.params.get('max')}]",
                suggested_action=rule.suggested_action or "Confirm unexpected date value.",
            )
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.ALLOWED_VALUES:
        if _is_null(raw):
            return RuleEvalOutcome(passed=True, skipped=True)
        case_sens = bool(rule.params.get("case_sensitive", False))
        allowed_raw = [str(v) for v in rule.params["values"]]
        candidate = raw.strip() if case_sens else raw.strip().casefold()
        allowed_set = set(allowed_raw) if case_sens else {v.strip().casefold() for v in allowed_raw}
        if candidate not in allowed_set:
            # Suggest casing fix only when exact case-insensitive match exists!
            proposed = next(
                (v for v in allowed_raw if v.strip().casefold() == raw.strip().casefold()),
                None,
            )
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.UNEXPECTED_DATA_TYPE,
                category=ExceptionCategory.INVALID_DATA,
                message=f"Field '{primary_col}' contains a disallowed category value.",
                expected_condition=f"One of {allowed_raw[:10]}",
                suggested_action=rule.suggested_action or "Confirm unexpected category value.",
                proposed_value=proposed,
            )
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.CROSS_FIELD_VALIDATION:
        c1, c2 = cols[0], cols[1]
        v1, v2 = record.get(c1, "").strip(), record.get(c2, "").strip()
        if _is_null(v1) or _is_null(v2):
            return RuleEvalOutcome(passed=True, skipped=True)
        op = str(rule.params["op"])
        cmp_mode = str(rule.params.get("compare_as", "AUTO")).upper()
        if cmp_mode in {"DECIMAL", "AUTO"}:
            d1 = _parse_dec(v1)
            d2 = _parse_dec(v2)
        else:
            d1 = None
            d2 = None
        if d1 is not None and d2 is not None:
            ok = _compare_ordered_dec(op, d1, d2)
        else:
            if cmp_mode in {"DATE", "AUTO"}:
                dt1 = _parse_date(v1)
                dt2 = _parse_date(v2)
            else:
                dt1 = None
                dt2 = None
            if dt1 is not None and dt2 is not None:
                ok = _compare_ordered_date(op, dt1, dt2)
            else:
                ok = _compare_ordered_str(op, v1, v2)
        if not ok:
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.CONFLICTING_RECORDS,
                category=ExceptionCategory.BUSINESS_RULE_FAILURE,
                message=f"Cross-field check failed: '{c1}' {op} '{c2}'.",
                expected_condition=f"{c1} {op} {c2}",
                suggested_action=rule.suggested_action or "Review conflicting related fields.",
            )
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.REFERENTIAL_INTEGRITY:
        if _is_null(raw):
            return RuleEvalOutcome(passed=True, skipped=True)
        ref_key = (str(rule.params["reference_dataset"]), str(rule.params["reference_column"]))
        ref_vals = reference_index.get(ref_key)
        if ref_vals is None:
            raise ProcessingError(
                f"Reference dataset '{ref_key[0]}.{ref_key[1]}' was not supplied.",
                code=ErrorCode.INVALID_QUALITY_RULE,
            )
        if raw.strip().casefold() not in ref_vals:
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.REFERENTIAL_INTEGRITY_FAILURE,
                category=ExceptionCategory.REFERENTIAL_INTEGRITY_FAILURE,
                message=f"Field '{primary_col}' has no match in '{ref_key[0]}.{ref_key[1]}'.",
                expected_condition=f"Exists in {ref_key[0]}.{ref_key[1]}",
                suggested_action=(
                    rule.suggested_action or "Verify reference ID or update reference table."
                ),
            )
        return RuleEvalOutcome(passed=True)

    if rt is RuleType.CUSTOM_BUSINESS_RULE:
        v_name = str(rule.params["validator_name"])
        fn = validator_registry.get(v_name) if validator_registry is not None else None
        if fn is None:
            raise ProcessingError(
                f"Custom validator '{v_name}' is not registered.",
                code=ErrorCode.INVALID_QUALITY_RULE,
            )
        passed, msg, action = fn(record, rule)
        if not passed:
            return RuleEvalOutcome(
                passed=False,
                error_code=ErrorCode.UNEXPECTED_DATA_TYPE,
                category=ExceptionCategory.BUSINESS_RULE_FAILURE,
                message=msg,
                expected_condition=f"Custom validator '{v_name}' passes",
                suggested_action=action or rule.suggested_action or "Review custom rule failure.",
            )
        return RuleEvalOutcome(passed=True)

    raise ProcessingError(
        f"Unsupported quality rule type: {rt}",
        code=ErrorCode.INVALID_QUALITY_RULE,
    )
