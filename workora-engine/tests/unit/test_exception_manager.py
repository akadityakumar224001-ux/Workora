"""Unit tests for Milestone E7 exception lifecycle, IDs, prioritisation, and suggestions."""

from __future__ import annotations

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.status import ExceptionSeverity
from workora_engine.exceptions import (
    BusinessImpactLevel,
    DataQualityException,
    ExceptionCategory,
    ExceptionStatus,
    PrioritisationConfig,
    QualityDimension,
    make_correction_suggestion,
    make_exception_id,
    prioritise_exceptions,
    transition_exception_status,
)


def _sample_exc(
    *,
    eid: str = "exc_1",
    column: str = "net_amount",
    category: ExceptionCategory = ExceptionCategory.INVALID_DATA,
    severity: ExceptionSeverity = ExceptionSeverity.WARNING,
    rule_id: str = "r1",
    status: ExceptionStatus = ExceptionStatus.OPEN,
) -> DataQualityException:
    return DataQualityException(
        exception_id=eid,
        execution_id="exec_1",
        dataset_id="invoices",
        source_record_ref="f1#row1",
        source_file="f1",
        source_worksheet="Sheet1",
        original_row_id="1",
        column=column,
        rule_id=rule_id,
        dimension=QualityDimension.VALIDITY,
        category=category,
        severity=severity,
        error_code=ErrorCode.INVALID_NUMERIC,
        message="Invalid number",
        expected_condition=">= 0",
        actual_value_safe=None,
        suggested_action="Review source value",
        status=status,
    )


def test_deterministic_exception_id_and_non_destructive_suggestion() -> None:
    id1 = make_exception_id(
        execution_id="exec_1",
        dataset_id="ds",
        source_record_ref="f1#row2",
        column="amount",
        rule_id="r1",
        error_code=ErrorCode.INVALID_NUMERIC,
    )
    id2 = make_exception_id(
        execution_id="exec_1",
        dataset_id="ds",
        source_record_ref="f1#row2",
        column="amount",
        rule_id="r1",
        error_code=ErrorCode.INVALID_NUMERIC,
    )
    id3 = make_exception_id(
        execution_id="exec_1",
        dataset_id="ds",
        source_record_ref="f1#row3",
        column="amount",
        rule_id="r1",
        error_code=ErrorCode.INVALID_NUMERIC,
    )
    assert id1 == id2
    assert id1 != id3
    assert id1.startswith("exc_")

    sug = make_correction_suggestion(
        exception_id=id1,
        field_name="currency",
        original_value="usd",
        proposed_value="USD",
        rationale="Case normalisation only",
    )
    assert sug.applied is False
    assert sug.requires_human_review is True
    assert sug.approved_by is None
    assert sug.original_value == "usd"
    assert sug.proposed_value == "USD"


def test_exception_status_transitions_and_audit_trail() -> None:
    exc = _sample_exc(status=ExceptionStatus.OPEN)
    with pytest.raises(ProcessingError) as exc_info:
        transition_exception_status(exc, ExceptionStatus.ACKNOWLEDGED, actor="", reason="ok")
    assert exc_info.value.code is ErrorCode.CONFIGURATION_ERROR

    ack = transition_exception_status(
        exc, ExceptionStatus.ACKNOWLEDGED, actor="ops_lead", reason="Assigned for review"
    )
    assert ack.status is ExceptionStatus.ACKNOWLEDGED
    assert len(ack.audit_history) == 1
    assert ack.audit_history[0].from_status is ExceptionStatus.OPEN
    assert ack.audit_history[0].to_status is ExceptionStatus.ACKNOWLEDGED

    resolved = transition_exception_status(
        ack, ExceptionStatus.RESOLVED, actor="ops_lead", reason="Corrected upstream"
    )
    assert resolved.status is ExceptionStatus.RESOLVED
    assert len(resolved.audit_history) == 2

    # Terminal statuses cannot be reopened.
    with pytest.raises(ProcessingError) as exc_info:
        transition_exception_status(
            resolved, ExceptionStatus.OPEN, actor="ops_lead", reason="Oops"
        )
    assert exc_info.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_prioritisation_explains_operator_factors_and_caps_count_bonus() -> None:
    cfg = PrioritisationConfig(
        business_impact_by_column={"net_amount": BusinessImpactLevel.HIGH},
        business_impact_by_category={
            ExceptionCategory.CONFLICTING_RECORD: BusinessImpactLevel.MEDIUM
        },
        mandatory_field_bonus=20,
        downstream_dependency_bonus=15,
        affected_count_bonus_per_10=5,
        max_affected_count_bonus=10,
    )
    # 12 similar high-impact exceptions + 1 low-impact info exception.
    excs = [
        _sample_exc(
            eid=f"e_{i:02d}",
            column="net_amount",
            category=ExceptionCategory.CONFLICTING_RECORD,
            severity=ExceptionSeverity.ERROR,
            rule_id="r_amt",
        )
        for i in range(12)
    ]
    excs.append(
        _sample_exc(
            eid="e_info",
            column="notes",
            category=ExceptionCategory.FORMAT_ERROR,
            severity=ExceptionSeverity.INFO,
            rule_id="r_notes",
        )
    )
    ranked = prioritise_exceptions(
        excs,
        cfg,
        mandatory_fields=frozenset({"net_amount"}),
        downstream_fields=frozenset({"net_amount"}),
    )
    # 70 (ERROR) + 30 (HIGH) + 15 (MEDIUM) + 20 (mandatory) + 15 (downstream) + 5 (12//10*5) = 155
    assert ranked[0].priority_score == 155
    assert ranked[-1].exception_id == "e_info"
    assert ranked[-1].priority_score == 10
    assert any("column_impact:HIGH(+30)" in r for r in ranked[0].priority_reasons)
    assert any("affected_records:12(+5)" in r for r in ranked[0].priority_reasons)

    # Confirm cap at 10 when 100 matching exceptions exist.
    many = [_sample_exc(eid=f"m_{i:03d}", column="x", rule_id="r_many") for i in range(100)]
    ranked_many = prioritise_exceptions(many, cfg)
    assert ranked_many[0].priority_score == 40  # 30 (WARNING) + 10 (cap)
