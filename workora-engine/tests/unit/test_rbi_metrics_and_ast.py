"""Unit tests for RBI-4 FormulaAST security, validation rules & dependency graphs."""

from __future__ import annotations

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError, SecurityError
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregationMethod,
    CurrencyPolicyMode,
    FormulaComplexityLimits,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricDependencyRef,
    MetricId,
    MetricTimeSemantics,
    MetricValidationOutcome,
    TimePeriodKind,
    build_dependency_graph,
    build_illustrative_metric_library,
    detect_metric_cycles,
    find_affected_dependents,
    parse_formula,
    validate_metric_definition,
)


def test_formula_ast_valid_operators_and_references() -> None:
    expr = (
        'IF(status == "COMPLETED" AND amount > 0, '
        'COALESCE(METRIC("net_rev", "1.0.0"), 0) / NULLIF(COUNT_DISTINCT(order_id), 0), 0)'
    )
    parsed = parse_formula(expr)
    assert parsed.has_division is True
    assert any(m.metric_name == "net_rev" and m.version == "1.0.0" for m in parsed.metric_refs)
    assert any(f.field_name == "order_id" for f in parsed.field_refs)

    parsed_case = parse_formula("CASE(a > 10, 1, a > 5, 2, 0) + (b % 3) - (-c * 2)")
    assert parsed_case.operator_count >= 6


@pytest.mark.parametrize(
    "unsafe_expr",
    [
        "__import__('os').system('ls')",
        "eval('1+1')",
        "exec('x=1')",
        "a.__class__.__mro__",
        "lambda x: x + 1",
        "SELECT amount FROM sales; DROP TABLE sales",
        "DROP TABLE users",
        "a.b.c",
        "SYSTEM(amount)",
        "SUM(amount) /* comment */",
        "SUM(amount) -- comment",
    ],
)
def test_formula_ast_rejects_unsafe_code_and_sql(unsafe_expr: str) -> None:
    with pytest.raises((SecurityError, DataError, ProcessingError)) as exc:
        parse_formula(unsafe_expr)
    assert exc.value.code in {
        ErrorCode.UNSAFE_EXPRESSION_REJECTED,
        ErrorCode.METRIC_FORMULA_INVALID,
    }


def test_formula_ast_complexity_limits_and_bad_syntax() -> None:
    deep = "(" * 20 + "1" + ")" * 20
    # Parens flatten AST; nest unary negations for real AST depth > 5.
    deep_add = "1" + " + 1" * 10
    with pytest.raises(ProcessingError) as exc1:
        parse_formula(deep_add, limits=FormulaComplexityLimits(max_ast_depth=5))
    assert exc1.value.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED

    with pytest.raises(ProcessingError) as exc2:
        parse_formula("1 + 2", limits=FormulaComplexityLimits(max_formula_length=3))
    assert exc2.value.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED

    with pytest.raises(DataError) as exc3:
        parse_formula("SUM(a, b)")
    assert exc3.value.code is ErrorCode.METRIC_FORMULA_INVALID

    assert parse_formula(deep).depth == 1


def test_validation_guards_additivity_currency_time_and_cycles() -> None:
    # Cannot SUM a NON_ADDITIVE ratio!
    bad_sum = MetricDefinition(
        metric_id=MetricId.generate(),
        name="bad_margin_sum",
        display_name="Bad Margin",
        description="Invalid",
        business_definition="Attempted sum of ratio",
        category=MetricCategory.FINANCIAL,
        formula_expression="SUM(margin_pct)",
        formula_version="1.0.0",
        input_bindings=(),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.NON_ADDITIVE,
        calculation_grain="period",
    )
    r_bad = validate_metric_definition(bad_sum)
    assert r_bad.outcome is MetricValidationOutcome.INVALID
    assert r_bad.is_approvable is False

    # Missing FX source for CONVERT_VIA_FX_SOURCE blocked!
    bad_fx = MetricDefinition(
        metric_id=MetricId.generate(),
        name="fx_rev",
        display_name="FX Rev",
        description="Missing FX",
        business_definition="Converted revenue",
        category=MetricCategory.FINANCIAL,
        formula_expression="SUM(amount)",
        formula_version="1.0.0",
        input_bindings=(),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="transaction",
        currency_semantics=MetricCurrencySemantics(mode=CurrencyPolicyMode.CONVERT_VIA_FX_SOURCE),
        time_semantics=MetricTimeSemantics(period_kind=TimePeriodKind.FINANCIAL_MONTH),
    )
    r_fx = validate_metric_definition(bad_fx)
    assert any(i.error_code is ErrorCode.FX_RATE_MISSING for i in r_fx.issues)
    assert any(i.field_or_component == "time_semantics.date_field" for i in r_fx.issues)

    # Circular dependency A -> B -> A detected!
    m_a = MetricDefinition(
        metric_id=MetricId.generate(),
        name="m_a",
        display_name="A",
        description="A",
        business_definition="A depends on B",
        category=MetricCategory.CUSTOM,
        formula_expression='METRIC("m_b", "1.0.0")',
        formula_version="1.0.0",
        input_bindings=(),
        aggregation_method=AggregationMethod.DERIVED_METRIC,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="period",
        dependencies=(MetricDependencyRef("m_b", "1.0.0"),),
    )
    m_b = MetricDefinition(
        metric_id=MetricId.generate(),
        name="m_b",
        display_name="B",
        description="B",
        business_definition="B depends on A",
        category=MetricCategory.CUSTOM,
        formula_expression='METRIC("m_a", "1.0.0")',
        formula_version="1.0.0",
        input_bindings=(),
        aggregation_method=AggregationMethod.DERIVED_METRIC,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="period",
        dependencies=(MetricDependencyRef("m_a", "1.0.0"),),
    )
    g = build_dependency_graph([m_a, m_b])
    assert detect_metric_cycles(g)
    rep_cyc = validate_metric_definition(m_a, available_metrics=[m_b])
    assert any(i.error_code is ErrorCode.METRIC_CYCLE_DETECTED for i in rep_cyc.issues)
    assert find_affected_dependents("m_a", "1.0.0", [m_a, m_b]) == ("m_b@1.0.0",)


def test_illustrative_metric_library_all_draft_and_parseable() -> None:
    lib = build_illustrative_metric_library()
    assert len(lib) == 26
    for m in lib:
        assert m.is_illustrative_template is True
        assert m.status.value == "DRAFT"
        rep = validate_metric_definition(m, available_metrics=lib)
        assert rep.is_approvable is True, f"{m.name}: {[i.message for i in rep.issues]}"
