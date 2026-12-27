"""Job lifecycle statuses, quality outcomes, and transition enforcement."""

from __future__ import annotations

from enum import StrEnum
from typing import Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError


class ServiceCode(StrEnum):
    """Supported Workora service identifiers per WORKORA-TECH-001 §1.2."""

    DATA_PROCESSING = "DATA_PROCESSING"
    DOCUMENT_EXTRACTION = "DOCUMENT_EXTRACTION"
    REPORTING_BI = "REPORTING_BI"


class JobStatus(StrEnum):
    """Engine job lifecycle states per WORKORA-ENGINE-001 §6.

    Note: Cross-document reconciliation with WORKORA-TECH-001 §9.3
    (e.g., RETRY_PENDING vs. RETRY_WAIT) is tracked in
    WORKORA-ENGINE-IMPLEMENTATION-PLAN.md §8.2.
    """

    CREATED = "CREATED"
    VALIDATING_INPUT = "VALIDATING_INPUT"
    INPUT_REJECTED = "INPUT_REJECTED"
    READY = "READY"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    RETRY_PENDING = "RETRY_PENDING"
    PARTIALLY_COMPLETED = "PARTIALLY_COMPLETED"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_WARNINGS = "COMPLETED_WITH_WARNINGS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class QualityStatus(StrEnum):
    """Dataset/job quality outcomes per WORKORA-ENGINE-001 §13."""

    PASS = "PASS"
    PASS_WITH_WARNINGS = "PASS_WITH_WARNINGS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    FAIL = "FAIL"


class ExceptionSeverity(StrEnum):
    """Business/data-quality exception severity levels per WORKORA-ENGINE-001 §14."""

    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


TERMINAL_JOB_STATUSES: Final[frozenset[JobStatus]] = frozenset(
    {
        JobStatus.INPUT_REJECTED,
        JobStatus.COMPLETED,
        JobStatus.COMPLETED_WITH_WARNINGS,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
        JobStatus.EXPIRED,
    }
)

ALLOWED_JOB_TRANSITIONS: Final[dict[JobStatus, frozenset[JobStatus]]] = {
    JobStatus.CREATED: frozenset(
        {JobStatus.VALIDATING_INPUT, JobStatus.CANCELLED, JobStatus.EXPIRED}
    ),
    JobStatus.VALIDATING_INPUT: frozenset(
        {
            JobStatus.READY,
            JobStatus.INPUT_REJECTED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        }
    ),
    JobStatus.INPUT_REJECTED: frozenset(),
    JobStatus.READY: frozenset({JobStatus.QUEUED, JobStatus.CANCELLED, JobStatus.EXPIRED}),
    JobStatus.QUEUED: frozenset(
        {JobStatus.RUNNING, JobStatus.PAUSED, JobStatus.CANCELLED, JobStatus.EXPIRED}
    ),
    JobStatus.RUNNING: frozenset(
        {
            JobStatus.PAUSED,
            JobStatus.RETRY_PENDING,
            JobStatus.PARTIALLY_COMPLETED,
            JobStatus.COMPLETED,
            JobStatus.COMPLETED_WITH_WARNINGS,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        }
    ),
    JobStatus.PAUSED: frozenset({JobStatus.QUEUED, JobStatus.CANCELLED, JobStatus.EXPIRED}),
    JobStatus.RETRY_PENDING: frozenset(
        {JobStatus.QUEUED, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.EXPIRED}
    ),
    # Partial outputs must never transition silently into COMPLETED.
    JobStatus.PARTIALLY_COMPLETED: frozenset(
        {JobStatus.RETRY_PENDING, JobStatus.FAILED, JobStatus.CANCELLED}
    ),
    JobStatus.COMPLETED: frozenset(),
    JobStatus.COMPLETED_WITH_WARNINGS: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
    JobStatus.EXPIRED: frozenset(),
}


def can_transition(current: JobStatus, target: JobStatus) -> bool:
    """Return True if transitioning from `current` to `target` is permitted."""
    return target in ALLOWED_JOB_TRANSITIONS[current]


def validate_transition(
    current: JobStatus,
    target: JobStatus,
    *,
    job_id: str | None = None,
    execution_id: str | None = None,
) -> None:
    """Raise ProcessingError if transitioning from `current` to `target` is illegal."""
    if not can_transition(current, target):
        raise ProcessingError(
            f"Illegal job status transition: {current.value} -> {target.value}",
            code=ErrorCode.INVALID_STATE_TRANSITION,
            customer_message="The requested status update is not allowed for this job.",
            job_id=job_id,
            execution_id=execution_id,
            details={"current_status": current.value, "target_status": target.value},
        )
