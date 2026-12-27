"""Crash recovery, orphaned temp cleanup, and graceful shutdown coordination (E10 §7-§8, §11)."""

from __future__ import annotations

import json
import shutil
import signal
import threading
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.core.status import JobStatus, TERMINAL_JOB_STATUSES, validate_transition
from workora_engine.delivery.models import CleanupAction, CleanupReport
from workora_engine.operations.models import IncompleteExecutionFinding, RecoveryReport
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.metadata import LocalMetadataStore


class ShutdownCoordinator:
    """Thread-safe graceful shutdown coordinator signalling active executions to cancel."""

    def __init__(self) -> None:
        self._shutdown_event = threading.Event()
        self._lock = threading.Lock()
        self._active_events: dict[str, threading.Event] = {}
        self._reason: str = ""

    @property
    def is_shutting_down(self) -> bool:
        return self._shutdown_event.is_set()

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    def register_execution(self, execution_id: str) -> threading.Event:
        evt = threading.Event()
        with self._lock:
            if self._shutdown_event.is_set():
                evt.set()
            self._active_events[execution_id] = evt
        return evt

    def unregister_execution(self, execution_id: str) -> None:
        with self._lock:
            self._active_events.pop(execution_id, None)

    def request_shutdown(self, reason: str = "Operator shutdown requested.") -> int:
        with self._lock:
            self._reason = reason
            self._shutdown_event.set()
            for evt in self._active_events.values():
                evt.set()
            return len(self._active_events)

    def install_signal_handlers(self) -> None:
        def _handler(signum: int, _frame: Any) -> None:
            self.request_shutdown(f"Received signal {signum}.")

        signal.signal(signal.SIGTERM, _handler)
        signal.signal(signal.SIGINT, _handler)


def scan_incomplete_executions(
    storage: LocalStorageBackend,
    metadata_store: LocalMetadataStore,
    *,
    active_execution_ids: frozenset[str] = frozenset(),
    stale_temp_hours: int = 24,
) -> RecoveryReport:
    """Detect interrupted non-terminal executions and orphaned temp dirs without mutating state."""
    jobs = metadata_store.list_jobs()
    findings: list[IncompleteExecutionFinding] = []
    recs: list[str] = []

    for job in jobs:
        if job.status in TERMINAL_JOB_STATUSES:
            continue
        if job.execution_id.value in active_execution_ids:
            continue

        exec_tmp = storage.root_dir / "tmp" / job.job_id.value / job.execution_id.value
        verified_keys: list[str] = []
        corrupt_keys: list[str] = []
        last_verified_stage: str | None = None
        if exec_tmp.exists() and not exec_tmp.is_symlink():
            for cp_file in sorted(exec_tmp.rglob("checkpoint_*_json")):
                if cp_file.is_symlink() or not cp_file.is_file():
                    continue
                rel = cp_file.relative_to(storage.root_dir).as_posix()
                try:
                    raw = json.loads(cp_file.read_text(encoding="utf-8"))
                    if canonical_sha256(raw["payload"]) != raw["payload_sha256"]:
                        corrupt_keys.append(rel)
                        continue
                    refs_ok = all(
                        storage.exists(str(r)) for r in raw.get("output_refs", ()) if r
                    )
                    if not refs_ok:
                        corrupt_keys.append(rel)
                        continue
                    verified_keys.append(rel)
                    last_verified_stage = str(raw.get("stage_id"))
                except (OSError, ValueError, KeyError, TypeError):
                    corrupt_keys.append(rel)

        recoverable = bool(verified_keys) and not corrupt_keys
        if recoverable:
            reason = (
                f"Interrupted in {job.status.value}; {len(verified_keys)} verified "
                f"checkpoint(s) available through {last_verified_stage}."
            )
            action = (
                "Re-run pipeline with matching inputs/config and resume_from_execution_id "
                "(only safe where stage checkpoints contain full payloads)."
            )
        elif corrupt_keys:
            reason = f"Found {len(corrupt_keys)} corrupted or incomplete checkpoint(s)."
            action = "Do not resume; mark FAILED and start a fresh execution."
        else:
            reason = f"No verified checkpoints found for interrupted {job.status.value} job."
            action = "Mark FAILED and submit a clean restart."

        findings.append(
            IncompleteExecutionFinding(
                job_id=job.job_id.value,
                execution_id=job.execution_id.value,
                last_status=job.status.value,
                current_stage=job.current_stage,
                last_verified_stage=last_verified_stage,
                verified_checkpoint_keys=tuple(verified_keys),
                corrupt_checkpoint_keys=tuple(corrupt_keys),
                recoverable=recoverable,
                reason=reason,
                recommended_action=action,
            )
        )

    known_exec_ids = {j.execution_id.value for j in jobs} | set(active_execution_ids)
    orphaned: list[str] = []
    tmp_root = storage.root_dir / "tmp"
    cutoff = utc_now() - timedelta(hours=stale_temp_hours)
    if tmp_root.exists() and not tmp_root.is_symlink():
        for job_dir in sorted(tmp_root.iterdir()):
            if not job_dir.is_dir() or job_dir.is_symlink():
                continue
            for exec_dir in sorted(job_dir.iterdir()):
                if not exec_dir.is_dir() or exec_dir.is_symlink():
                    continue
                mtime = datetime.fromtimestamp(exec_dir.stat().st_mtime, tz=cutoff.tzinfo)
                if exec_dir.name not in known_exec_ids or mtime < cutoff:
                    if exec_dir.name not in active_execution_ids:
                        orphaned.append(exec_dir.relative_to(storage.root_dir).as_posix())

    if findings:
        recs.append(f"Review {len(findings)} incomplete execution(s) before retrying.")
    if orphaned:
        recs.append(f"Run cleanup-orphans --dry-run to review {len(orphaned)} temp directory(ies).")

    return RecoveryReport(
        scanned_jobs=len(jobs),
        incomplete_executions=tuple(findings),
        orphaned_temp_dirs=tuple(orphaned),
        recommendations=tuple(recs),
    )


