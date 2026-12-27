"""Unit tests for Milestone E7 reproducible quality scoring safeguards."""

from __future__ import annotations

from workora_engine.core.exceptions import ErrorCode
from workora_engine.core.status import ExceptionSeverity, QualityStatus
from workora_engine.exceptions.models import (
    DataQualityException,
    ExceptionCategory,
    QualityDimension,
)
from workora_engine.validation.scoring import compute_quality_scorecard


def _exc(dim: QualityDimension, sev: ExceptionSeverity, eid: str = "e1") -> DataQualityException:
    return DataQualityException(
        exception_id=eid,
        execution_id="exec_1",
        dataset_id="ds",
        source_record_ref="f1#row1",
        source_file="f1",
        source_worksheet="Sheet1",
        original_row_id="1",
        column="c",
        rule_id="r",
        dimension=dim,
        category=ExceptionCategory.INVALID_DATA,
        severity=sev,
        error_code=ErrorCode.INVALID_NUMERIC,
        message="msg",
        expected_condition="cond",
        actual_value_safe=None,
        suggested_action="act",
    )


def test_weighted_scoring_renormalises_over_assessed_dimensions_only() -> None:
    counts = {
        QualityDimension.COMPLETENESS: (10, 9, 1),  # 90%
        QualityDimension.VALIDITY: (10, 10, 0),  # 100%
        # Other 4 dimensions unassessed (0 checks) -> excluded, never treated as 100%!
    }
    weights = {
        QualityDimension.COMPLETENESS: 0.4,
        QualityDimension.VALIDITY: 0.6,
        QualityDimension.CONSISTENCY: 0.5,
    }
    card = compute_quality_scorecard(
        counts,
        [_exc(QualityDimension.COMPLETENESS, ExceptionSeverity.WARNING)],
        weights=weights,
        pass_score_threshold=95.0,
        warning_score_threshold=80.0,
    )
    assert card.overall_score is not None
    assert abs(card.overall_score - 96.0) < 1e-9
    assert abs(card.weights_used["COMPLETENESS"] - 0.4) < 1e-9
    assert abs(card.weights_used["VALIDITY"] - 0.6) < 1e-9
    assert "CONSISTENCY" in card.unassessed_dimensions
    assert "UNIQUENESS" in card.unassessed_dimensions
    # Warning still prevents pure PASS.
    assert card.quality_status is QualityStatus.PASS_WITH_WARNINGS
    by_dim = {d.dimension: d for d in card.dimension_scores}
    assert by_dim[QualityDimension.CONSISTENCY].score is None


def test_critical_failure_always_forces_fail_even_when_score_is_high() -> None:
    counts = {
        QualityDimension.COMPLETENESS: (1000, 999, 1),  # 99.9%
        QualityDimension.VALIDITY: (1000, 1000, 0),  # 100.0%
    }
    weights = {
        QualityDimension.COMPLETENESS: 0.5,
        QualityDimension.VALIDITY: 0.5,
    }
    card = compute_quality_scorecard(
        counts,
        [_exc(QualityDimension.COMPLETENESS, ExceptionSeverity.CRITICAL)],
        weights=weights,
        pass_score_threshold=95.0,
    )
    assert card.overall_score is not None and card.overall_score > 99.0
    assert card.has_critical_errors is True
    assert card.quality_status is QualityStatus.FAIL
    by_dim = {d.dimension: d for d in card.dimension_scores}
    assert by_dim[QualityDimension.COMPLETENESS].critical_failures == 1


def test_insufficient_coverage_and_unassessed_never_pass() -> None:
    empty_card = compute_quality_scorecard({}, [], weights={QualityDimension.COMPLETENESS: 1.0})
    assert empty_card.overall_score is None
    assert empty_card.quality_status is QualityStatus.REVIEW_REQUIRED

    partial_card = compute_quality_scorecard(
        {
            QualityDimension.COMPLETENESS: (10, 10, 0),
            QualityDimension.VALIDITY: (2, 2, 0),
        },
        [],
        weights={
            QualityDimension.COMPLETENESS: 0.5,
            QualityDimension.VALIDITY: 0.5,
        },
        min_coverage_checks=5,
    )
    assert partial_card.overall_score == 100.0
    assert partial_card.insufficient_coverage_dimensions == ("VALIDITY",)
    assert partial_card.quality_status is QualityStatus.PASS_WITH_WARNINGS


def test_scoring_is_deterministic_and_error_requires_review() -> None:
    counts = {QualityDimension.VALIDITY: (20, 19, 1)}
    weights = {QualityDimension.VALIDITY: 1.0}
    excs = [_exc(QualityDimension.VALIDITY, ExceptionSeverity.ERROR)]
    c1 = compute_quality_scorecard(counts, excs, weights=weights)
    c2 = compute_quality_scorecard(counts, excs, weights=weights)
    assert c1.to_dict() == c2.to_dict()
    assert c1.quality_status is QualityStatus.REVIEW_REQUIRED
