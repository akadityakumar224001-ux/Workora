"""Immutable models for Milestone E8 pipeline orchestration and execution management."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from workora_engine.core.config import RetryConfig
from workora_engine.core.models import (
    ExecutionId,
    JobRecord,
    OutputArtifactRef,
    canonical_sha256,
    utc_now,
)
from workora_engine.core.status import JobStatus

CHECKPOINT_FORMAT_VERSION = "1.0.0"
PIPELINE_MANIFEST_VERSION = "1.0.0"


class StageId(StrEnum):
    """Canonical 8-stage data processing pipeline execution sequence (Milestone E8 §4)."""

    JOB_INIT = "JOB_INIT"
    FILE_INGESTION = "FILE_INGESTION"
    SCHEMA_DISCOVERY = "SCHEMA_DISCOVERY"
    STANDARDISATION_CONSOLIDATION = "STANDARDISATION_CONSOLIDATION"
    DEDUPLICATION_RECONCILIATION = "DEDUPLICATION_RECONCILIATION"
    DATA_QUALITY_ASSESSMENT = "DATA_QUALITY_ASSESSMENT"
    FINAL_VALIDATION = "FINAL_VALIDATION"
    DELIVERY_PREPARATION = "DELIVERY_PREPARATION"


class StageStatus(StrEnum):
    """Lifecycle status of an individual pipeline stage (Milestone E8 §6)."""

    PENDING = "PENDING"
    READY = "READY"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    SUCCEEDED_WITH_WARNINGS = "SUCCEEDED_WITH_WARNINGS"
    FAILED = "FAILED"
    RETRY_PENDING = "RETRY_PENDING"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"


class ErrorClassification(StrEnum):
    """Operational retry/failure classification per Milestone E8 §7."""

    PERMANENT_VALIDATION = "PERMANENT_VALIDATION"
    TRANSIENT_INFRASTRUCTURE = "TRANSIENT_INFRASTRUCTURE"
    RESOURCE_LIMIT = "RESOURCE_LIMIT"
    CONFIGURATION = "CONFIGURATION"
    DATA_QUALITY = "DATA_QUALITY"
    PROCESSING = "PROCESSING"
    OUTPUT_DELIVERY = "OUTPUT_DELIVERY"
    SECURITY = "SECURITY"


class ReexecutionPolicy(StrEnum):
    """How duplicate submissions sharing an idempotency key are handled (Milestone E8 §9)."""

    REJECT_DUPLICATE = "REJECT_DUPLICATE"
    RETURN_EXISTING = "RETURN_EXISTING"
    ALLOW_NEW_EXECUTION = "ALLOW_NEW_EXECUTION"


@dataclass(frozen=True, slots=True)
class StageDefinition:
    """Immutable declarative contract for one pipeline stage."""

    stage_id: StageId
    name: str
    dependencies: tuple[StageId, ...] = ()
    mandatory: bool = True
    enabled: bool = True
    allow_disable: bool = False
    checkpointable: bool = True
    retryable: bool = True
    description: str = ""


@dataclass(frozen=True, slots=True)
class PipelineDefinition:
    """Immutable ordered DAG definition for a Workora processing pipeline."""

    pipeline_name: str
    pipeline_version: str
    config_version: str
    stages: tuple[StageDefinition, ...]

    def stage_map(self) -> dict[StageId, StageDefinition]:
        return {s.stage_id: s for s in self.stages}


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    """Validated resource and concurrency caps for pipeline executions (Milestone E8 §11)."""

    max_file_size_bytes: int = 104_857_600
    max_total_input_bytes: int = 524_288_000
    max_file_count: int = 50
    max_execution_duration_seconds: int = 1800
    max_memory_bytes: int | None = None
    max_concurrent_jobs: int = 2
    max_concurrent_stages: int = 1
    max_temp_storage_bytes: int = 1_073_741_824
    max_intermediate_bytes: int = 536_870_912
    max_retry_attempts: int = 3

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "max_file_size_bytes": self.max_file_size_bytes,
            "max_total_input_bytes": self.max_total_input_bytes,
            "max_file_count": self.max_file_count,
            "max_execution_duration_seconds": self.max_execution_duration_seconds,
            "max_memory_bytes": self.max_memory_bytes,
            "max_concurrent_jobs": self.max_concurrent_jobs,
            "max_concurrent_stages": self.max_concurrent_stages,
            "max_temp_storage_bytes": self.max_temp_storage_bytes,
            "max_intermediate_bytes": self.max_intermediate_bytes,
            "max_retry_attempts": self.max_retry_attempts,
        }


@dataclass(frozen=True, slots=True)
class PipelineConfig:
    """Versioned configuration governing orchestration, toggles, retries, and retention."""

    pipeline_name: str = "data_processing_pipeline"
    pipeline_version: str = "0.8.0"
    config_version: str = "1.0.0"
    enabled_stages: Mapping[StageId, bool] = field(default_factory=dict)
    retry: RetryConfig = field(
        default_factory=lambda: RetryConfig(
            max_retries=2,
            base_delay_seconds=0.05,
            max_delay_seconds=1.0,
            jitter_ratio=0.2,
            retry_window_seconds=10.0,
        )
    )
    resources: ResourceLimits = field(default_factory=ResourceLimits)
    reexecution_policy: ReexecutionPolicy = ReexecutionPolicy.REJECT_DUPLICATE
    reject_on_any_input_rejection: bool = False
    halt_on_mapping_review: bool = False
    halt_on_critical_quality: bool = True
    require_checkpoint_verification: bool = True
    retain_intermediate_on_success: bool = False
    retain_intermediate_on_failure: bool = True
    abandonment_ttl_seconds: int = 86_400
    subconfig_fingerprint: str = ""

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return processing-semantic config for deterministic fingerprinting.

        Submission/retention knobs (reexecution_policy, retain_intermediate_*,
        abandonment_ttl_seconds) are excluded so identical business processing
        runs share one idempotency fingerprint across retry/resubmission modes.
        """
        return {
            "pipeline_name": self.pipeline_name,
            "pipeline_version": self.pipeline_version,
            "config_version": self.config_version,
            "enabled_stages": {
                k.value: bool(v)
                for k, v in sorted(self.enabled_stages.items(), key=lambda item: item[0].value)
            },
            "reject_on_any_input_rejection": self.reject_on_any_input_rejection,
            "halt_on_mapping_review": self.halt_on_mapping_review,
            "halt_on_critical_quality": self.halt_on_critical_quality,
            "subconfig_fingerprint": self.subconfig_fingerprint,
        }

    def config_fingerprint(self) -> str:
        return canonical_sha256(self.to_canonical_dict())


