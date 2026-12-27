"""Immutable domain models, RBAC matrix, and state machine for DEX-7 (`dex7.v1`).

Follows Workora's pure-stdlib `@dataclass(frozen=True, slots=True)` + `StrEnum` convention.
Reuses `ExceptionStatus` from `workora_engine.exceptions.models`.
DEX-7 is a backend review workflow only — no UI, no external auth server, no AI approval.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.models import utc_now
from workora_engine.exceptions.models import ExceptionStatus
from workora_engine.services.document_extraction.dex6_models import (
    Dex6Config,
    ValidationOverallStatus,
    mask_sensitive_value,
)
from workora_engine.services.document_extraction.extraction_models import BoundingBox

DEX7_VERSION: Final[str] = "dex7.v1"
DEX7_CONFIG_VERSION: Final[str] = "dex7.config.v1"


class ReviewCaseStatus(StrEnum):
    """Human review case lifecycle states per DEX-7 §3."""

    OPEN = "OPEN"
    QUEUED = "QUEUED"
    ASSIGNED = "ASSIGNED"
    IN_PROGRESS = "IN_PROGRESS"
    PENDING_SECOND_REVIEW = "PENDING_SECOND_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    RETURNED_FOR_CORRECTION = "RETURNED_FOR_CORRECTION"
    CANCELLED = "CANCELLED"
    CLOSED = "CLOSED"


ALLOWED_CASE_TRANSITIONS: Final[dict[ReviewCaseStatus, frozenset[ReviewCaseStatus]]] = {
    ReviewCaseStatus.OPEN: frozenset(
        {
            ReviewCaseStatus.QUEUED,
            ReviewCaseStatus.ASSIGNED,
            ReviewCaseStatus.CANCELLED,
        }
    ),
    ReviewCaseStatus.QUEUED: frozenset(
        {
            ReviewCaseStatus.ASSIGNED,
            ReviewCaseStatus.CANCELLED,
        }
    ),
    ReviewCaseStatus.ASSIGNED: frozenset(
        {
            ReviewCaseStatus.ASSIGNED,
            ReviewCaseStatus.IN_PROGRESS,
            ReviewCaseStatus.QUEUED,
            ReviewCaseStatus.CANCELLED,
        }
    ),
    ReviewCaseStatus.IN_PROGRESS: frozenset(
        {
            ReviewCaseStatus.ASSIGNED,
            ReviewCaseStatus.PENDING_SECOND_REVIEW,
            ReviewCaseStatus.APPROVED,
            ReviewCaseStatus.REJECTED,
            ReviewCaseStatus.RETURNED_FOR_CORRECTION,
            ReviewCaseStatus.CANCELLED,
        }
    ),
    ReviewCaseStatus.PENDING_SECOND_REVIEW: frozenset(
        {
            ReviewCaseStatus.ASSIGNED,
            ReviewCaseStatus.APPROVED,
            ReviewCaseStatus.REJECTED,
            ReviewCaseStatus.RETURNED_FOR_CORRECTION,
        }
    ),
    ReviewCaseStatus.RETURNED_FOR_CORRECTION: frozenset(
        {
            ReviewCaseStatus.ASSIGNED,
            ReviewCaseStatus.IN_PROGRESS,
            ReviewCaseStatus.CANCELLED,
        }
    ),
    ReviewCaseStatus.APPROVED: frozenset(
        {ReviewCaseStatus.CLOSED, ReviewCaseStatus.IN_PROGRESS}
    ),
    ReviewCaseStatus.REJECTED: frozenset(
        {ReviewCaseStatus.CLOSED, ReviewCaseStatus.IN_PROGRESS}
    ),
    ReviewCaseStatus.CANCELLED: frozenset({ReviewCaseStatus.CLOSED}),
    ReviewCaseStatus.CLOSED: frozenset({ReviewCaseStatus.IN_PROGRESS}),
}

TERMINAL_OR_COMPLETED_CASE_STATUSES: Final[frozenset[ReviewCaseStatus]] = frozenset(
    {
        ReviewCaseStatus.APPROVED,
        ReviewCaseStatus.REJECTED,
        ReviewCaseStatus.CANCELLED,
        ReviewCaseStatus.CLOSED,
    }
)


class ReviewDecisionKind(StrEnum):
    """Controlled human review decisions per DEX-7 §9."""

    APPROVE = "APPROVE"
    REJECT = "REJECT"
    RETURN_FOR_CORRECTION = "RETURN_FOR_CORRECTION"
    REQUEST_SECOND_REVIEW = "REQUEST_SECOND_REVIEW"
    MARK_UNUSABLE = "MARK_UNUSABLE"


class ReviewRole(StrEnum):
    """RBAC roles for backend review actions (no parallel authentication system)."""

    REVIEWER = "REVIEWER"
    SENIOR_REVIEWER = "SENIOR_REVIEWER"
    REVIEW_SUPERVISOR = "REVIEW_SUPERVISOR"
    ADMINISTRATOR = "ADMINISTRATOR"


class ReviewPermission(StrEnum):
    """Granular permissions enforced server-side on every DEX-7 operation."""

    VIEW_ASSIGNED = "VIEW_ASSIGNED"
    VIEW_ALL = "VIEW_ALL"
    INSPECT_EVIDENCE = "INSPECT_EVIDENCE"
    SUBMIT_CORRECTION = "SUBMIT_CORRECTION"
    RESOLVE_EXCEPTION = "RESOLVE_EXCEPTION"
    WAIVE_NON_CRITICAL = "WAIVE_NON_CRITICAL"
    WAIVE_CRITICAL = "WAIVE_CRITICAL"
    SUBMIT_DECISION = "SUBMIT_DECISION"
    SECOND_REVIEW = "SECOND_REVIEW"
    ASSIGN_CASE = "ASSIGN_CASE"
    CHANGE_PRIORITY = "CHANGE_PRIORITY"
    REOPEN_CASE = "REOPEN_CASE"
    MANAGE_CONFIG = "MANAGE_CONFIG"
    VIEW_AUDIT = "VIEW_AUDIT"


ROLE_PERMISSIONS: Final[dict[ReviewRole, frozenset[ReviewPermission]]] = {
    ReviewRole.REVIEWER: frozenset(
        {
            ReviewPermission.VIEW_ASSIGNED,
            ReviewPermission.INSPECT_EVIDENCE,
            ReviewPermission.SUBMIT_CORRECTION,
            ReviewPermission.RESOLVE_EXCEPTION,
            ReviewPermission.WAIVE_NON_CRITICAL,
            ReviewPermission.SUBMIT_DECISION,
        }
    ),
    ReviewRole.SENIOR_REVIEWER: frozenset(
        {
            ReviewPermission.VIEW_ASSIGNED,
            ReviewPermission.VIEW_ALL,
            ReviewPermission.INSPECT_EVIDENCE,
            ReviewPermission.SUBMIT_CORRECTION,
            ReviewPermission.RESOLVE_EXCEPTION,
            ReviewPermission.WAIVE_NON_CRITICAL,
            ReviewPermission.SUBMIT_DECISION,
            ReviewPermission.SECOND_REVIEW,
        }
    ),
    ReviewRole.REVIEW_SUPERVISOR: frozenset(
        {
            ReviewPermission.VIEW_ASSIGNED,
            ReviewPermission.VIEW_ALL,
            ReviewPermission.INSPECT_EVIDENCE,
            ReviewPermission.SUBMIT_CORRECTION,
            ReviewPermission.RESOLVE_EXCEPTION,
            ReviewPermission.WAIVE_NON_CRITICAL,
            ReviewPermission.WAIVE_CRITICAL,
            ReviewPermission.SUBMIT_DECISION,
            ReviewPermission.SECOND_REVIEW,
            ReviewPermission.ASSIGN_CASE,
            ReviewPermission.CHANGE_PRIORITY,
            ReviewPermission.REOPEN_CASE,
            ReviewPermission.VIEW_AUDIT,
        }
    ),
    ReviewRole.ADMINISTRATOR: frozenset(ReviewPermission),
}


class CorrectionType(StrEnum):
    """Supported immutable correction types per DEX-7 §7."""

    VALUE_CORRECTION = "VALUE_CORRECTION"
    NORMALISATION_CORRECTION = "NORMALISATION_CORRECTION"
    FIELD_MARKED_MISSING = "FIELD_MARKED_MISSING"
    FIELD_MARKED_NOT_APPLICABLE = "FIELD_MARKED_NOT_APPLICABLE"
    EXTRACTION_REJECTION = "EXTRACTION_REJECTION"
    LINE_ITEM_CORRECTION = "LINE_ITEM_CORRECTION"


class FieldReviewStatus(StrEnum):
    """Per-field human review state (distinct from extraction and validation statuses)."""

    UNREVIEWED = "UNREVIEWED"
    CONFIRMED = "CONFIRMED"
    CORRECTED = "CORRECTED"
    MARKED_AMBIGUOUS = "MARKED_AMBIGUOUS"
    MARKED_MISSING = "MARKED_MISSING"
    MARKED_NOT_APPLICABLE = "MARKED_NOT_APPLICABLE"
    REJECTED = "REJECTED"
    INVESTIGATION_REQUESTED = "INVESTIGATION_REQUESTED"


class ReviewCompletionOutcome(StrEnum):
    """Review completion status (kept separate from validation & delivery release)."""

    REVIEW_COMPLETED_APPROVED = "REVIEW_COMPLETED_APPROVED"
    REVIEW_COMPLETED_WITH_WARNINGS = "REVIEW_COMPLETED_WITH_WARNINGS"
    REVIEW_REJECTED = "REVIEW_REJECTED"
    REVIEW_INCOMPLETE = "REVIEW_INCOMPLETE"
    REVIEW_BLOCKED = "REVIEW_BLOCKED"


class ReleaseEligibilityStatus(StrEnum):
    """Separate release gate flag — approval never triggers customer delivery."""

    ELIGIBLE_FOR_RELEASE_GATE = "ELIGIBLE_FOR_RELEASE_GATE"
    NOT_ELIGIBLE = "NOT_ELIGIBLE"


class AuditAction(StrEnum):
    """Append-only audit action taxonomy per DEX-7 §11."""

    CASE_CREATED = "CASE_CREATED"
    CASE_QUEUED = "CASE_QUEUED"
    CASE_ASSIGNED = "CASE_ASSIGNED"
    CASE_REASSIGNED = "CASE_REASSIGNED"
    CASE_OPENED = "CASE_OPENED"
    CASE_PRIORITY_CHANGED = "CASE_PRIORITY_CHANGED"
    FIELD_CONFIRMED = "FIELD_CONFIRMED"
    FIELD_REVIEWED = "FIELD_REVIEWED"
    VALUE_CORRECTED = "VALUE_CORRECTED"
    EXCEPTION_ACKNOWLEDGED = "EXCEPTION_ACKNOWLEDGED"
    EXCEPTION_RESOLVED = "EXCEPTION_RESOLVED"
    EXCEPTION_WAIVED = "EXCEPTION_WAIVED"
    EXCEPTION_REJECTED = "EXCEPTION_REJECTED"
    EXCEPTION_REOPENED = "EXCEPTION_REOPENED"
    REVIEW_APPROVED = "REVIEW_APPROVED"
    REVIEW_REJECTED = "REVIEW_REJECTED"
    SECOND_REVIEW_REQUESTED = "SECOND_REVIEW_REQUESTED"
    RETURNED_FOR_CORRECTION = "RETURNED_FOR_CORRECTION"
    REVALIDATION_COMPLETED = "REVALIDATION_COMPLETED"
    CASE_REOPENED = "CASE_REOPENED"
    CASE_CLOSED = "CASE_CLOSED"


@dataclass(frozen=True, slots=True)
class AuthenticatedReviewer:
    """Server-verified reviewer principal (never trust raw payload identity strings)."""

    actor_id: str
    role: ReviewRole
    tenant_id: str
    verified_by_auth_layer: bool = True

    def __post_init__(self) -> None:
        if not self.verified_by_auth_layer:
            raise SecurityError(
                "Unverified reviewer identity rejected by DEX-7.",
                code=ErrorCode.ACCESS_VIOLATION,
            )
        if not self.actor_id.strip() or not self.tenant_id.strip():
            raise SecurityError(
                "AuthenticatedReviewer requires non-empty actor_id and tenant_id.",
                code=ErrorCode.ACCESS_VIOLATION,
            )


@dataclass(frozen=True, slots=True)
class ReviewConfig:
    """Versioned configuration controlling review SLAs, queue ordering, and second review."""

    config_version: str = DEX7_CONFIG_VERSION
    sla_hours_by_priority: dict[int, int] = field(
        default_factory=lambda: {100: 4, 80: 12, 50: 24, 20: 72}
    )
    second_review_on_total_change: bool = True
    second_review_on_vendor_change: bool = True
    second_review_on_critical_waiver: bool = True
    second_review_amount_delta_threshold: Decimal = Decimal("0.01")
    allow_self_second_review: bool = False
    aging_boost_per_hour: float = 0.5
    max_queue_page_size: int = 200
    default_dex6_config: Dex6Config = field(default_factory=Dex6Config)

    def __post_init__(self) -> None:
        if self.max_queue_page_size < 1 or self.max_queue_page_size > 1000:
            raise ProcessingError(
                "max_queue_page_size must be between 1 and 1000.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.aging_boost_per_hour < 0.0:
            raise ProcessingError(
                "aging_boost_per_hour must be non-negative.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.second_review_amount_delta_threshold < Decimal("0"):
            raise ProcessingError(
                "second_review_amount_delta_threshold must be non-negative.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )


@dataclass(frozen=True, slots=True)
class SourceEvidenceView:
    """Read-only evidence link for a field (never fabricates missing coordinates)."""

    document_id: str
    extraction_id: str
    field_name: str
    page_number: int | None
    bbox: BoundingBox | None
    source_text: str | None
    native_text: str | None
    ocr_text: str | None
    source_region: str | None
    table_id: str | None
    cell_ref: str | None
    extracted_value: str | None
    alternative_candidates: tuple[str, ...]
    validation_status: str
    exception_ids: tuple[str, ...]
    evidence_available: bool
    is_sensitive: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "extraction_id": self.extraction_id,
            "field_name": self.field_name,
            "page_number": self.page_number,
            "bbox": self.bbox.to_dict() if self.bbox is not None else None,
            "source_text": (
                "[REDACTED_SENSITIVE_PAYMENT]"
                if self.is_sensitive and self.source_text is not None
                else self.source_text
            ),
            "source_region": self.source_region,
            "table_id": self.table_id,
            "cell_ref": self.cell_ref,
            "extracted_value": (
                mask_sensitive_value(self.extracted_value)
                if self.is_sensitive
                else self.extracted_value
            ),
            "alternative_candidates": (
                [] if self.is_sensitive else list(self.alternative_candidates)
            ),
            "validation_status": self.validation_status,
            "exception_ids": list(self.exception_ids),
            "evidence_available": self.evidence_available,
        }


@dataclass(frozen=True, slots=True)
class FieldCorrectionRecord:
    """Immutable record of one controlled correction (original extraction never mutated)."""

    correction_id: str
    review_case_id: str
    document_id: str
    target_ref: str
    original_extracted_value: str | None
    previous_normalised_value: str | None
    corrected_value: str | None
    corrected_normalised_value: str | None
    reviewer_id: str
    reason: str
    source_evidence_ref: str | None
    correction_type: CorrectionType
    schema_version: str
    idempotency_key: str
    recorded_at: datetime = field(default_factory=utc_now)
    is_sensitive: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "correction_id": self.correction_id,
            "review_case_id": self.review_case_id,
            "document_id": self.document_id,
            "target_ref": self.target_ref,
            "original_extracted_value": (
                mask_sensitive_value(self.original_extracted_value)
                if self.is_sensitive
                else self.original_extracted_value
            ),
            "previous_normalised_value": (
                mask_sensitive_value(self.previous_normalised_value)
                if self.is_sensitive
                else self.previous_normalised_value
            ),
            "corrected_value": (
                mask_sensitive_value(self.corrected_value)
                if self.is_sensitive
                else self.corrected_value
            ),
            "corrected_normalised_value": (
                mask_sensitive_value(self.corrected_normalised_value)
                if self.is_sensitive
                else self.corrected_normalised_value
            ),
            "reviewer_id": self.reviewer_id,
            "reason": self.reason,
            "source_evidence_ref": self.source_evidence_ref,
            "correction_type": self.correction_type.value,
            "schema_version": self.schema_version,
            "recorded_at": self.recorded_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class ExceptionResolutionEntry:
    """Append-only transition note for a DEX-6 exception inside a review case."""

    exception_id: str
    previous_status: ExceptionStatus
    new_status: ExceptionStatus
    actor_id: str
    reason: str
    related_correction_id: str | None = None
    supporting_evidence: str | None = None
    recorded_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class ExceptionCaseState:
    """Current status and full immutable resolution history for one exception."""

    exception_id: str
    severity: str
    category: str
    field_or_line_ref: str
    status: ExceptionStatus
    history: tuple[ExceptionResolutionEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class FieldReviewState:
    """Reviewer status for one document field."""

    field_name: str
    status: FieldReviewStatus
    reviewer_id: str | None = None
    note: str = ""
    updated_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class ReviewDecisionRecord:
    """Immutable record of a review decision."""

    decision_id: str
    decision: ReviewDecisionKind
    actor_id: str
    reason: str
    is_second_review: bool
    case_version_at_decision: int
    recorded_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class RevalidationLink:
    """Links a post-correction DEX-6 revalidation run to prior validation & diffs."""

    validation_run_id: str
    previous_validation_run_id: str
    included_correction_ids: tuple[str, ...]
    resolved_exception_ids: tuple[str, ...]
    new_exception_ids: tuple[str, ...]
    unchanged_exception_ids: tuple[str, ...]
    final_status: ValidationOverallStatus
    created_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class AuditEventRecord:
    """Hash-chained append-only audit event."""

    audit_event_id: str
    actor_id: str
    tenant_id: str
    action: AuditAction
    entity_type: str
    entity_id: str
    previous_state_ref: str | None
    new_state_ref: str | None
    reason: str
    related_id: str | None
    correlation_id: str
    prev_hash: str
    entry_hash: str
    job_id: str | None = None
    document_id: str | None = None
    case_id: str | None = None
    timestamp: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_event_id": self.audit_event_id,
            "actor_id": self.actor_id,
            "tenant_id": self.tenant_id,
            "action": self.action.value,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "previous_state_ref": self.previous_state_ref,
            "new_state_ref": self.new_state_ref,
            "reason": self.reason,
            "related_id": self.related_id,
            "correlation_id": self.correlation_id,
            "job_id": self.job_id,
            "document_id": self.document_id,
            "case_id": self.case_id,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "timestamp": self.timestamp.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class ReviewCase:
    """Aggregate root for one backend human-review case (immutable snapshot w/ version)."""

    review_case_id: str
    tenant_id: str
    job_id: str | None
    execution_id: str | None
    source_document_id: str
    derived_document_id: str
    extraction_id: str
    validation_run_id: str
    document_type: str
    review_reason: str
    priority: int
    status: ReviewCaseStatus
    assigned_reviewer: str | None
    review_configuration_version: str
    version: int = 1
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    due_at: datetime | None = None
    completed_at: datetime | None = None
    field_reviews: dict[str, FieldReviewState] = field(default_factory=dict)
    exception_states: dict[str, ExceptionCaseState] = field(default_factory=dict)
    corrections: tuple[FieldCorrectionRecord, ...] = ()
    pending_revalidation: bool = False
    second_review_required: bool = False
    second_review_reasons: tuple[str, ...] = ()
    revalidation_history: tuple[RevalidationLink, ...] = ()
    decision_history: tuple[ReviewDecisionRecord, ...] = ()
    latest_validation_status: ValidationOverallStatus = ValidationOverallStatus.REVIEW_REQUIRED
    completion_outcome: ReviewCompletionOutcome = ReviewCompletionOutcome.REVIEW_INCOMPLETE
    release_eligibility: ReleaseEligibilityStatus = ReleaseEligibilityStatus.NOT_ELIGIBLE
    release_reasons: tuple[str, ...] = ("Review not completed.",)


@dataclass(frozen=True, slots=True)
class ReviewQueuePage:
    """Paginated queue listing."""

    items: tuple[ReviewCase, ...]
    total_count: int
    offset: int
    limit: int
