"""Read-only local engine health diagnostics and 5-class failure diagnosis (E10 §5-§6)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from workora_engine.core.config import load_app_config, load_engine_config
from workora_engine.core.exceptions import (
    ErrorCategory,
    ErrorCode,
    WorkoraError,
)
from workora_engine.core.models import canonical_sha256
from workora_engine.operations.models import (
    DiagnosticCheck,
    DiagnosticReport,
    FailureClass,
    FailureDiagnosis,
    HealthStatus,
)

_RESOURCE_CODES = frozenset(
    {
        ErrorCode.DISK_FULL,
        ErrorCode.FILE_TOO_LARGE,
        ErrorCode.FILE_LIMIT_EXCEEDED,
        ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        ErrorCode.PROFILING_RESOURCE_LIMIT,
        ErrorCode.TIMEOUT_ERROR,
    }
)
_INTEGRITY_CODES = frozenset(
    {
        ErrorCode.CHECKPOINT_ERROR,
        ErrorCode.OUTPUT_VALIDATION_ERROR,
        ErrorCode.INVALID_FILE_SIGNATURE,
        ErrorCode.ARCHIVE_BOMB_DETECTED,
    }
)
_INTERNAL_CODES = frozenset(
    {ErrorCode.UNEXPECTED_ERROR, ErrorCode.INVALID_STATE_TRANSITION, ErrorCode.DUPLICATE_EXECUTION}
)
_OPTIONAL_DEPS = ("defusedxml", "pyarrow", "polars", "openpyxl", "yaml")


def diagnose_error(exc: BaseException) -> FailureDiagnosis:
    """Classify an exception into E10's 5 failure classes with actionable guidance."""
    if not isinstance(exc, WorkoraError):
        return FailureDiagnosis(
            error_code=ErrorCode.UNEXPECTED_ERROR.value,
            category=ErrorCategory.PROCESSING.value,
            failure_class=FailureClass.INTERNAL,
            retryable=False,
            customer_message="An unexpected internal error occurred.",
            recovery_recommendation="Inspect internal structured logs and escalate with job ID.",
        )

    code = exc.code
    if code in _INTEGRITY_CODES:
        f_class = FailureClass.INTEGRITY
        rec = "Do not publish outputs; inspect checksums/manifests and re-run from verified inputs."
    elif code in _RESOURCE_CODES:
        f_class = FailureClass.RESOURCE
        rec = "Free disk/memory or adjust configured limits before retrying."
    elif exc.retryable:
        f_class = FailureClass.TRANSIENT
        rec = "Eligible for bounded automatic retry or safe re-execution after issue clears."
    elif code in _INTERNAL_CODES:
        f_class = FailureClass.INTERNAL
        rec = "Review lifecycle transition history and escalate unrecoverable internal state."
    else:
        f_class = FailureClass.PERMANENT
        rec = "Fix input file, schema, configuration, or permissions before submitting a new job."

    return FailureDiagnosis(
        error_code=code.value,
        category=exc.category.value,
        failure_class=f_class,
        retryable=exc.retryable,
        customer_message=exc.customer_message,
        recovery_recommendation=rec,
    )


def _worst_status(statuses: list[HealthStatus]) -> HealthStatus:
    order = {
        HealthStatus.HEALTHY: 0,
        HealthStatus.WARNING: 1,
        HealthStatus.DEGRADED: 2,
        HealthStatus.UNAVAILABLE: 3,
    }
    return max(statuses, key=lambda s: order[s]) if statuses else HealthStatus.HEALTHY


