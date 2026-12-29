"""Immutable models for Milestone E10 observability, diagnostics, recovery, and backup."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from workora_engine.core.models import utc_now

BACKUP_FORMAT_VERSION = "1.0.0"


class HealthStatus(StrEnum):
    """Health classification for local engine diagnostic checks (E10 §5)."""

    HEALTHY = "HEALTHY"
    WARNING = "WARNING"
    DEGRADED = "DEGRADED"
    UNAVAILABLE = "UNAVAILABLE"


class FailureClass(StrEnum):
    """High-level failure diagnosis categories per Milestone E10 §6."""

    PERMANENT = "PERMANENT"
    TRANSIENT = "TRANSIENT"
    RESOURCE = "RESOURCE"
    INTEGRITY = "INTEGRITY"
    INTERNAL = "INTERNAL"


@dataclass(frozen=True, slots=True)
class FailureDiagnosis:
    """Structured failure diagnosis with retry eligibility and recovery advice."""

    error_code: str
    category: str
    failure_class: FailureClass
    retryable: bool
    customer_message: str
    recovery_recommendation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "category": self.category,
            "failure_class": self.failure_class.value,
            "retryable": self.retryable,
            "customer_message": self.customer_message,
            "recovery_recommendation": self.recovery_recommendation,
        }


@dataclass(frozen=True, slots=True)
class DiagnosticCheck:
    """Outcome of one read-only local diagnostic inspection."""

    name: str
    status: HealthStatus
    message: str
    details: Mapping[str, Any] = field(default_factory=dict)
    recommendation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status.value,
            "message": self.message,
            "details": dict(self.details),
            "recommendation": self.recommendation,
        }


@dataclass(frozen=True, slots=True)
class DiagnosticReport:
    """Aggregated read-only engine health report."""

    overall_status: HealthStatus
    checks: tuple[DiagnosticCheck, ...]
    summary: str
    checked_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status.value,
            "summary": self.summary,
            "checked_at": self.checked_at.isoformat(),
            "checks": [c.to_dict() for c in self.checks],
        }


@dataclass(frozen=True, slots=True)
class OperationalMetricsSnapshot:
    """Lightweight, non-sensitive operational metrics snapshot (E10 §4)."""

    generated_at: str
    total_jobs: int
    succeeded_jobs: int
    completed_with_warnings_jobs: int
    failed_jobs: int
    cancelled_jobs: int
    input_rejected_jobs: int
    total_retries: int
    failures_by_category: Mapping[str, int]
    records_processed: int
    records_rejected: int
    records_requiring_review: int
    files_ingested: int
    artifacts_generated: int
    total_package_bytes: int
    total_duration_ms: int
    peak_memory_bytes: int | None
    disk_used_bytes: int | None
    stage_durations_ms: Mapping[str, int]
    execution_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "total_jobs": self.total_jobs,
            "succeeded_jobs": self.succeeded_jobs,
            "completed_with_warnings_jobs": self.completed_with_warnings_jobs,
            "failed_jobs": self.failed_jobs,
            "cancelled_jobs": self.cancelled_jobs,
            "input_rejected_jobs": self.input_rejected_jobs,
            "total_retries": self.total_retries,
            "failures_by_category": dict(sorted(self.failures_by_category.items())),
            "records_processed": self.records_processed,
            "records_rejected": self.records_rejected,
            "records_requiring_review": self.records_requiring_review,
            "files_ingested": self.files_ingested,
            "artifacts_generated": self.artifacts_generated,
            "total_package_bytes": self.total_package_bytes,
            "total_duration_ms": self.total_duration_ms,
            "peak_memory_bytes": self.peak_memory_bytes,
            "disk_used_bytes": self.disk_used_bytes,
            "stage_durations_ms": dict(sorted(self.stage_durations_ms.items())),
            "execution_ids": list(self.execution_ids),
        }


@dataclass(frozen=True, slots=True)
class IncompleteExecutionFinding:
    """One interrupted or abandoned non-terminal execution detected by recovery scan."""

    job_id: str
    execution_id: str
    last_status: str
    current_stage: str | None
    last_verified_stage: str | None
    verified_checkpoint_keys: tuple[str, ...]
    corrupt_checkpoint_keys: tuple[str, ...]
    recoverable: bool
    reason: str
    recommended_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "execution_id": self.execution_id,
            "last_status": self.last_status,
            "current_stage": self.current_stage,
            "last_verified_stage": self.last_verified_stage,
            "verified_checkpoint_keys": list(self.verified_checkpoint_keys),
            "corrupt_checkpoint_keys": list(self.corrupt_checkpoint_keys),
            "recoverable": self.recoverable,
            "reason": self.reason,
            "recommended_action": self.recommended_action,
        }


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    """Result of scanning workspace for incomplete executions and orphaned temp dirs."""

    scanned_jobs: int
    incomplete_executions: tuple[IncompleteExecutionFinding, ...]
    orphaned_temp_dirs: tuple[str, ...]
    recommendations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned_jobs": self.scanned_jobs,
            "incomplete_count": len(self.incomplete_executions),
            "incomplete_executions": [f.to_dict() for f in self.incomplete_executions],
            "orphaned_temp_dirs": list(self.orphaned_temp_dirs),
            "recommendations": list(self.recommendations),
        }


@dataclass(frozen=True, slots=True)
class BackupManifest:
    """Versioned manifest for local metadata-only backups (no raw customer files)."""

    backup_version: str
    backup_id: str
    label: str
    created_at: str
    source_workspace: str
    included_scopes: tuple[str, ...]
    excluded_note: str
    file_count: int
    total_size_bytes: int
    entries: tuple[Mapping[str, Any], ...]
    content_tree_sha256: str
    tenant_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "backup_version": self.backup_version,
            "backup_id": self.backup_id,
            "label": self.label,
            "created_at": self.created_at,
            "source_workspace": self.source_workspace,
            "included_scopes": list(self.included_scopes),
            "excluded_note": self.excluded_note,
            "file_count": self.file_count,
            "total_size_bytes": self.total_size_bytes,
            "entries": [dict(e) for e in self.entries],
            "content_tree_sha256": self.content_tree_sha256,
        }
        if self.tenant_id is not None:
            payload["tenant_id"] = self.tenant_id
        return payload


@dataclass(frozen=True, slots=True)
class BackupResult:
    """Outcome of creating and verifying a local metadata backup."""

    backup_id: str
    backup_dir: str
    archive_path: str
    manifest_path: str
    file_count: int
    total_size_bytes: int
    content_tree_sha256: str
    verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "backup_id": self.backup_id,
            "backup_dir": self.backup_dir,
            "archive_path": self.archive_path,
            "manifest_path": self.manifest_path,
            "file_count": self.file_count,
            "total_size_bytes": self.total_size_bytes,
            "content_tree_sha256": self.content_tree_sha256,
            "verified": self.verified,
        }


@dataclass(frozen=True, slots=True)
class RestoreResult:
    """Outcome of restoring a verified metadata backup safely."""

    backup_id: str
    target_workspace: str
    restored_files: int
    rolled_back: bool
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "backup_id": self.backup_id,
            "target_workspace": self.target_workspace,
            "restored_files": self.restored_files,
            "rolled_back": self.rolled_back,
            "message": self.message,
        }
