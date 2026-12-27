"""Versioned immutable models and state machines for DEX-8 batch orchestration (`dex8.v1`).

Reuses `RetryConfig` from `workora_engine.core.config`, `JobId`/`ExecutionId`/`utc_now`
from `workora_engine.core.models`, and DEX-1/5/6/7 configuration contracts.
Local execution only — zero Redis, Celery, Kubernetes, or distributed brokers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from workora_engine.core.config import RetryConfig
from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import utc_now
from workora_engine.services.document_extraction.dex5_models import Dex5Config
from workora_engine.services.document_extraction.dex6_models import Dex6Config
from workora_engine.services.document_extraction.models import DocumentIngestionConfig
from workora_engine.services.document_extraction.ocr_models import OcrConfig

DEX8_SCHEMA_VERSION: Final[str] = "dex8.v1"
DEX8_STAGE_VERSION: Final[str] = "dex8.stages.v1"


class BatchStatus(StrEnum):
    """Batch-level lifecycle states per DEX-8 §3."""

    CREATED = "CREATED"
    VALIDATING = "VALIDATING"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    READY = "READY"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    PARTIALLY_COMPLETED = "PARTIALLY_COMPLETED"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_WARNINGS = "COMPLETED_WITH_WARNINGS"
    FAILED = "FAILED"
    CANCELLING = "CANCELLING"
    CANCELLED = "CANCELLED"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


ALLOWED_BATCH_TRANSITIONS: Final[dict[BatchStatus, frozenset[BatchStatus]]] = {
    BatchStatus.CREATED: frozenset({BatchStatus.VALIDATING, BatchStatus.CANCELLED}),
    BatchStatus.VALIDATING: frozenset(
        {BatchStatus.READY, BatchStatus.VALIDATION_FAILED, BatchStatus.FAILED, BatchStatus.CANCELLED}  # noqa: E501
    ),
    BatchStatus.VALIDATION_FAILED: frozenset(),
    BatchStatus.READY: frozenset({BatchStatus.QUEUED, BatchStatus.RUNNING, BatchStatus.CANCELLED}),
    BatchStatus.QUEUED: frozenset({BatchStatus.RUNNING, BatchStatus.CANCELLING, BatchStatus.CANCELLED}),  # noqa: E501
    BatchStatus.RUNNING: frozenset(
        {
            BatchStatus.COMPLETED,
            BatchStatus.COMPLETED_WITH_WARNINGS,
            BatchStatus.PARTIALLY_COMPLETED,
            BatchStatus.FAILED,
            BatchStatus.CANCELLING,
            BatchStatus.CANCELLED,
            BatchStatus.RECOVERY_REQUIRED,
        }
    ),
    BatchStatus.CANCELLING: frozenset(
        {BatchStatus.CANCELLED, BatchStatus.PARTIALLY_COMPLETED, BatchStatus.RECOVERY_REQUIRED}
    ),
    BatchStatus.RECOVERY_REQUIRED: frozenset(
        {BatchStatus.QUEUED, BatchStatus.RUNNING, BatchStatus.FAILED, BatchStatus.CANCELLED}
    ),
    BatchStatus.PARTIALLY_COMPLETED: frozenset({BatchStatus.QUEUED, BatchStatus.RUNNING}),
    BatchStatus.COMPLETED: frozenset(),
    BatchStatus.COMPLETED_WITH_WARNINGS: frozenset(),
    BatchStatus.FAILED: frozenset({BatchStatus.QUEUED, BatchStatus.RUNNING}),
    BatchStatus.CANCELLED: frozenset({BatchStatus.QUEUED, BatchStatus.RUNNING}),
}


class DocumentExecStatus(StrEnum):
    """Document-level execution states per DEX-8 §4."""

    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    RETRY_PENDING = "RETRY_PENDING"
    CLASSIFYING = "CLASSIFYING"
    EXTRACTING = "EXTRACTING"
    VALIDATING = "VALIDATING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_WARNINGS = "COMPLETED_WITH_WARNINGS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


ALLOWED_DOC_EXEC_TRANSITIONS: Final[dict[DocumentExecStatus, frozenset[DocumentExecStatus]]] = {
    DocumentExecStatus.ACCEPTED: frozenset(
        {DocumentExecStatus.QUEUED, DocumentExecStatus.RUNNING, DocumentExecStatus.CANCELLED}
    ),
    DocumentExecStatus.REJECTED: frozenset(),
    DocumentExecStatus.QUEUED: frozenset(
        {DocumentExecStatus.RUNNING, DocumentExecStatus.CANCELLED, DocumentExecStatus.EXPIRED}
    ),
    DocumentExecStatus.RUNNING: frozenset(
        {
            DocumentExecStatus.RETRY_PENDING,
            DocumentExecStatus.CLASSIFYING,
            DocumentExecStatus.EXTRACTING,
            DocumentExecStatus.VALIDATING,
            DocumentExecStatus.REVIEW_REQUIRED,
            DocumentExecStatus.COMPLETED,
            DocumentExecStatus.COMPLETED_WITH_WARNINGS,
            DocumentExecStatus.FAILED,
            DocumentExecStatus.CANCELLED,
        }
    ),
    DocumentExecStatus.RETRY_PENDING: frozenset(
        {DocumentExecStatus.RUNNING, DocumentExecStatus.FAILED, DocumentExecStatus.CANCELLED}
    ),
    DocumentExecStatus.CLASSIFYING: frozenset(
        {
            DocumentExecStatus.EXTRACTING,
            DocumentExecStatus.RETRY_PENDING,
            DocumentExecStatus.FAILED,
            DocumentExecStatus.CANCELLED,
        }
    ),
    DocumentExecStatus.EXTRACTING: frozenset(
        {
            DocumentExecStatus.VALIDATING,
            DocumentExecStatus.REVIEW_REQUIRED,
            DocumentExecStatus.COMPLETED_WITH_WARNINGS,
            DocumentExecStatus.RETRY_PENDING,
            DocumentExecStatus.FAILED,
            DocumentExecStatus.CANCELLED,
        }
    ),
    DocumentExecStatus.VALIDATING: frozenset(
        {
            DocumentExecStatus.REVIEW_REQUIRED,
            DocumentExecStatus.COMPLETED,
            DocumentExecStatus.COMPLETED_WITH_WARNINGS,
            DocumentExecStatus.RETRY_PENDING,
            DocumentExecStatus.FAILED,
            DocumentExecStatus.CANCELLED,
        }
    ),
    DocumentExecStatus.REVIEW_REQUIRED: frozenset(),
    DocumentExecStatus.COMPLETED: frozenset(),
    DocumentExecStatus.COMPLETED_WITH_WARNINGS: frozenset(),
    DocumentExecStatus.FAILED: frozenset({DocumentExecStatus.QUEUED, DocumentExecStatus.RUNNING}),
    DocumentExecStatus.CANCELLED: frozenset({DocumentExecStatus.QUEUED, DocumentExecStatus.RUNNING}),  # noqa: E501
    DocumentExecStatus.EXPIRED: frozenset(),
}

TERMINAL_DOC_STATUSES: Final[frozenset[DocumentExecStatus]] = frozenset(
    {
        DocumentExecStatus.REJECTED,
        DocumentExecStatus.REVIEW_REQUIRED,
        DocumentExecStatus.COMPLETED,
        DocumentExecStatus.COMPLETED_WITH_WARNINGS,
        DocumentExecStatus.FAILED,
        DocumentExecStatus.CANCELLED,
        DocumentExecStatus.EXPIRED,
    }
)


class Dex8Stage(StrEnum):
    """Logical orchestrated DEX-1..DEX-7 pipeline stages."""

    INGESTION = "INGESTION"
    PDF_PREPARATION = "PDF_PREPARATION"
    OCR = "OCR"
    CLASSIFICATION_LAYOUT = "CLASSIFICATION_LAYOUT"
    INVOICE_EXTRACTION = "INVOICE_EXTRACTION"
    VALIDATION = "VALIDATION"
    REVIEW_CREATION = "REVIEW_CREATION"
    OUTPUT_PREPARATION = "OUTPUT_PREPARATION"


class Dex8DuplicatePolicy(StrEnum):
    """Handling policy for repeated source file submissions."""

    SKIP_DUPLICATE = "SKIP_DUPLICATE"
    ALLOW_REPROCESS_WITH_NEW_CONFIG = "ALLOW_REPROCESS_WITH_NEW_CONFIG"
    ALLOW_ALL = "ALLOW_ALL"


def _default_retry_config() -> RetryConfig:
    return RetryConfig(
        max_retries=2,
        base_delay_seconds=0.05,
        max_delay_seconds=2.0,
        jitter_ratio=0.1,
        retry_window_seconds=30.0,
    )


@dataclass(frozen=True, slots=True)
class Dex8BatchConfig:
    """Centralised bounded configuration for local DEX-8 batch orchestration."""

    config_version: str = DEX8_SCHEMA_VERSION
    processing_profile: str = "standard_invoice_batch"
    stage_version: str = DEX8_STAGE_VERSION
    max_batch_documents: int = 500
    max_concurrent_documents: int = 4
    max_concurrent_ocr: int = 2
    max_temp_storage_bytes: int = 512 * 1024 * 1024
    retention_hours: int = 168
    enable_ocr_when_needed: bool = False
    enable_review_cases: bool = False
    duplicate_policy: Dex8DuplicatePolicy = Dex8DuplicatePolicy.ALLOW_REPROCESS_WITH_NEW_CONFIG
    retry_config: RetryConfig = field(default_factory=_default_retry_config)
    ingestion_config: DocumentIngestionConfig | None = None
    ocr_config: OcrConfig = field(default_factory=OcrConfig)
    dex5_config: Dex5Config = field(default_factory=Dex5Config)
    dex6_config: Dex6Config = field(default_factory=Dex6Config)

    def __post_init__(self) -> None:
        if self.max_batch_documents < 1 or self.max_batch_documents > 5000:
            raise ProcessingError(
                "max_batch_documents must be between 1 and 5000.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_concurrent_documents < 1 or self.max_concurrent_documents > 16:
            raise ProcessingError(
                "max_concurrent_documents must be between 1 and 16.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_concurrent_ocr < 1 or self.max_concurrent_ocr > 8:
            raise ProcessingError(
                "max_concurrent_ocr must be between 1 and 8.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_temp_storage_bytes <= 0 or self.retention_hours < 0:
            raise ProcessingError(
                "Storage bounds and retention_hours must be valid.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "config_version": self.config_version,
            "processing_profile": self.processing_profile,
            "stage_version": self.stage_version,
            "max_batch_documents": self.max_batch_documents,
            "max_concurrent_documents": self.max_concurrent_documents,
            "max_concurrent_ocr": self.max_concurrent_ocr,
            "enable_ocr_when_needed": self.enable_ocr_when_needed,
            "enable_review_cases": self.enable_review_cases,
            "duplicate_policy": self.duplicate_policy.value,
            "dex5": self.dex5_config.to_canonical_dict(),
            "dex6": self.dex6_config.to_canonical_dict(),
        }


@dataclass(frozen=True, slots=True)
class BatchDocumentInput:
    """One submitted document inside a batch request."""

    original_filename: str
    content: bytes
    source_tag: str = ""


@dataclass(frozen=True, slots=True)
class RetryEventRecord:
    """One recorded transient retry attempt for a document stage."""

    stage: str
    attempt_number: int
    error_code: str
    backoff_seconds: float
    reason: str
    recorded_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class StageExecutionRecord:
    """Outcome of one logical pipeline stage for a document."""

    stage: Dex8Stage
    status: str  # "COMPLETED", "SKIPPED", "FAILED", "CANCELLED"
    attempt_count: int
    duration_ms: int
    error_code: str | None = None
    error_category: str | None = None
    checkpoint_id: str | None = None
    diagnostics: str = ""


@dataclass(frozen=True, slots=True)
class DocumentCheckpointRecord:
    """Integrity-verified stage checkpoint envelope stored via `StorageBackend`."""

    checkpoint_id: str
    batch_id: str
    document_id: str
    execution_id: str
    stage_name: str
    stage_version: str
    input_fingerprint: str
    config_fingerprint: str
    output_ref: str
    output_sha256: str
    created_at: datetime = field(default_factory=utc_now)
    verified: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "batch_id": self.batch_id,
            "document_id": self.document_id,
            "execution_id": self.execution_id,
            "stage_name": self.stage_name,
            "stage_version": self.stage_version,
            "input_fingerprint": self.input_fingerprint,
            "config_fingerprint": self.config_fingerprint,
            "output_ref": self.output_ref,
            "output_sha256": self.output_sha256,
            "created_at": self.created_at.isoformat(),
            "verified": self.verified,
        }


@dataclass(frozen=True, slots=True)
class DocumentExecutionRecord:
    """Independent execution state for one document in a batch."""

    batch_id: str
    document_id: str
    source_file_id: str
    execution_id: str
    original_filename: str
    source_sha256: str
    processing_status: DocumentExecStatus
    current_stage: Dex8Stage
    stage_status: str
    attempt_count: int = 0
    retry_count: int = 0
    last_error_code: str | None = None
    last_error_category: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime = field(default_factory=utc_now)
    duration_ms: int = 0
    checkpoint_reference: str | None = None
    output_reference: str | None = None
    review_case_reference: str | None = None
    execution_version: int = 1
    stage_records: tuple[StageExecutionRecord, ...] = ()
    retry_history: tuple[RetryEventRecord, ...] = ()
    warnings: tuple[str, ...] = ()
    rejection_reason: str | None = None
    quality_status: str | None = None
    quality_score: float | None = None
    critical_exception_count: int = 0
    invoice_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "document_id": self.document_id,
            "source_file_id": self.source_file_id,
            "execution_id": self.execution_id,
            "original_filename": self.original_filename,
            "source_sha256": self.source_sha256,
            "processing_status": self.processing_status.value,
            "current_stage": self.current_stage.value,
            "stage_status": self.stage_status,
            "attempt_count": self.attempt_count,
            "retry_count": self.retry_count,
            "last_error_code": self.last_error_code,
            "last_error_category": self.last_error_category,
            "duration_ms": self.duration_ms,
            "checkpoint_reference": self.checkpoint_reference,
            "output_reference": self.output_reference,
            "review_case_reference": self.review_case_reference,
            "execution_version": self.execution_version,
            "warnings": list(self.warnings),
            "rejection_reason": self.rejection_reason,
            "quality_status": self.quality_status,
            "quality_score": self.quality_score,
            "critical_exception_count": self.critical_exception_count,
            "invoice_count": self.invoice_count,
        }


@dataclass(frozen=True, slots=True)
class BatchProgressSnapshot:
    """Honest progress derived directly from execution records (no premature 100%)."""

    total_documents: int
    accepted_documents: int
    rejected_documents: int
    pending_documents: int
    queued_documents: int
    running_documents: int
    completed_documents: int
    warning_documents: int
    failed_documents: int
    cancelled_documents: int
    review_required_documents: int
    percent_complete: float
    avg_document_duration_ms: float | None
    eta_seconds: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_documents": self.total_documents,
            "accepted_documents": self.accepted_documents,
            "rejected_documents": self.rejected_documents,
            "pending_documents": self.pending_documents,
            "queued_documents": self.queued_documents,
            "running_documents": self.running_documents,
            "completed_documents": self.completed_documents,
            "warning_documents": self.warning_documents,
            "failed_documents": self.failed_documents,
            "cancelled_documents": self.cancelled_documents,
            "review_required_documents": self.review_required_documents,
            "percent_complete": round(self.percent_complete, 2),
            "avg_document_duration_ms": (
                round(self.avg_document_duration_ms, 2)
                if self.avg_document_duration_ms is not None
                else None
            ),
            "eta_seconds": round(self.eta_seconds, 2) if self.eta_seconds is not None else None,
        }


@dataclass(frozen=True, slots=True)
class BatchQualitySummary:
    """Batch-level quality summary without averaging away critical failures."""

    counts_by_status: dict[str, int]
    validation_outcomes: dict[str, int]
    review_required_count: int
    critical_exception_count: int
    warning_document_count: int
    failed_document_count: int
    common_failure_categories: dict[str, int]
    quality_score_buckets: dict[str, int]
    total_duration_ms: int
    outputs_published: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "counts_by_status": dict(sorted(self.counts_by_status.items())),
            "validation_outcomes": dict(sorted(self.validation_outcomes.items())),
            "review_required_count": self.review_required_count,
            "critical_exception_count": self.critical_exception_count,
            "warning_document_count": self.warning_document_count,
            "failed_document_count": self.failed_document_count,
            "common_failure_categories": dict(sorted(self.common_failure_categories.items())),
            "quality_score_buckets": dict(sorted(self.quality_score_buckets.items())),
            "total_duration_ms": self.total_duration_ms,
            "outputs_published": self.outputs_published,
        }


@dataclass(frozen=True, slots=True)
class Dex8BatchRecord:
    """Complete immutable batch execution snapshot."""

    batch_id: str
    customer_id: str
    job_id: str
    execution_id: str
    batch_reference: str
    batch_status: BatchStatus
    processing_profile: str
    configuration_version: str
    config_fingerprint: str
    idempotency_key: str
    total_documents: int
    accepted_documents: int
    rejected_documents: int
    pending_documents: int
    queued_documents: int
    running_documents: int
    completed_documents: int
    warning_documents: int
    failed_documents: int
    cancelled_documents: int
    review_required_documents: int
    batch_version: int = 1
    created_at: datetime = field(default_factory=utc_now)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    updated_at: datetime = field(default_factory=utc_now)
    cancellation_requested_at: datetime | None = None
    documents: tuple[DocumentExecutionRecord, ...] = ()
    quality_summary: BatchQualitySummary | None = None
    manifest_output_key: str | None = None
    failed_report_key: str | None = None
    summary_output_key: str | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "customer_id": self.customer_id,
            "job_id": self.job_id,
            "execution_id": self.execution_id,
            "batch_reference": self.batch_reference,
            "batch_status": self.batch_status.value,
            "processing_profile": self.processing_profile,
            "configuration_version": self.configuration_version,
            "config_fingerprint": self.config_fingerprint,
            "total_documents": self.total_documents,
            "accepted_documents": self.accepted_documents,
            "rejected_documents": self.rejected_documents,
            "pending_documents": self.pending_documents,
            "queued_documents": self.queued_documents,
            "running_documents": self.running_documents,
            "completed_documents": self.completed_documents,
            "warning_documents": self.warning_documents,
            "failed_documents": self.failed_documents,
            "cancelled_documents": self.cancelled_documents,
            "review_required_documents": self.review_required_documents,
            "batch_version": self.batch_version,
            "manifest_output_key": self.manifest_output_key,
            "failed_report_key": self.failed_report_key,
            "summary_output_key": self.summary_output_key,
            "warnings": list(self.warnings),
            "documents": [d.to_dict() for d in self.documents],
            "quality_summary": (
                self.quality_summary.to_dict() if self.quality_summary is not None else None
            ),
        }