def run_health_diagnostics(
    workspace_dir: Path,
    *,
    engine_config_path: Path | None = None,
    limits_config_path: Path | None = None,
    min_free_disk_bytes: int = 100 * 1024 * 1024,
    stale_temp_hours: int = 24,
) -> DiagnosticReport:
    """Inspect engine health read-only (never modifies customer data or runs cleanup)."""
    checks: list[DiagnosticCheck] = []

    # 1. Configuration validity.
    if engine_config_path is not None:
        try:
            if limits_config_path is not None:
                load_app_config(engine_config_path, limits_config_path)
            else:
                load_engine_config(engine_config_path)
            checks.append(
                DiagnosticCheck("configuration", HealthStatus.HEALTHY, "Configuration valid.")
            )
        except WorkoraError as exc:
            checks.append(
                DiagnosticCheck(
                    "configuration",
                    HealthStatus.UNAVAILABLE,
                    f"Configuration invalid: {exc.code.value}",
                    recommendation="Correct configuration JSON before starting jobs.",
                )
            )
    else:
        checks.append(
            DiagnosticCheck(
                "configuration",
                HealthStatus.WARNING,
                "No configuration path supplied; skipped config validation.",
            )
        )

    # 2. Workspace root & symlink check.
    if not workspace_dir.exists():
        checks.append(
            DiagnosticCheck(
                "storage_root",
                HealthStatus.WARNING,
                "Workspace directory does not exist yet.",
                details={"workspace_exists": False},
                recommendation="Run a pipeline job or create the workspace directory.",
            )
        )
    elif workspace_dir.is_symlink() or not workspace_dir.is_dir():
        checks.append(
            DiagnosticCheck(
                "storage_root",
                HealthStatus.UNAVAILABLE,
                "Workspace root is a symlink or not a directory.",
                recommendation="Use a dedicated non-symlink local directory.",
            )
        )
    else:
        readable = os.access(workspace_dir, os.R_OK)
        writable = os.access(workspace_dir, os.W_OK)
        st = HealthStatus.HEALTHY if readable and writable else HealthStatus.UNAVAILABLE
        checks.append(
            DiagnosticCheck(
                "storage_root",
                st,
                (
                    "Workspace directory accessible."
                    if st is HealthStatus.HEALTHY
                    else "Access denied."
                ),
                details={"readable": readable, "writable": writable},
            )
        )

    # 3. Required subdirectories.
    expected_dirs = ("inputs", "tmp", "outputs", "metadata", "registry", "deliveries")
    missing_dirs = [d for d in expected_dirs if not (workspace_dir / d).exists()]
    if workspace_dir.exists() and not workspace_dir.is_symlink():
        checks.append(
            DiagnosticCheck(
                "directories",
                HealthStatus.HEALTHY if not missing_dirs else HealthStatus.WARNING,
                (
                    "All standard workspace subdirectories exist."
                    if not missing_dirs
                    else f"Missing optional/lazy subdirectories: {', '.join(missing_dirs)}"
                ),
                details={"missing": missing_dirs},
            )
        )

    # 4. Temp directory accessibility & pending cleanup count.
    tmp_dir = workspace_dir / "tmp"
    stale_count = 0
    if tmp_dir.exists() and not tmp_dir.is_symlink():
        tmp_ok = os.access(tmp_dir, os.R_OK | os.W_OK)
        cutoff = datetime.now(tz=UTC) - timedelta(hours=stale_temp_hours)
        for job_d in tmp_dir.iterdir():
            if not job_d.is_dir() or job_d.is_symlink():
                continue
            for exec_d in job_d.iterdir():
                if not exec_d.is_dir() or exec_d.is_symlink():
                    continue
                mtime = datetime.fromtimestamp(exec_d.stat().st_mtime, tz=UTC)
                if mtime < cutoff:
                    stale_count += 1
        checks.append(
            DiagnosticCheck(
                "temp_directory",
                HealthStatus.HEALTHY if tmp_ok else HealthStatus.UNAVAILABLE,
                "Temp directory accessible." if tmp_ok else "Temp directory inaccessible.",
                details={"stale_temp_dirs": stale_count},
            )
        )
        checks.append(
            DiagnosticCheck(
                "pending_cleanup",
                HealthStatus.WARNING if stale_count > 0 else HealthStatus.HEALTHY,
                f"{stale_count} stale temporary directory(ies) pending cleanup.",
                details={"stale_temp_dirs": stale_count},
                recommendation=(
                    "Run 'cleanup-orphans --dry-run' to inspect." if stale_count > 0 else ""
                ),
            )
        )

    # 5. Available disk space.
    probe = workspace_dir if workspace_dir.exists() else Path.cwd()
    try:
        usage = shutil.disk_usage(probe)
        disk_status = (
            HealthStatus.HEALTHY if usage.free >= min_free_disk_bytes else HealthStatus.DEGRADED
        )
        checks.append(
            DiagnosticCheck(
                "disk_space",
                disk_status,
                f"Free disk space: {usage.free // (1024 * 1024)} MiB.",
                details={"free_bytes": usage.free, "total_bytes": usage.total},
                recommendation=(
                    "Free disk space before running large jobs."
                    if disk_status is not HealthStatus.HEALTHY
                    else ""
                ),
            )
        )
    except OSError as exc:
        checks.append(
            DiagnosticCheck(
                "disk_space",
                HealthStatus.DEGRADED,
                f"Could not inspect disk usage: {type(exc).__name__}",
            )
        )

    # 6. Python version & optional dependencies.
    py_ok = sys.version_info >= (3, 12)
    opt_present = {name: importlib.util.find_spec(name) is not None for name in _OPTIONAL_DEPS}
    checks.append(
        DiagnosticCheck(
            "dependencies",
            HealthStatus.HEALTHY if py_ok else HealthStatus.UNAVAILABLE,
            f"Python {sys.version.split()[0]} (optional packages: "
            f"{sum(opt_present.values())}/{len(opt_present)} installed).",
            details={"python_ok": py_ok, "optional_installed": opt_present},
        )
    )

    # 7. Metadata store accessibility & JSON integrity.
    meta_dir = workspace_dir / "metadata" / "jobs"
    bad_meta = 0
    total_meta = 0
    if meta_dir.exists() and not meta_dir.is_symlink():
        for p in sorted(meta_dir.rglob("*.json")):
            total_meta += 1
            try:
                json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                bad_meta += 1
        checks.append(
            DiagnosticCheck(
                "metadata_store",
                HealthStatus.HEALTHY if bad_meta == 0 else HealthStatus.DEGRADED,
                f"Metadata store checked: {total_meta} job record(s), {bad_meta} unreadable.",
                details={"total_records": total_meta, "corrupt_records": bad_meta},
                recommendation="Restore from verified metadata backup." if bad_meta else "",
            )
        )

    # 8. Checkpoint integrity scan.
    bad_cp = 0
    total_cp = 0
    if tmp_dir.exists() and not tmp_dir.is_symlink():
        for cp_file in sorted(tmp_dir.rglob("checkpoint_*_json")):
            if cp_file.is_symlink() or not cp_file.is_file():
                continue
            total_cp += 1
            try:
                raw = json.loads(cp_file.read_text(encoding="utf-8"))
                payload = raw["payload"]
                if canonical_sha256(payload) != raw["payload_sha256"]:
                    bad_cp += 1
            except (OSError, ValueError, KeyError, TypeError):
                bad_cp += 1
        checks.append(
            DiagnosticCheck(
                "checkpoints",
                HealthStatus.HEALTHY if bad_cp == 0 else HealthStatus.DEGRADED,
                f"Checkpoints scanned: {total_cp} total, {bad_cp} corrupted.",
                details={"total_checkpoints": total_cp, "corrupt_checkpoints": bad_cp},
                recommendation=(
                    "Do not resume corrupted checkpoints; restart affected jobs." if bad_cp else ""
                ),
            )
        )

    # 9. Artifact registry consistency.
    reg_dir = workspace_dir / "registry" / "artifacts"
    bad_reg = 0
    missing_pub = 0
    total_reg = 0
    if reg_dir.exists() and not reg_dir.is_symlink():
        for p in sorted(reg_dir.rglob("*.json")):
            total_reg += 1
            try:
                raw_a: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
                if raw_a.get("publication_status") == "PUBLISHED":
                    key = str(raw_a.get("storage_key", ""))
                    if key and not (workspace_dir / key).exists():
                        missing_pub += 1
            except (OSError, ValueError, TypeError):
                bad_reg += 1
        reg_status = (
            HealthStatus.HEALTHY
            if bad_reg == 0 and missing_pub == 0
            else HealthStatus.DEGRADED
        )
        checks.append(
            DiagnosticCheck(
                "artifact_registry",
                reg_status,
                f"Registry checked: {total_reg} artifact(s), {bad_reg} corrupt, "
                f"{missing_pub} missing published file(s).",
                details={
                    "total_artifacts": total_reg,
                    "corrupt_entries": bad_reg,
                    "missing_published_files": missing_pub,
                },
            )
        )

    overall = _worst_status([c.status for c in checks])
    return DiagnosticReport(
        overall_status=overall,
        checks=tuple(checks),
        summary=f"{len(checks)} diagnostic check(s) completed; overall status: {overall.value}.",
    )
