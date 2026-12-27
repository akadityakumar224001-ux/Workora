"""Reproducible, coverage-aware quality scoring with critical-error visibility."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from workora_engine.core.status import ExceptionSeverity, QualityStatus
from workora_engine.exceptions.models import DataQualityException, QualityDimension
from workora_engine.validation.models import DimensionScore, QualityScorecard


def compute_quality_scorecard(
    dimension_counts: Mapping[QualityDimension, tuple[int, int, int]],
    exceptions: Sequence[DataQualityException],
    *,
    weights: Mapping[QualityDimension, float],
    min_coverage_checks: int = 1,
    pass_score_threshold: float = 95.0,
    warning_score_threshold: float = 80.0,
) -> QualityScorecard:
    """Compute dimension and weighted overall scores without hiding critical errors.

    Formula:
    - dimension_score = (passed_checks / assessed_checks) * 100.0 when
      assessed_checks >= min_coverage_checks; otherwise None (unassessed).
    - overall_score = sum(score_d * weight_d) / sum(weight_d) over assessed
      dimensions with sufficient coverage ONLY (re-normalised weights returned).
    - Any CRITICAL exception forces quality_status = FAIL regardless of score.
    - Any ERROR or REVIEW_REQUIRED exception forces REVIEW_REQUIRED unless FAIL.
    - Zero assessed checks never produce PASS.
    """
    crit_by_dim: dict[QualityDimension, int] = {}
    has_critical = False
    has_error = False
    has_warning = False
    for exc in exceptions:
        if exc.severity is ExceptionSeverity.CRITICAL:
            has_critical = True
            crit_by_dim[exc.dimension] = crit_by_dim.get(exc.dimension, 0) + 1
        elif exc.severity is ExceptionSeverity.ERROR:
            has_error = True
        elif exc.severity is ExceptionSeverity.WARNING:
            has_warning = True

    dim_scores: list[DimensionScore] = []
    unassessed: list[str] = []
    insufficient: list[str] = []
    weighted_sum = 0.0
    total_active_weight = 0.0
    weights_used: dict[str, float] = {}

    for dim in QualityDimension:
        assessed, passed, failed = dimension_counts.get(dim, (0, 0, 0))
        weight = max(0.0, float(weights.get(dim, 0.0)))
        crit_cnt = crit_by_dim.get(dim, 0)

        if assessed == 0:
            applicable = False
            sufficient = False
            score: float | None = None
            unassessed.append(dim.value)
            note = "No checks assessed for this dimension; excluded from score."
        elif assessed < min_coverage_checks:
            applicable = True
            sufficient = False
            score = None
            insufficient.append(dim.value)
            note = (
                f"Insufficient coverage ({assessed} < min_coverage_checks={min_coverage_checks}); "
                "excluded from overall score."
            )
        else:
            applicable = True
            sufficient = True
            score = (passed / assessed) * 100.0
            note = f"{passed}/{assessed} checks passed."
            if weight > 0.0:
                weighted_sum += score * weight
                total_active_weight += weight
                weights_used[dim.value] = weight

        dim_scores.append(
            DimensionScore(
                dimension=dim,
                applicable=applicable,
                sufficient_coverage=sufficient,
                assessed_checks=assessed,
                passed_checks=passed,
                failed_checks=failed,
                score=score,
                weight=weight,
                critical_failures=crit_cnt,
                notes=note,
            )
        )

    if total_active_weight > 0.0:
        overall: float | None = weighted_sum / total_active_weight
        weights_norm = {k: v / total_active_weight for k, v in weights_used.items()}
    else:
        overall = None
        weights_norm = {}

    if has_critical:
        status = QualityStatus.FAIL
    elif overall is None:
        status = QualityStatus.REVIEW_REQUIRED
    elif has_error or overall < warning_score_threshold:
        status = QualityStatus.REVIEW_REQUIRED
    elif has_warning or overall < pass_score_threshold or insufficient:
        status = QualityStatus.PASS_WITH_WARNINGS
    else:
        status = QualityStatus.PASS

    formula = (
        "dimension_score = (passed / assessed) * 100 when assessed >= min_coverage_checks; "
        "overall_score = sum(dim_score * norm_weight) over sufficiently covered dimensions; "
        "CRITICAL failure always forces FAIL regardless of overall score."
    )
    return QualityScorecard(
        overall_score=overall,
        scoring_formula=formula,
        weights_used=weights_norm,
        dimension_scores=tuple(dim_scores),
        has_critical_errors=has_critical,
        quality_status=status,
        unassessed_dimensions=tuple(unassessed),
        insufficient_coverage_dimensions=tuple(insufficient),
    )
