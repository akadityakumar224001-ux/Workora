"""Operational reliability, observability, recovery, and backup utilities (Milestone E10)."""

from workora_engine.operations.backup import (
    create_metadata_backup,
    restore_metadata_backup,
    verify_backup,
)
from workora_engine.operations.diagnostics import diagnose_error, run_health_diagnostics
from workora_engine.operations.metrics import MetricsCollector
from workora_engine.operations.models import (
    BACKUP_FORMAT_VERSION,
    BackupManifest,
    BackupResult,
    DiagnosticCheck,
    DiagnosticReport,
    FailureClass,
    FailureDiagnosis,
    HealthStatus,
    IncompleteExecutionFinding,
    OperationalMetricsSnapshot,
    RecoveryReport,
    RestoreResult,
)
from workora_engine.operations.recovery import (
    ShutdownCoordinator,
    cleanup_orphaned_temp_resources,
    mark_interrupted_execution_failed,
    scan_incomplete_executions,
)
from workora_engine.operations.snapshot import (
    CoordinatedSnapshotService,
    SnapshotOperatorAccess,
    SnapshotOperatorAction,
    SnapshotOperatorAuthorizer,
    SnapshotResult,
)

__all__ = [
    "BACKUP_FORMAT_VERSION",
    "BackupManifest",
    "BackupResult",
    "CoordinatedSnapshotService",
    "DiagnosticCheck",
    "DiagnosticReport",
    "FailureClass",
    "FailureDiagnosis",
    "HealthStatus",
    "IncompleteExecutionFinding",
    "MetricsCollector",
    "OperationalMetricsSnapshot",
    "RecoveryReport",
    "RestoreResult",
    "ShutdownCoordinator",
    "SnapshotOperatorAccess",
    "SnapshotOperatorAction",
    "SnapshotOperatorAuthorizer",
    "SnapshotResult",
    "cleanup_orphaned_temp_resources",
    "create_metadata_backup",
    "diagnose_error",
    "mark_interrupted_execution_failed",
    "restore_metadata_backup",
    "run_health_diagnostics",
    "scan_incomplete_executions",
    "verify_backup",
]