@dataclass(frozen=True, slots=True)
class RetryAttemptRecord:
    """Audit evidence captured for one failed stage attempt."""

    attempt_number: int
    error_code: str
    classification: ErrorClassification
    retryable: bool
    backoff_seconds: float
    reason: str
    recorded_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_number": self.attempt_number,
            "error_code": self.error_code,
            "classification": self.classification.value,
            "retryable": self.retryable,
            "backoff_seconds": round(self.backoff_seconds, 4),
            "reason": self.reason,
            "recorded_at": self.recorded_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class StageOutput:
    """Payload returned by a stage handler to the orchestrator."""

    data: Any = None
    input_refs: tuple[str, ...] = ()
    output_refs: tuple[str, ...] = ()
    metrics: Mapping[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    completed_boundary: str = "stage_complete"
    checkpoint_payload: Mapping[str, Any] | None = None
    lineage_update: Mapping[str, Any] = field(default_factory=dict)
    artifacts: tuple[OutputArtifactRef, ...] = ()


@dataclass(frozen=True, slots=True)
class StageResult:
    """Complete execution trace for one pipeline stage."""

    stage_id: StageId
    stage_name: str
    execution_id: str
    status: StageStatus
    started_at: datetime | None
    ended_at: datetime | None
    duration_ms: int
    input_refs: tuple[str, ...]
    output_refs: tuple[str, ...]
    config_version: str
    attempt_count: int
    retry_history: tuple[RetryAttemptRecord, ...] = ()
    error_code: str | None = None
    error_safe: str | None = None
    error_diagnostic: str | None = None
    metrics: Mapping[str, Any] = field(default_factory=dict)
    checkpoint_ref: str | None = None
    skip_reason: str | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id.value,
            "stage_name": self.stage_name,
            "execution_id": self.execution_id,
            "status": self.status.value,
            "started_at": self.started_at.isoformat() if self.started_at is not None else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at is not None else None,
            "duration_ms": self.duration_ms,
            "input_refs": list(self.input_refs),
            "output_refs": list(self.output_refs),
            "config_version": self.config_version,
            "attempt_count": self.attempt_count,
            "retry_history": [r.to_dict() for r in self.retry_history],
            "error_code": self.error_code,
            "error_safe": self.error_safe,
            "metrics": dict(self.metrics),
            "checkpoint_ref": self.checkpoint_ref,
            "skip_reason": self.skip_reason,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class JobTransitionRecord:
    """Timestamped record of a validated job status transition."""

    from_status: JobStatus
    to_status: JobStatus
    reason: str
    timestamp: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_status": self.from_status.value,
            "to_status": self.to_status.value,
            "reason": self.reason,
            "timestamp": self.timestamp.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class CheckpointRecord:
    """Integrity-verified stage checkpoint persisted via StorageBackend (Milestone E8 §8)."""

    checkpoint_version: str
    execution_id: str
    job_id: str
    stage_id: StageId
    completed_boundary: str
    input_fingerprint: str
    config_fingerprint: str
    pipeline_version: str
    output_refs: tuple[str, ...]
    lineage_metadata: Mapping[str, Any]
    payload: Mapping[str, Any]
    payload_sha256: str
    created_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_version": self.checkpoint_version,
            "execution_id": self.execution_id,
            "job_id": self.job_id,
            "stage_id": self.stage_id.value,
            "completed_boundary": self.completed_boundary,
            "input_fingerprint": self.input_fingerprint,
            "config_fingerprint": self.config_fingerprint,
            "pipeline_version": self.pipeline_version,
            "output_refs": list(self.output_refs),
            "lineage_metadata": dict(self.lineage_metadata),
            "payload": dict(self.payload),
            "payload_sha256": self.payload_sha256,
            "created_at": self.created_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class PipelineExecutionManifest:
    """Complete execution manifest per Milestone E8 §15 (no sensitive source values)."""

    manifest_version: str
    job_id: str
    execution_id: str
    execution_status: str
    started_at: str
    ended_at: str
    duration_ms: int
    input_files: tuple[Mapping[str, Any], ...]
    source_file_hashes: tuple[str, ...]
    pipeline_version: str
    config_version: str
    config_fingerprint: str
    idempotency_key: str
    stages: tuple[Mapping[str, Any], ...]
    processing_stats: Mapping[str, Any]
    quality_summary: Mapping[str, Any]
    exception_counts: Mapping[str, int]
    output_files: tuple[Mapping[str, Any], ...]
    output_hashes: Mapping[str, str]
    warning_summary: tuple[str, ...]
    error_summary: tuple[str, ...]
    checkpoint_refs: tuple[str, ...]
    finalisation_status: str
    resumed_from_stage: str | None = None
    is_retry_of_execution_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_version": self.manifest_version,
            "job_id": self.job_id,
            "execution_id": self.execution_id,
            "execution_status": self.execution_status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "input_files": [dict(item) for item in self.input_files],
            "source_file_hashes": list(self.source_file_hashes),
            "pipeline_version": self.pipeline_version,
            "config_version": self.config_version,
            "config_fingerprint": self.config_fingerprint,
            "idempotency_key": self.idempotency_key,
            "stages": [dict(s) for s in self.stages],
            "processing_stats": dict(self.processing_stats),
            "quality_summary": dict(self.quality_summary),
            "exception_counts": dict(sorted(self.exception_counts.items())),
            "output_files": [dict(o) for o in self.output_files],
            "output_hashes": dict(sorted(self.output_hashes.items())),
            "warning_summary": list(self.warning_summary),
            "error_summary": list(self.error_summary),
            "checkpoint_refs": list(self.checkpoint_refs),
            "finalisation_status": self.finalisation_status,
            "resumed_from_stage": self.resumed_from_stage,
            "is_retry_of_execution_id": self.is_retry_of_execution_id,
        }


@dataclass(frozen=True, slots=True)
class PipelineExecutionResult:
    """Top-level immutable outcome returned by PipelineOrchestrator.run()."""

    job_record: JobRecord
    manifest: PipelineExecutionManifest | None
    stage_results: tuple[StageResult, ...]
    transitions: tuple[JobTransitionRecord, ...]
    summary: Mapping[str, Any]
    warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    resumed_from_stage: str | None = None
    duplicate_of_execution_id: ExecutionId | None = None
    skipped_duplicate: bool = False
    output_manifest_key: str | None = None
    stage_artifacts: tuple[OutputArtifactRef, ...] = ()

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_record.job_id.value,
            "execution_id": self.job_record.execution_id.value,
            "status": self.job_record.status.value,
            "quality_status": (
                self.job_record.quality_status.value
                if self.job_record.quality_status is not None
                else None
            ),
            "resumed_from_stage": self.resumed_from_stage,
            "duplicate_of_execution_id": (
                self.duplicate_of_execution_id.value
                if self.duplicate_of_execution_id is not None
                else None
            ),
            "skipped_duplicate": self.skipped_duplicate,
            "output_manifest_key": self.output_manifest_key,
            "summary": dict(self.summary),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
        }
