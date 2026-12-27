"""Unit tests for all 12 Milestone E7 declarative quality rule types and config validation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.status import ExceptionSeverity
from workora_engine.exceptions.models import ExceptionCategory, QualityDimension
from workora_engine.services.data_processing.dedup_models import SourceRecord
from workora_engine.validation import (
    CustomValidatorRegistry,
    QualityAssessmentConfig,
    QualityRule,
    RuleType,
    assess_data_quality,
    load_quality_config,
    validate_quality_rules,
)
from workora_engine.validation.rules import evaluate_rule_on_record

_ROOT = Path(__file__).resolve().parents[2]


def _rec(rid: str, **values: str) -> SourceRecord:
    return SourceRecord(
        record_id=rid,
        source_dataset_id="invoices",
        source_file_id="file_1",
        source_worksheet="Sheet1",
        source_row_number=1,
        values=dict(values),
    )


def test_all_twelve_rule_types_and_non_mutation() -> None:
    registry = CustomValidatorRegistry()

    def _even_code(row: Mapping[str, str], _rule: QualityRule) -> tuple[bool, str, str]:
        raw = row.get("code", "")
        if raw.isdigit() and int(raw) % 2 == 0:
            return True, "", ""
        return False, "Code must be even digits.", "Fix code parity."

    registry.register("even_code", _even_code)

    rules = (
        QualityRule(
            rule_id="r_not_null",
            name="Customer ID Required",
            description="No nulls",
            target_dataset="*",
            target_columns=("customer_id",),
            rule_type=RuleType.NOT_NULL,
            dimension=QualityDimension.COMPLETENESS,
        ),
        QualityRule(
            rule_id="r_not_empty",
            name="Name Not Empty",
            description="No blanks",
            target_dataset="*",
            target_columns=("name",),
            rule_type=RuleType.NOT_EMPTY,
            dimension=QualityDimension.COMPLETENESS,
        ),
        QualityRule(
            rule_id="r_unique",
            name="Unique Invoice",
            description="No dup invoice ids",
            target_dataset="*",
            target_columns=("inv_id",),
            rule_type=RuleType.UNIQUE,
            dimension=QualityDimension.UNIQUENESS,
        ),
        QualityRule(
            rule_id="r_regex",
            name="Invoice Format",
            description="INV-###",
            target_dataset="*",
            target_columns=("inv_id",),
            rule_type=RuleType.REGEX,
            dimension=QualityDimension.VALIDITY,
            params={"pattern": r"INV-\d{3}"},
        ),
        QualityRule(
            rule_id="r_dtype",
            name="Amount Decimal",
            description="Decimal amount",
            target_dataset="*",
            target_columns=("amount",),
            rule_type=RuleType.DATA_TYPE,
            dimension=QualityDimension.VALIDITY,
            params={"expected_type": "DECIMAL"},
        ),
        QualityRule(
            rule_id="r_date_range",
            name="Date Bounds",
            description="2026 only",
            target_dataset="*",
            target_columns=("inv_date",),
            rule_type=RuleType.DATE_RANGE,
            dimension=QualityDimension.VALIDITY,
            params={"min": "2026-01-01", "max": "2026-12-31"},
        ),
        QualityRule(
            rule_id="r_num_range",
            name="Amount Bounds",
            description="Non-negative",
            target_dataset="*",
            target_columns=("amount",),
            rule_type=RuleType.NUMERIC_RANGE,
            dimension=QualityDimension.VALIDITY,
            params={"min": "0", "max": "1000"},
        ),
        QualityRule(
            rule_id="r_allowed",
            name="Currency Allowed",
            description="ISO list",
            target_dataset="*",
            target_columns=("currency",),
            rule_type=RuleType.ALLOWED_VALUES,
            dimension=QualityDimension.CONSISTENCY,
            params={"values": ["USD", "EUR"], "case_sensitive": True},
        ),
        QualityRule(
            rule_id="r_cross_dec",
            name="Gross >= Net",
            description="Decimal cross-field",
            target_dataset="*",
            target_columns=("gross", "net"),
            rule_type=RuleType.CROSS_FIELD_VALIDATION,
            dimension=QualityDimension.CONSISTENCY,
            params={"op": "ge", "compare_as": "DECIMAL"},
        ),
        QualityRule(
            rule_id="r_cond_req",
            name="Reason Required on Void",
            description="Conditional",
            target_dataset="*",
            target_columns=("void_reason",),
            rule_type=RuleType.CONDITIONAL_REQUIRED,
            dimension=QualityDimension.COMPLETENESS,
            condition={"field": "status", "equals": "VOID"},
        ),
        QualityRule(
            rule_id="r_ref",
            name="Customer Ref Exists",
            description="Referential check",
            target_dataset="*",
            target_columns=("customer_id",),
            rule_type=RuleType.REFERENTIAL_INTEGRITY,
            dimension=QualityDimension.INTEGRITY,
            params={"reference_dataset": "customers", "reference_column": "id"},
        ),
        QualityRule(
            rule_id="r_custom",
            name="Even Code",
            description="Registered validator",
            target_dataset="*",
            target_columns=("code",),
            rule_type=RuleType.CUSTOM_BUSINESS_RULE,
            dimension=QualityDimension.ACCURACY_INDICATOR,
            params={"validator_name": "even_code"},
        ),
        QualityRule(
            rule_id="r_disabled",
            name="Disabled Rule",
            description="Should never run",
            target_dataset="*",
            target_columns=("customer_id",),
            rule_type=RuleType.REGEX,
            dimension=QualityDimension.VALIDITY,
            params={"pattern": r"IMPOSSIBLE"},
            enabled=False,
        ),
    )
    compiled = validate_quality_rules(rules, validator_registry=registry)
    seen: dict[str, set[tuple[str, ...]]] = {}
    ref_idx = {("customers", "id"): frozenset({"001"})}

    good_vals = {
        "customer_id": "001",
        "name": "Acme",
        "inv_id": "INV-001",
        "amount": "125.50",
        "inv_date": "2026-06-15",
        "currency": "USD",
        "gross": "150.00",
        "net": "125.50",
        "status": "OPEN",
        "void_reason": "",
        "code": "24",
    }
    good_snapshot = dict(good_vals)
    for rule in rules[:-1]:
        out = evaluate_rule_on_record(
            rule,
            good_vals,
            compiled_regex=compiled,
            seen_unique=seen,
            reference_index=ref_idx,
            validator_registry=registry,
        )
        assert out.passed is True, rule.rule_id
    assert good_vals == good_snapshot

    bad_vals = {
        "customer_id": "999",
        "name": "   ",
        "inv_id": "INV-001",  # duplicate of seen!
        "amount": "-5.00",
        "inv_date": "2025-12-31",
        "currency": "usd",  # case-only mismatch -> suggests "USD"
        "gross": "10.00",
        "net": "20.00",
        "status": "VOID",
        "void_reason": "NULL",
        "code": "13",
    }
    report = assess_data_quality(
        (_rec("r1", **good_vals), _rec("r2", **bad_vals)),
        QualityAssessmentConfig(rules=rules, expose_actual_values=True),
        reference_datasets={"customers": [{"id": "001"}]},
        validator_registry=registry,
    )
    failed_rules = {e.rule_id for e in report.exceptions}
    assert {
        "r_not_empty",
        "r_unique",
        "r_date_range",
        "r_num_range",
        "r_allowed",
        "r_cross_dec",
        "r_cond_req",
        "r_ref",
        "r_custom",
    } == failed_rules
    assert "r_disabled" not in failed_rules

    allowed_exc = next(e for e in report.exceptions if e.rule_id == "r_allowed")
    assert allowed_exc.correction_suggestion is not None
    assert allowed_exc.correction_suggestion.proposed_value == "USD"
    assert allowed_exc.correction_suggestion.applied is False
    ref_exc = next(e for e in report.exceptions if e.rule_id == "r_ref")
    assert ref_exc.category is ExceptionCategory.REFERENTIAL_INTEGRITY_FAILURE
    assert ref_exc.error_code is ErrorCode.REFERENTIAL_INTEGRITY_FAILURE
    assert report.rule_stats[-1].status == "DISABLED"


def test_cross_field_date_and_string_modes_and_leading_zeros() -> None:
    rules = (
        QualityRule(
            rule_id="dt_order",
            name="Start <= End",
            description="Date order",
            target_dataset="*",
            target_columns=("start_dt", "end_dt"),
            rule_type=RuleType.CROSS_FIELD_VALIDATION,
            dimension=QualityDimension.CONSISTENCY,
            params={"op": "le", "compare_as": "DATE"},
        ),
        QualityRule(
            rule_id="id_type",
            name="Identifier format",
            description="No spaces",
            target_dataset="*",
            target_columns=("cust_id",),
            rule_type=RuleType.DATA_TYPE,
            dimension=QualityDimension.VALIDITY,
            params={"expected_type": "IDENTIFIER"},
        ),
        QualityRule(
            rule_id="str_ne",
            name="Different codes",
            description="String ne",
            target_dataset="*",
            target_columns=("a", "b"),
            rule_type=RuleType.CROSS_FIELD_VALIDATION,
            dimension=QualityDimension.CONSISTENCY,
            params={"op": "ne", "compare_as": "STRING"},
        ),
    )
    recs = (
        _rec("1", start_dt="2026-01-10", end_dt="2026-01-05", cust_id="00123", a="X", b="X"),
        _rec("2", start_dt="2026-01-01", end_dt="2026-01-02", cust_id="bad id", a="X", b="Y"),
    )
    rep = assess_data_quality(recs, QualityAssessmentConfig(rules=rules))
    assert {(e.rule_id, e.original_row_id) for e in rep.exceptions} == {
        ("dt_order", "1"),
        ("str_ne", "1"),
        ("id_type", "1"),
    }


@pytest.mark.parametrize(
    "bad_rule",
    [
        QualityRule("", "Bad", "", "*", ("a",), RuleType.NOT_NULL, QualityDimension.COMPLETENESS),
        QualityRule(
            "bad_rx", "Rx", "", "*", ("a",), RuleType.REGEX, QualityDimension.VALIDITY,
            params={"pattern": "[unclosed"},
        ),
        QualityRule(
            "bad_num", "Num", "", "*", ("a",), RuleType.NUMERIC_RANGE, QualityDimension.VALIDITY,
            params={"min": "not-a-num"},
        ),
        QualityRule(
            "bad_dt", "Dt", "", "*", ("a",), RuleType.DATE_RANGE, QualityDimension.VALIDITY,
            params={"max": "03/04/2026"},
        ),
        QualityRule(
            "bad_custom", "Cust", "", "*", ("a",),
            RuleType.CUSTOM_BUSINESS_RULE, QualityDimension.VALIDITY,
            params={"validator_name": "missing_fn"},
        ),
        QualityRule(
            "bad_cross", "Cross", "", "*", ("a",),
            RuleType.CROSS_FIELD_VALIDATION, QualityDimension.CONSISTENCY,
            params={"op": "eq"},
        ),
        QualityRule(
            "bad_ref", "Ref", "", "*", ("a",),
            RuleType.REFERENTIAL_INTEGRITY, QualityDimension.INTEGRITY,
            params={},
        ),
    ],
)
def test_invalid_rules_fail_pre_validation(bad_rule: QualityRule) -> None:
    with pytest.raises(ProcessingError) as exc_info:
        validate_quality_rules((bad_rule,))
    assert exc_info.value.code is ErrorCode.INVALID_QUALITY_RULE


def test_load_quality_config_example_and_rejects_bad_configs(tmp_path: Path) -> None:
    cfg = load_quality_config(_ROOT / "config" / "quality_rules.example.json")
    assert len(cfg.rules) == 4
    assert cfg.expose_actual_values is False
    assert cfg.config_fingerprint() == cfg.config_fingerprint()

    unknown_key = tmp_path / "bad_unknown.json"
    unknown_key.write_text(json.dumps({"exec_code": "import os"}), encoding="utf-8")
    with pytest.raises(ProcessingError) as exc_info:
        load_quality_config(unknown_key)
    assert exc_info.value.code is ErrorCode.CONFIGURATION_ERROR

    parquet_cfg = tmp_path / "parquet.json"
    parquet_cfg.write_text(json.dumps({"output_formats": ["PARQUET"]}), encoding="utf-8")
    with pytest.raises(ProcessingError) as exc_info:
        load_quality_config(parquet_cfg)
    assert exc_info.value.code is ErrorCode.CONFIGURATION_ERROR

    bad_bool = tmp_path / "bad_bool.json"
    bad_bool.write_text(
        json.dumps({"expose_actual_values": "false"}),
        encoding="utf-8",
    )
    with pytest.raises(ProcessingError):
        load_quality_config(bad_bool)

    dup_id = tmp_path / "dup.json"
    dup_id.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "rule_id": "dup",
                        "target_columns": ["a"],
                        "rule_type": "NOT_NULL",
                        "dimension": "COMPLETENESS",
                    },
                    {
                        "rule_id": "dup",
                        "target_columns": ["b"],
                        "rule_type": "NOT_NULL",
                        "dimension": "COMPLETENESS",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ProcessingError) as exc_info:
        load_quality_config(dup_id)
    assert exc_info.value.code is ErrorCode.INVALID_QUALITY_RULE

    # Verify duplicate custom validator registration fails loudly.
    reg = CustomValidatorRegistry()
    fn = lambda _r, _q: (True, "", "")  # noqa: E731
    reg.register("v1", fn)
    with pytest.raises(ProcessingError) as exc_info:
        reg.register("v1", fn)
    assert exc_info.value.code is ErrorCode.INVALID_QUALITY_RULE

    # Verify DATA_TYPE rejects invalid currency and percentage.
    bad_types = (
        QualityRule(
            "cur", "Cur", "", "*", ("c",), RuleType.DATA_TYPE,
            QualityDimension.VALIDITY, severity=ExceptionSeverity.ERROR,
            params={"expected_type": "CURRENCY"},
        ),
        QualityRule(
            "pct", "Pct", "", "*", ("p",), RuleType.DATA_TYPE,
            QualityDimension.VALIDITY, severity=ExceptionSeverity.WARNING,
            params={"expected_type": "PERCENTAGE"},
        ),
    )
    rep = assess_data_quality(
        (_rec("1", c="ZZZ", p="12"),),
        QualityAssessmentConfig(rules=bad_types),
    )
    assert {e.rule_id for e in rep.exceptions} == {"cur", "pct"}
