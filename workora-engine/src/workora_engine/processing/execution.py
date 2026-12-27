"""Isolated per-execution context and lifecycle helpers (Milestone E8 §5 & §10)."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import (
    ExecutionId,
    InputFileRef,
    JobId,
    JobRecord,
    OutputArtifactRef,
    utc_now,
)
from workora_engine.core.status import JobStatus, TERMINAL_JOB_STATUSES, validate_transition
from workora_engine.processing.checkpoints import CheckpointManager
from workora_engine.processing.models import (
    JobTransitionRecord,
    PipelineConfig,
    PipelineDefinition,
    ResourceLimits,
    StageId,
    StageResult,
)
from workora_engine.storage.interfaces import MetadataStore, StorageBackend

_EXPIRABLE_STATUSES = frozenset(
    {
        JobStatus.CREATED,
        JobStatus.READY,
        JobStatus.QUEUED,
        JobStatus.PAUSED,
        JobStatus.RETRY_PENDING,
    }
)


@dataclass
class ExecutionContext:
    """Isolated runtime context passed to stage handlers (zero global mutable state)."""

    job_id: JobId
    execution_id: ExecutionId
    config: PipelineConfig
    pipeline: PipelineDefinition
    input_paths: tuple[Path, ...]
    storage: StorageBackend
    metadata_store: MetadataStore
    checkpoint_manager: CheckpointManager
    resources: ResourceLimits
    job_record: JobRecord
    deadline_monotonic: float
    cancellation_event: threading.Event = field(default_factory=threading.Event)
    input_refs: list[InputFileRef] = field(default_factory=list)
    input_fingerprint: str = ""
    idempotency_key: str = ""
    stage_results: dict[StageId, StageResult] = field(default_factory=dict)
    stage_outputs: dict[StageId, Any] = field(default_factory=dict)
    collected_artifacts: list[OutputArtifactRef] = field(default_factory=list)
    lineage_context: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    transitions: list[JobTransitionRecord] = field(default_factory=list)
    checkpoint_refs: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    is_retry_of_execution_id: str | None = None
    resumed_from_stage: str | None = None
    logger: logging.Logger = field(default_factory=lambda: get_logger("processing.execution"))

    @property
    def working_key_prefix(self) -> str:
        return f"tmp/{self.job_id.value}/{self.execution_id.value}"

    def is_cancelled(self) -> bool:
        return self.cancellation_event.is_set()

    def request_cancellation(self) -> None:
        self.cancellation_event.set()

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline_monotonic - time.monotonic())

    def log_context(self, stage: str) -> LogContext:
        return LogContext(
            component="processing.orchestrator",
            job_id=self.job_id.value,
            execution_id=self.execution_id.value,
            stage=stage,
        )

    def transition(self, target_status: JobStatus, *, reason: str) -> JobRecord:
        """Validate, apply, and record a job lifecycle transition."""
        current = self.job_record.status
        if current is target_status:
            return self.job_record
        validate_transition(
            current,
            target_status,
            job_id=self.job_id.value,
            execution_id=self.execution_id.value,
        )
        now = utc_now()
        updates: dict[str, Any] = {"status": target_status}
        if target_status is JobStatus.RUNNING and self.job_record.started_at is None:
            updates["started_at"] = now
        if target_status in TERMINAL_JOB_STATUSES:
            updates["completed_at"] = now
        self.job_record = replace(self.job_record, **updates)
        rec = JobTransitionRecord(
            from_status=current,
            to_status=target_status,
            reason=reason,
            timestamp=now,
        )
        self.transitions.append(rec)
        self.metadata_store.save_job(self.job_record)
        self.metadata_store.record_transition(
            self.job_id,
            self.execution_id,
            current,
            target_status,
            reason=reason,
        )
        self.logger.info(
            "Job lifecycle transition",
            extra=self.log_context("lifecycle").to_extra(
                from_status=current.value,
                to_status=target_status.value,
                reason=reason,
            ),
        )
        return self.job_record


def expire_abandoned_job(
    job_record: JobRecord,
    *,
    ttl_seconds: int,
    metadata_store: MetadataStore | None = None,
    now: datetime | None = None,
) -> JobRecord | None:
    """Transition an abandoned non-terminal job to EXPIRED if older than ttl_seconds."""
    if job_record.status not in _EXPIRABLE_STATUSES:
        return None
    current_time = now if now is not None else utc_now()
    anchor = job_record.started_at if job_record.started_at is not None else job_record.created_at
    age_seconds = (current_time - anchor).total_seconds()
    if age_seconds < ttl_seconds:
        return None
    validate_transition(
        job_record.status,
        JobStatus.EXPIRED,
        job_id=job_record.job_id.value,
        execution_id=job_record.execution_id.value,
    )
    expired = replace(job_record, status=JobStatus.EXPIRED, completed_at=current_time)
    if metadata_store is not None:
        metadata_store.save_job(expired)
        metadata_store.record_transition(
            job_record.job_id,
            job_record.execution_id,
            job_record.status,
            JobStatus.EXPIRED,
            reason=f"Job abandoned for {int(age_seconds)}s >= ttl_seconds={ttl_seconds}.",
        )
    return expired
