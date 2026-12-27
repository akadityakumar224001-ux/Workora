"""Unit tests for declarative transformation rules (zero eval/exec)."""

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.services.data_processing import (
    RuleOperation,
    TransformationRule,
    apply_transformation_rule,
    validate_transformation_rules,
)


def test_value_map_and_decimal_derivation_rules() -> None:
    rules = [
        TransformationRule(
            rule_id="norm_region",
            input_field="region",
            output_field="region",
            operation=RuleOperation.VALUE_MAP,
            params={"mapping": {"N": "North", "S": "South"}, "case_insensitive": True},
        ),
        TransformationRule(
            rule_id="calc_gross",
            input_field="net_amount",
            output_field="gross_amount",
            operation=RuleOperation.DERIVE_DECIMAL_EXPR,
            params={"op": "add", "right_field": "tax_amount"},
        ),
    ]
    validate_transformation_rules(
        rules, known_fields=frozenset({"region", "net_amount", "tax_amount"})
    )

    r1 = apply_transformation_rule(rules[0], {"region": " n "}, {})
    assert r1.ok is True and r1.value == "North" and r1.changed is True

    r2 = apply_transformation_rule(
        rules[1], {"net_amount": "100.10", "tax_amount": "10.20"}, {}
    )
    assert r2.ok is True and r2.value == "110.30"

    div_rule = TransformationRule(
        rule_id="div_test",
        input_field="a",
        output_field="c",
        operation=RuleOperation.DERIVE_DECIMAL_EXPR,
        params={"op": "div", "right_field": "b"},
    )
    div_zero = apply_transformation_rule(div_rule, {"a": "10", "b": "0"}, {})
    assert div_zero.ok is False and div_zero.error_code is ErrorCode.TRANSFORMATION_ERROR


def test_invalid_rules_fail_pre_execution_validation() -> None:
    dup = [
        TransformationRule("r1", "a", "a", RuleOperation.TRIM_TEXT),
        TransformationRule("r1", "b", "b", RuleOperation.TRIM_TEXT),
    ]
    with pytest.raises(ProcessingError):
        validate_transformation_rules(dup, known_fields=frozenset({"a", "b"}))

    zero_div = [
        TransformationRule(
            "r_zero",
            "a",
            "b",
            RuleOperation.DERIVE_DECIMAL_EXPR,
            params={"op": "div", "constant": "0"},
        )
    ]
    with pytest.raises(ProcessingError):
        validate_transformation_rules(zero_div, known_fields=frozenset({"a"}))