def mark_interrupted_execution_failed(
    job_id: JobId,
    execution_id: ExecutionId,
    *,
    metadata_store: LocalMetadataStore,
    reason: str = "Marked unrecoverable after interruption.",
) -> bool:
    """Safely transition a stuck non-terminal execution to FAILED (preserving diagnostics)."""
    job = metadata_store.get_job(job_id, execution_id)
    if job is None or job.status in TERMINAL_JOB_STATUSES:
        return False
    validate_transition(
        job.status, JobStatus.FAILED, job_id=job_id.value, execution_id=execution_id.value
    )
    updated = replace(
        job,
        status=JobStatus.FAILED,
        completed_at=utc_now(),
        error_summary=reason,
    )
    metadata_store.save_job(updated)
    metadata_store.record_transition(
        job_id, execution_id, job.status, JobStatus.FAILED, reason=reason
    )
    return True


def cleanup_orphaned_temp_resources(
    storage: LocalStorageBackend,
    *,
    active_execution_ids: frozenset[str] = frozenset(),
    retention_hours: int = 24,
    dry_run: bool = True,
    now: datetime | None = None,
) -> CleanupReport:
    """Safely remove orphaned/expired dirs strictly inside <workspace>/tmp/ (no symlink follow)."""
    ref_now = now if now is not None else utc_now()
    cutoff = ref_now - timedelta(hours=retention_hours)
    tmp_root = storage.root_dir / "tmp"
    actions: list[CleanupAction] = []
    removed = 0
    skipped = 0
    failed = 0
    reclaimed = 0

    if not tmp_root.exists() or tmp_root.is_symlink():
        return CleanupReport(dry_run, (), 0, 0, 0, 0)

    resolved_tmp = tmp_root.resolve()
    for job_dir in sorted(tmp_root.iterdir()):
        if job_dir.is_symlink() or not job_dir.is_dir():
            skipped += 1
            continue
        for exec_dir in sorted(job_dir.iterdir()):
            if exec_dir.is_symlink():
                skipped += 1
                actions.append(
                    CleanupAction(
                        "TEMP_DIR",
                        exec_dir.name,
                        exec_dir.relative_to(storage.root_dir).as_posix(),
                        "SKIP_SYMLINK",
                        "Refusing to traverse or delete symbolic link.",
                    )
                )
                continue
            if not exec_dir.is_dir():
                continue
            resolved_exec = exec_dir.resolve()
            if not resolved_exec.is_relative_to(resolved_tmp):
                skipped += 1
                continue
            rel = exec_dir.relative_to(storage.root_dir).as_posix()
            if exec_dir.name in active_execution_ids:
                skipped += 1
                actions.append(
                    CleanupAction(
                        "TEMP_DIR",
                        exec_dir.name,
                        rel,
                        "SKIP_ACTIVE_EXECUTION",
                        "Execution is currently active.",
                    )
                )
                continue
            mtime = datetime.fromtimestamp(exec_dir.stat().st_mtime, tz=ref_now.tzinfo)
            if mtime >= cutoff:
                skipped += 1
                continue
            if dry_run:
                removed += 1
                actions.append(
                    CleanupAction("TEMP_DIR", exec_dir.name, rel, "DRY_RUN_DELETE", "Expired tmp.")
                )
                continue
            try:
                sz = sum(p.stat().st_size for p in exec_dir.rglob("*") if p.is_file())
                shutil.rmtree(exec_dir)
                removed += 1
                reclaimed += sz
                actions.append(
                    CleanupAction("TEMP_DIR", exec_dir.name, rel, "DELETED", "Expired tmp.", sz)
                )
            except OSError as exc:
                failed += 1
                actions.append(
                    CleanupAction(
                        "TEMP_DIR",
                        exec_dir.name,
                        rel,
                        "DELETE_FAILED",
                        f"OS error: {type(exc).__name__}",
                        succeeded=False,
                    )
                )

    return CleanupReport(
        dry_run=dry_run,
        actions=tuple(actions),
        total_removed=removed,
        total_skipped=skipped,
        total_failed=failed,
        bytes_reclaimed=reclaimed,
    )
