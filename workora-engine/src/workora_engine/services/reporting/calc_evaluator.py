"""Pure exact-Decimal AST evaluator & predicate-pushdown filter engine for RBI-5.

Executes validated RBI-4 `FormulaNode` ASTs strictly without eval(), exec(),
compile(), Python code execution, or unrestricted SQL.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    ROUND_UP,
    Decimal,
    InvalidOperation,
    localcontext,
)
from typing import Any, Final

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError
from workora_engine.schema.models import DEFAULT_NULL_TOKENS
from workora_engine.schema.type_inference import is_null_token
from workora_engine.services.data_processing.models import RoundingMode
from workora_engine.services.reporting.calc_models import ValueStatus
from workora_engine.services.reporting.formula_ast import (
    BinaryOpNode,
    FieldRefNode,
    FormulaNode,
    FunctionCallNode,
    LiteralNode,
    MetricRefNode,
    UnaryOpNode,
)
from workora_engine.services.reporting.metric_models import (
    CurrencyPolicyMode,
    FilterOperator,
    LogicalCombinator,
    MetricDefinition,
    MetricFilterCondition,
    MetricFilterGroup,
    NullHandlingPolicy,
    ZeroDenominatorPolicy,
)

_ROUNDING_MAP: Final[dict[RoundingMode, str]] = {
    RoundingMode.HALF_UP: ROUND_HALF_UP,
    RoundingMode.HALF_EVEN: ROUND_HALF_EVEN,
    RoundingMode.DOWN: ROUND_DOWN,
    RoundingMode.UP: ROUND_UP,
}


@dataclass(slots=True)
class EvalCounters:
    null_count: int = 0
    invalid_count: int = 0
    zero_denom_hit: bool = False
    warnings: list[str] = field(default_factory=list)


def round_for_presentation(
    value: Decimal | None,
    *,
    scale: int,
    mode: RoundingMode,
) -> str | None:
    if value is None:
        return None
    if mode is RoundingMode.NONE:
        return format(value, "f")
    q = Decimal(1) if scale == 0 else Decimal("1." + "0" * scale)
    rm = _ROUNDING_MAP.get(mode, ROUND_HALF_UP)
    return format(value.quantize(q, rounding=rm), "f")


def _to_decimal(
    raw: Any,
    *,
    null_policy: NullHandlingPolicy,
    counters: EvalCounters,
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
) -> Decimal | None:
    if raw is None:
        counters.null_count += 1
        return _apply_null_policy(null_policy, "missing value")
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, bool):
        return Decimal(1) if raw else Decimal(0)
    if isinstance(raw, int):
        return Decimal(raw)
    text = str(raw).strip()
    if not text or is_null_token(text, null_tokens):
        counters.null_count += 1
        return _apply_null_policy(null_policy, f"null token {text!r}")
    cleaned = text.replace(",", "")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        counters.invalid_count += 1
        return None
    if not dec.is_finite():
        counters.invalid_count += 1
        return None
    return dec


def _apply_null_policy(policy: NullHandlingPolicy, detail: str) -> Decimal | None:
    if policy is NullHandlingPolicy.TREAT_AS_ZERO:
        return Decimal(0)
    if policy is NullHandlingPolicy.ERROR:
        raise DataError(
            f"Null value encountered under ERROR policy ({detail}).",
            code=ErrorCode.MISSING_MANDATORY_FIELD,
        )
    return None


def _eval_condition(cond: MetricFilterCondition, row: Mapping[str, Any]) -> bool:
    raw = row.get(cond.field_name)
    is_missing = raw is None or (isinstance(raw, str) and not raw.strip())
    op = cond.operator
    if op is FilterOperator.IS_NULL:
        return is_missing
    if op is FilterOperator.IS_NOT_NULL:
        return not is_missing
    if is_missing:
        return False

    if op in {FilterOperator.IN, FilterOperator.NOT_IN}:
        vals = cond.value if isinstance(cond.value, (list, tuple, set, frozenset)) else [cond.value]
        s_raw = str(raw).strip()
        match = any(s_raw == str(v).strip() for v in vals)
        return match if op is FilterOperator.IN else not match

    if op is FilterOperator.EQUAL:
        return str(raw).strip() == str(cond.value).strip()
    if op is FilterOperator.NOT_EQUAL:
        return str(raw).strip() != str(cond.value).strip()

    # Numeric comparisons use exact Decimal where possible.
    try:
        lv = Decimal(str(raw).replace(",", "").strip())
        rv = Decimal(str(cond.value).replace(",", "").strip())
        if op is FilterOperator.GREATER_THAN:
            return lv > rv
        if op is FilterOperator.LESS_THAN:
            return lv < rv
        if op is FilterOperator.GREATER_OR_EQUAL:
            return lv >= rv
        if op is FilterOperator.LESS_OR_EQUAL:
            return lv <= rv
    except InvalidOperation:
        ls = str(raw).strip()
        rs = str(cond.value).strip()
        if op is FilterOperator.GREATER_THAN:
            return ls > rs
        if op is FilterOperator.LESS_THAN:
            return ls < rs
        if op is FilterOperator.GREATER_OR_EQUAL:
            return ls >= rs
        return ls <= rs


def evaluate_filter_group(group: MetricFilterGroup, row: Mapping[str, Any]) -> bool:
    """Evaluate nested declarative MetricFilterGroup against one row."""
    results = [
        (
            evaluate_filter_group(item, row)
            if isinstance(item, MetricFilterGroup)
            else _eval_condition(item, row)
        )
        for item in group.items
    ]
    if not results:
        return True
    if group.combinator is LogicalCombinator.AND:
        return all(results)
    if group.combinator is LogicalCombinator.OR:
        return any(results)
    return not any(results)


def _eval_cmp(op: str, left: Any, right: Any) -> bool:
    if left is None or right is None:
        return False
    if isinstance(left, Decimal) or isinstance(right, Decimal):
        try:
            ld = left if isinstance(left, Decimal) else Decimal(str(left))
            rd = right if isinstance(right, Decimal) else Decimal(str(right))
            if op == "EQUAL":
                return ld == rd
            if op == "NOT_EQUAL":
                return ld != rd
            if op == "GREATER_THAN":
                return ld > rd
            if op == "LESS_THAN":
                return ld < rd
            if op == "GREATER_OR_EQUAL":
                return ld >= rd
            if op == "LESS_OR_EQUAL":
                return ld <= rd
        except InvalidOperation:
            return False
    ls = str(left).strip()
    rs = str(right).strip()
    if op == "EQUAL":
        return ls == rs
    if op == "NOT_EQUAL":
        return ls != rs
    if op == "GREATER_THAN":
        return ls > rs
    if op == "LESS_THAN":
        return ls < rs
    if op == "GREATER_OR_EQUAL":
        return ls >= rs
    if op == "LESS_OR_EQUAL":
        return ls <= rs
    return False


def _handle_zero_denom(policy: ZeroDenominatorPolicy, counters: EvalCounters) -> Decimal | None:
    counters.zero_denom_hit = True
    if policy is ZeroDenominatorPolicy.TREAT_AS_ZERO:
        counters.warnings.append("Zero denominator treated as zero per approved policy.")
        return Decimal(0)
    if policy is ZeroDenominatorPolicy.ERROR:
        raise DataError(
            "Division by zero encountered under ERROR policy.",
            code=ErrorCode.METRIC_ZERO_DENOMINATOR,
            customer_message="Calculation failed because the denominator is zero.",
        )
    if policy is ZeroDenominatorPolicy.REVIEW_REQUIRED:
        counters.warnings.append("Division by zero flagged REVIEW_REQUIRED.")
        return None
    counters.warnings.append("Division by zero returned undefined/null.")
    return None


def _eval_agg(
    func_name: str,
    arg_node: FormulaNode,
    rows: Sequence[Mapping[str, Any]],
    *,
    metric_def: MetricDefinition,
    dep_values: Mapping[str, Decimal | None],
    counters: EvalCounters,
) -> Decimal | None:
    null_pol = metric_def.null_policy
    if func_name == "COUNT":
        cnt = 0
        for row in rows:
            val = _eval_node(
                arg_node,
                rows,
                row=row,
                metric_def=metric_def,
                dep_values=dep_values,
                counters=counters,
            )
            if val is not None and not (isinstance(val, str) and not val.strip()):
                cnt += 1
        return Decimal(cnt)

    if func_name == "COUNT_DISTINCT":
        distinct_vals: set[str] = set()
        for row in rows:
            val = _eval_node(
                arg_node,
                rows,
                row=row,
                metric_def=metric_def,
                dep_values=dep_values,
                counters=counters,
            )
            if val is not None:
                s = str(val).strip()
                if s and not is_null_token(s):
                    distinct_vals.add(s)
        return Decimal(len(distinct_vals))

    # Numeric aggregations (SUM, AVG, MIN, MAX) use exact Decimal.
    nums: list[Decimal] = []
    for row in rows:
        raw = _eval_node(
            arg_node,
            rows,
            row=row,
            metric_def=metric_def,
            dep_values=dep_values,
            counters=counters,
        )
        prev_nulls = counters.null_count
        dec = _to_decimal(raw, null_policy=null_pol, counters=counters)
        if null_pol is NullHandlingPolicy.PROPAGATE_NULL and counters.null_count > prev_nulls:
            return None
        if dec is not None:
            nums.append(dec)

    if not nums:
        return None
    if func_name == "SUM":
        total = Decimal(0)
        for n in nums:
            total += n
        return total
    if func_name == "MIN":
        return min(nums)
    if func_name == "MAX":
        return max(nums)
    if func_name == "AVG":
        total = Decimal(0)
        for n in nums:
            total += n
        return total / Decimal(len(nums))
    raise ProcessingError(
        f"Unsupported aggregation function '{func_name}'.",
        code=ErrorCode.CONFIGURATION_ERROR,
    )


def _eval_node(
    node: FormulaNode,
    rows: Sequence[Mapping[str, Any]],
    *,
    row: Mapping[str, Any] | None,
    metric_def: MetricDefinition,
    dep_values: Mapping[str, Decimal | None],
    counters: EvalCounters,
) -> Any:
    if isinstance(node, LiteralNode):
        if node.value_type == "DECIMAL":
            return Decimal(node.raw)
        if node.value_type == "STRING":
            return node.raw
        if node.value_type == "BOOL":
            return node.raw == "TRUE"
        return None

    if isinstance(node, MetricRefNode):
        key = f"{node.metric_name}@{node.version}" if node.version else None
        if key is not None and key in dep_values:
            return dep_values[key]
        # Fallback match by metric name prefix if version omitted in formula.
        for dk, dv in dep_values.items():
            if dk.split("@", 1)[0] == node.metric_name:
                return dv
        return None

    if isinstance(node, FieldRefNode):
        if row is None:
            return None
        return row.get(node.field_name)

    if isinstance(node, UnaryOpNode):
        val = _eval_node(
            node.operand,
            rows,
            row=row,
            metric_def=metric_def,
            dep_values=dep_values,
            counters=counters,
        )
        if node.operator == "NOT":
            return not bool(val)
        if val is None:
            return None
        dec = _to_decimal(val, null_policy=metric_def.null_policy, counters=counters)
        return -dec if dec is not None else None

    if isinstance(node, BinaryOpNode):
        op = node.operator
        lv = _eval_node(
            node.left,
            rows,
            row=row,
            metric_def=metric_def,
            dep_values=dep_values,
            counters=counters,
        )
        rv = _eval_node(
            node.right,
            rows,
            row=row,
            metric_def=metric_def,
            dep_values=dep_values,
            counters=counters,
        )
        if op == "AND":
            return bool(lv) and bool(rv)
        if op == "OR":
            return bool(lv) or bool(rv)
        if op in {
            "EQUAL",
            "NOT_EQUAL",
            "GREATER_THAN",
            "LESS_THAN",
            "GREATER_OR_EQUAL",
            "LESS_OR_EQUAL",
        }:
            return _eval_cmp(op, lv, rv)

        ld = _to_decimal(lv, null_policy=metric_def.null_policy, counters=counters)
        rd = _to_decimal(rv, null_policy=metric_def.null_policy, counters=counters)
        if ld is None or rd is None:
            return None
        if op == "ADD":
            return ld + rd
        if op == "SUBTRACT":
            return ld - rd
        if op == "MULTIPLY":
            return ld * rd
        if op == "DIVIDE":
            if rd == 0:
                return _handle_zero_denom(metric_def.zero_denominator_policy, counters)
            return ld / rd
        if op == "MODULO":
            if rd == 0:
                return _handle_zero_denom(metric_def.zero_denominator_policy, counters)
            return ld % rd
        raise ProcessingError(f"Unsupported binary op '{op}'.", code=ErrorCode.CONFIGURATION_ERROR)

    if isinstance(node, FunctionCallNode):
        fname = node.name
        if fname in {"SUM", "COUNT", "COUNT_DISTINCT", "MIN", "MAX", "AVG"}:
            return _eval_agg(
                fname,
                node.args[0],
                rows,
                metric_def=metric_def,
                dep_values=dep_values,
                counters=counters,
            )
        if fname == "IF":
            cond_v = _eval_node(
                node.args[0],
                rows,
                row=row,
                metric_def=metric_def,
                dep_values=dep_values,
                counters=counters,
            )
            branch = node.args[1] if bool(cond_v) else node.args[2]
            return _eval_node(
                branch,
                rows,
                row=row,
                metric_def=metric_def,
                dep_values=dep_values,
                counters=counters,
            )
        if fname == "COALESCE":
            for arg in node.args:
                av = _eval_node(
                    arg,
                    rows,
                    row=row,
                    metric_def=metric_def,
                    dep_values=dep_values,
                    counters=counters,
                )
                if av is not None and not (isinstance(av, str) and not av.strip()):
                    return av
            return None
        if fname == "NULLIF":
            a0 = _eval_node(
                node.args[0],
                rows,
                row=row,
                metric_def=metric_def,
                dep_values=dep_values,
                counters=counters,
            )
            a1 = _eval_node(
                node.args[1],
                rows,
                row=row,
                metric_def=metric_def,
                dep_values=dep_values,
                counters=counters,
            )
            return None if a0 == a1 else a0
        if fname == "CASE":
            idx = 0
            while idx + 1 < len(node.args):
                cv = _eval_node(
                    node.args[idx],
                    rows,
                    row=row,
                    metric_def=metric_def,
                    dep_values=dep_values,
                    counters=counters,
                )
                if bool(cv):
                    return _eval_node(
                        node.args[idx + 1],
                        rows,
                        row=row,
                        metric_def=metric_def,
                        dep_values=dep_values,
                        counters=counters,
                    )
                idx += 2
            return _eval_node(
                node.args[-1],
                rows,
                row=row,
                metric_def=metric_def,
                dep_values=dep_values,
                counters=counters,
            )
    raise ProcessingError("Unsupported AST node.", code=ErrorCode.CONFIGURATION_ERROR)


def apply_currency_policy(
    rows: Sequence[Mapping[str, Any]],
    *,
    metric_def: MetricDefinition,
    currency_column: str | None,
    reporting_currency: str | None,
    fx_rates: Mapping[tuple[str, str], Decimal],
) -> tuple[list[dict[str, Any]], str | None]:
    """Validate single currency or convert monetary fields via approved FX mapping."""
    cur_sem = metric_def.currency_semantics
    mode = cur_sem.mode
    if mode is CurrencyPolicyMode.UNITLESS:
        return [dict(r) for r in rows], None

    if currency_column is None:
        return [dict(r) for r in rows], reporting_currency or cur_sem.source_currency

    observed_currencies = {
        str(r.get(currency_column, "")).strip().upper()
        for r in rows
        if r.get(currency_column) is not None and str(r.get(currency_column)).strip()
    }
    if mode is CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED:
        expected = cur_sem.source_currency
        if observed_currencies and observed_currencies != {expected}:
            raise DataError(
                f"Mixed/unexpected currencies {sorted(observed_currencies)}; expected {expected}.",
                code=ErrorCode.CURRENCY_MISMATCH,
                customer_message="Multiple or unexpected currencies detected.",
            )
        return [dict(r) for r in rows], expected

    if mode is CurrencyPolicyMode.CONVERT_VIA_FX_SOURCE:
        target_cur = (reporting_currency or cur_sem.reporting_currency or "").upper()
        if not target_cur:
            raise DataError(
                "Target reporting_currency missing for FX conversion.",
                code=ErrorCode.FX_RATE_MISSING,
            )
        measure_fields = {b.field_name for b in metric_def.input_bindings if b.role == "MEASURE"}
        converted: list[dict[str, Any]] = []
        for r in rows:
            src_cur = str(r.get(currency_column, "")).strip().upper()
            out_r = dict(r)
            if src_cur and src_cur != target_cur:
                rate = fx_rates.get((src_cur, target_cur))
                if rate is None:
                    raise DataError(
                        f"Missing FX rate for ({src_cur}, {target_cur}).",
                        code=ErrorCode.FX_RATE_MISSING,
                        customer_message=f"Exchange rate for {src_cur} -> {target_cur} is missing.",
                    )
                for mf in measure_fields:
                    if mf in out_r and out_r[mf] is not None and str(out_r[mf]).strip():
                        try:
                            dec = Decimal(str(out_r[mf]).replace(",", "").strip())
                            out_r[mf] = dec * rate
                        except InvalidOperation:
                            pass
            converted.append(out_r)
        return converted, target_cur

    # SOURCE_CURRENCY or PER_CURRENCY_GROUP: refuse silent multi-currency blending!
    if len(observed_currencies) > 1:
        raise DataError(
            f"Refusing to silently combine multiple currencies: {sorted(observed_currencies)}.",
            code=ErrorCode.CURRENCY_MISMATCH,
            customer_message="Cannot blend multiple currencies without conversion.",
        )
    fallback_cur = next(iter(observed_currencies), None) or cur_sem.source_currency
    return [dict(r) for r in rows], fallback_cur


def evaluate_metric_on_rows(
    root_ast: FormulaNode,
    rows: Sequence[Mapping[str, Any]],
    *,
    metric_def: MetricDefinition,
    dep_values: Mapping[str, Decimal | None],
) -> tuple[Decimal | None, ValueStatus, EvalCounters]:
    """Evaluate one metric AST in exact Decimal context without intermediate rounding."""
    counters = EvalCounters()
    with localcontext() as ctx:
        ctx.prec = metric_def.precision.intermediate_precision
        raw_out = _eval_node(
            root_ast,
            rows,
            row=None,
            metric_def=metric_def,
            dep_values=dep_values,
            counters=counters,
        )
    if counters.zero_denom_hit and raw_out is None:
        return None, ValueStatus.UNDEFINED_ZERO_DENOM, counters
    if raw_out is None:
        status = (
            ValueStatus.INVALID_VALUE
            if counters.invalid_count > 0 and counters.null_count == 0
            else ValueStatus.NULL_MISSING
        )
        return None, status, counters
    dec_val = raw_out if isinstance(raw_out, Decimal) else Decimal(str(raw_out))
    status = ValueStatus.ACTUAL_ZERO if dec_val == 0 else ValueStatus.VALID
    return dec_val, status, counters
