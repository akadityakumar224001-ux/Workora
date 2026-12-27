"""Business/data-quality exception models (distinct from `core.exceptions` runtime errors)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode
from workora_engine.core.models import utc_now
from workora_engine.core.status import ExceptionSeverity


class QualityDimension(StrEnum):
    """Configurable data quality assessment dimensions per Milestone E7 §3."""

    COMPLETENESS = "COMPLETENESS"
    VALIDITY = "VALIDITY"
    CONSISTENCY = "CONSISTENCY"
    UNIQUENESS = "UNIQUENESS"
    ACCURACY_INDICATOR = "ACCURACY_INDICATOR"
    INTEGRITY = "INTEGRITY"


class ExceptionCategory(StrEnum):
    """Business exception categories per Milestone E7 §7."""

    MISSING_DATA = "MISSING_DATA"
    INVALID_DATA = "INVALID_DATA"
    FORMAT_ERROR = "FORMAT_ERROR"
    SCHEMA_MISMATCH = "SCHEMA_MISMATCH"
    DUPLICATE_RECORD = "DUPLICATE_RECORD"
    CONFLICTING_RECORD = "CONFLICTING_RECORD"
    RECONCILIATION_FAILURE = "RECONCILIATION_FAILURE"
    BUSINESS_RULE_FAILURE = "BUSINESS_RULE_FAILURE"
    REFERENTIAL_INTEGRITY_FAILURE = "REFERENTIAL_INTEGRITY_FAILURE"
    TRANSFORMATION_FAILURE = "TRANSFORMATION_FAILURE"
    OUTPUT_VALIDATION_FAILURE = "OUTPUT_VALIDATION_FAILURE"


class ExceptionStatus(StrEnum):
    """Exception resolution lifecycle statuses per Milestone E7 §6."""

    OPEN = "OPEN"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    RESOLVED = "RESOLVED"
    WAIVED = "WAIVED"
    REJECTED = "REJECTED"


class BusinessImpactLevel(StrEnum):
    """Operator-configured business impact (never fabricated automatically)."""

    UNSPECIFIED = "UNSPECIFIED"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


ALLOWED_EXCEPTION_TRANSITIONS: Final[dict[ExceptionStatus, frozenset[ExceptionStatus]]] = {
    ExceptionStatus.OPEN: frozenset(
        {
            ExceptionStatus.REVIEW_REQUIRED,
            ExceptionStatus.ACKNOWLEDGED,
            ExceptionStatus.RESOLVED,
            ExceptionStatus.WAIVED,
            ExceptionStatus.REJECTED,
        }
    ),
    ExceptionStatus.REVIEW_REQUIRED: frozenset(
        {
            ExceptionStatus.ACKNOWLEDGED,
            ExceptionStatus.RESOLVED,
            ExceptionStatus.WAIVED,
            ExceptionStatus.REJECTED,
        }
    ),
    ExceptionStatus.ACKNOWLEDGED: frozenset(
        {
            ExceptionStatus.REVIEW_REQUIRED,
            ExceptionStatus.RESOLVED,
            ExceptionStatus.WAIVED,
            ExceptionStatus.REJECTED,
        }
    ),
    ExceptionStatus.RESOLVED: frozenset(),
    ExceptionStatus.WAIVED: frozenset(),
    ExceptionStatus.REJECTED: frozenset(),
}


@dataclass(frozen=True, slots=True)
class CorrectionSuggestion:
    """Non-destructive correction suggestion (never modifies source data automatically)."""

    suggestion_id: str
    exception_id: str
    field: str
    original_value: str | None
    proposed_value: str | None
    rationale: str
    requires_human_review: bool = True
    approved_by: str | None = None
    applied: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "suggestion_id": self.suggestion_id,
            "exception_id": self.exception_id,
            "field": self.field,
            "original_value": self.original_value or "",
            "proposed_value": self.proposed_value or "",
            "rationale": self.rationale,
            "requires_human_review": self.requires_human_review,
            "approved_by": self.approved_by or "",
            "applied": self.applied,
        }


@dataclass(frozen=True, slots=True)
class ExceptionAuditNote:
    """Immutable audit note recorded on exception status transitions."""

    from_status: ExceptionStatus
    to_status: ExceptionStatus
    actor: str
    reason: str
    recorded_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class DataQualityException:
    """Structured business exception record per Milestone E7 §6."""

    exception_id: str
    execution_id: str
    dataset_id: str
    source_record_ref: str
    source_file: str
    source_worksheet: str
    original_row_id: str
    column: str
    rule_id: str
    dimension: QualityDimension
    category: ExceptionCategory
    severity: ExceptionSeverity
    error_code: ErrorCode
    message: str
    expected_condition: str
    actual_value_safe: str | None
    suggested_action: str
    status: ExceptionStatus = ExceptionStatus.OPEN
    priority_score: int = 0
    priority_reasons: tuple[str, ...] = ()
    related_group_id: str | None = None
    correction_suggestion: CorrectionSuggestion | None = None
    audit_history: tuple[ExceptionAuditNote, ...] = ()
    timestamp: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exception_id": self.exception_id,
            "execution_id": self.execution_id,
            "dataset_id": self.dataset_id,
            "source_record_ref": self.source_record_ref,
            "source_file": self.source_file,
            "source_worksheet": self.source_worksheet,
            "original_row_id": self.original_row_id,
            "column": self.column,
            "rule_id": self.rule_id,
            "dimension": self.dimension.value,
            "category": self.category.value,
            "severity": self.severity.value,
            "error_code": self.error_code.value,
            "message": self.message,
            "expected_condition": self.expected_condition,
            "actual_value_safe": self.actual_value_safe or "",
            "suggested_action": self.suggested_action,
            "status": self.status.value,
            "priority_score": self.priority_score,
            "priority_reasons": list(self.priority_reasons),
            "related_group_id": self.related_group_id or "",
            "timestamp": self.timestamp.isoformat(),
        }
