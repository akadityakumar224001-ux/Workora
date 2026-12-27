"""Exception lifecycle, deterministic IDs, prioritisation, and safe suggestions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import canonical_sha256
from workora_engine.core.status import ExceptionSeverity
from workora_engine.exceptions.models import (
    ALLOWED_EXCEPTION_TRANSITIONS,
    BusinessImpactLevel,
    CorrectionSuggestion,
    DataQualityException,
    ExceptionAuditNote,
    ExceptionCategory,
    ExceptionStatus,
)

_DEFAULT_SEVERITY_WEIGHTS: Final[dict[ExceptionSeverity, int]] = {
    ExceptionSeverity.INFO: 10,
    ExceptionSeverity.WARNING: 30,
    ExceptionSeverity.ERROR: 70,
    ExceptionSeverity.CRITICAL: 100,
}
_IMPACT_BONUS: Final[dict[BusinessImpactLevel, int]] = {
    BusinessImpactLevel.UNSPECIFIED: 0,
    BusinessImpactLevel.LOW: 5,
    BusinessImpactLevel.MEDIUM: 15,
    BusinessImpactLevel.HIGH: 30,
    BusinessImpactLevel.CRITICAL: 50,
}


@dataclass(frozen=True, slots=True)
class PrioritisationConfig:
    """Explainable operator-configured exception prioritisation weights."""

    severity_weights: Mapping[ExceptionSeverity, int] = field(
        default_factory=lambda: dict(_DEFAULT_SEVERITY_WEIGHTS)
    )
    business_impact_by_column: Mapping[str, BusinessImpactLevel] = field(default_factory=dict)
    business_impact_by_category: Mapping[ExceptionCategory, BusinessImpactLevel] = field(
        default_factory=dict
    )
    mandatory_field_bonus: int = 20
    downstream_dependency_bonus: int = 15
    affected_count_bonus_per_10: int = 5
    max_affected_count_bonus: int = 25


def make_exception_id(
    *,
    execution_id: str,
    dataset_id: str,
    source_record_ref: str,
    column: str,
    rule_id: str,
    error_code: ErrorCode,
) -> str:
    """Generate a deterministic exception identifier."""
    digest = canonical_sha256(
        {
            "execution_id": execution_id,
            "dataset_id": dataset_id,
            "source_record_ref": source_record_ref,
            "column": column,
            "rule_id": rule_id,
            "error_code": error_code.value,
        }
    )
    return f"exc_{digest[:16]}"


def make_correction_suggestion(
    *,
    exception_id: str,
    field_name: str,
    original_value: str | None,
    proposed_value: str | None,
    rationale: str,
    requires_human_review: bool = True,
) -> CorrectionSuggestion:
    """Create a non-destructive suggestion (applied is always False until approved)."""
    digest = canonical_sha256(
        {"exception_id": exception_id, "field": field_name, "rationale": rationale}
    )
    return CorrectionSuggestion(
        suggestion_id=f"sug_{digest[:12]}",
        exception_id=exception_id,
        field=field_name,
        original_value=original_value,
        proposed_value=proposed_value,
        rationale=rationale,
        requires_human_review=requires_human_review,
        approved_by=None,
        applied=False,
    )


def transition_exception_status(
    exception: DataQualityException,
    target_status: ExceptionStatus,
    *,
    actor: str,
    reason: str,
) -> DataQualityException:
    """Advance an exception status with strict transition and audit enforcement."""
    if not actor.strip() or not reason.strip():
        raise ProcessingError(
            "Exception status transitions require non-empty actor and reason.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    allowed = ALLOWED_EXCEPTION_TRANSITIONS[exception.status]
    if target_status not in allowed:
        raise ProcessingError(
            f"Illegal exception transition: {exception.status.value} -> {target_status.value}",
            code=ErrorCode.INVALID_STATE_TRANSITION,
        )
    note = ExceptionAuditNote(
        from_status=exception.status,
        to_status=target_status,
        actor=actor.strip(),
        reason=reason.strip(),
    )
    return replace(
        exception,
        status=target_status,
        audit_history=(*exception.audit_history, note),
    )


def prioritise_exceptions(
    exceptions: Sequence[DataQualityException],
    config: PrioritisationConfig | None = None,
    *,
    mandatory_fields: frozenset[str] = frozenset(),
    downstream_fields: frozenset[str] = frozenset(),
) -> tuple[DataQualityException, ...]:
    """Compute explainable priority scores and sort deterministically descending."""
    cfg = config if config is not None else PrioritisationConfig()
    affected_counts: dict[tuple[str, str], int] = {}
    for exc in exceptions:
        key = (exc.rule_id, exc.column)
        affected_counts[key] = affected_counts.get(key, 0) + 1

    scored: list[DataQualityException] = []
    for exc in exceptions:
        score = cfg.severity_weights.get(exc.severity, _DEFAULT_SEVERITY_WEIGHTS[exc.severity])
        reasons: list[str] = [f"severity:{exc.severity.value}(+{score})"]

        col_impact = cfg.business_impact_by_column.get(exc.column, BusinessImpactLevel.UNSPECIFIED)
        if col_impact is not BusinessImpactLevel.UNSPECIFIED:
            bonus = _IMPACT_BONUS[col_impact]
            score += bonus
            reasons.append(f"column_impact:{col_impact.value}(+{bonus})")

        cat_impact = cfg.business_impact_by_category.get(
            exc.category, BusinessImpactLevel.UNSPECIFIED
        )
        if cat_impact is not BusinessImpactLevel.UNSPECIFIED:
            bonus = _IMPACT_BONUS[cat_impact]
            score += bonus
            reasons.append(f"category_impact:{cat_impact.value}(+{bonus})")

        if exc.column in mandatory_fields:
            score += cfg.mandatory_field_bonus
            reasons.append(f"mandatory_field(+{cfg.mandatory_field_bonus})")

        if exc.column in downstream_fields:
            score += cfg.downstream_dependency_bonus
            reasons.append(f"downstream_dependency(+{cfg.downstream_dependency_bonus})")

        group_count = affected_counts.get((exc.rule_id, exc.column), 1)
        count_bonus = min(
            (group_count // 10) * cfg.affected_count_bonus_per_10,
            cfg.max_affected_count_bonus,
        )
        if count_bonus > 0:
            score += count_bonus
            reasons.append(f"affected_records:{group_count}(+{count_bonus})")

        scored.append(
            replace(exc, priority_score=score, priority_reasons=tuple(reasons))
        )

    scored.sort(key=lambda e: (-e.priority_score, e.exception_id))
    return tuple(scored)
