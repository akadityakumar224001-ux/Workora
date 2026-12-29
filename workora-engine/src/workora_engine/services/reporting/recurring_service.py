"""Recurring planner, local locks, E8 retry coordinator & operator controls (RBI-10).

Hardened in P1.8.2:
- Mandatory verified `TenantExecutionContext` at construction time.
- Tenant-partitioned persistence under `<persist_dir>/tenants/<tenant_id>/registry/...`.
- Tenant-scoped definition keys, occurrence IDs, execution lock keys, planning, diagnostics,
  restart hydration, and cleanup.
- Disk-before-memory writes and fail-closed rejection of cross-tenant/legacy/mismatched records.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from workora_engine.core.config import RetryConfig
from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.core.security import (
    resolve_safe_path,
    safe_unlink_under_root,
    storage_lifecycle_lock,
    validate_identifier,
)
from workora_engine.processing.models import StageId
from workora_engine.processing.retry import classify_error, execute_with_retry
from workora_engine.services.reporting._hydration import (
    HydrationStatus,
    log_degraded_hydration,
    recurring_definition_from_dict,
    recurring_execution_from_dict,
)
from workora_engine.services.reporting.recurring_models import (
    MissedRunPolicy,
    OperatorActionRecord,
    RecurringDefinitionId,
    RecurringExecutionId,
    RecurringExecutionRecord,
    RecurringExecutionStatus,
    RecurringReportDefinition,
    ReportRunLabel,
    ResolvedPeriodWindow,
    RunTriggerKind,
    SourceRefreshStatus,
)
from workora_engine.services.reporting.recurring_refresh import SourceRefreshManager
from workora_engine.services.reporting.recurring_schedule import (
    compute_due_occurrences,
    compute_next_occurrence,
    resolve_reporting_period,
)
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    assert_registry_context_match,
    resolve_tenant_registry_root,
)

_logger = get_logger("reporting.recurring")

_TERMINAL_CLEANUP_STATUSES = frozenset(
    {
        RecurringExecutionStatus.COMPLETED,
        RecurringExecutionStatus.COMPLETED_WITH_WARNINGS,
        RecurringExecutionStatus.FAILED,
        RecurringExecutionStatus.CANCELLED,
        RecurringExecutionStatus.SKIPPED,
        RecurringExecutionStatus.EXPIRED,
    }
)


def _write_json(base_dir: Path, rel: str, payload: Any) -> None:
    target = resolve_safe_path(base_dir, rel)
    with storage_lifecycle_lock(base_dir, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=target.parent, prefix=".rbirec_", delete=False
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                safe_unlink_under_root(base_dir, tmp_path)
            raise InfrastructureError(
                f"Failed persisting recurring state: {type(exc).__name__}",
                code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
            ) from exc


def _serialize_definition(defn: RecurringReportDefinition) -> dict[str, Any]:
    payload = defn.to_dict()
    if defn.custom_period_start is not None:
        payload["custom_period_start"] = defn.custom_period_start.isoformat()
    if defn.custom_period_end is not None:
        payload["custom_period_end"] = defn.custom_period_end.isoformat()
    return payload


def _serialize_execution(rec: RecurringExecutionRecord) -> dict[str, Any]:
    payload = rec.to_dict()
    payload["operator_actions"] = [
        {
            "timestamp": a.timestamp.isoformat(),
            "actor": a.actor,
            "action": a.action,
            "reason": a.reason,
            "recurring_id": a.recurring_id,
            "execution_id": a.execution_id,
        }
        for a in rec.operator_actions
    ]
    return payload


class ExecutionLockManager:
    """Local thread-safe lock table with TTL expiry & concurrency caps (no Redis/brokers)."""

    def __init__(
        self,
        *,
        max_active_executions: int = 8,
        max_per_customer: int = 2,
        default_ttl_seconds: int = 600,
    ) -> None:
        self._lock = threading.RLock()
        self._max_active = max_active_executions
        self._max_per_customer = max_per_customer
        self._ttl = default_ttl_seconds
        # key -> (holder_exec_id, tenant_id, expires_at_monotonic)
        self._locks: dict[str, tuple[str, str, float]] = {}

    def _evict_expired(self, now_m: float) -> None:
        expired = [k for k, (_h, _t, exp) in self._locks.items() if exp <= now_m]
        for k in expired:
            del self._locks[k]

    def acquire(self, lock_key: str, execution_id: str, tenant_id: str) -> None:
        now_m = time.monotonic()
        with self._lock:
            self._evict_expired(now_m)
            if lock_key in self._locks:
                holder = self._locks[lock_key][0]
                if holder != execution_id:
                    raise ProcessingError(
                        f"Execution lock '{lock_key}' already held by '{holder}'.",
                        code=ErrorCode.DUPLICATE_EXECUTION,
                    )
                return
            if len(self._locks) >= self._max_active:
                raise ProcessingError(
                    f"Global max_active_executions ({self._max_active}) reached.",
                    code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                )
            cust_count = sum(1 for (_h, t, _e) in self._locks.values() if t == tenant_id)
            if cust_count >= self._max_per_customer:
                raise ProcessingError(
                    f"Per-customer max concurrency ({self._max_per_customer}) reached.",
                    code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                )
            self._locks[lock_key] = (execution_id, tenant_id, now_m + self._ttl)

    def release(self, lock_key: str, execution_id: str) -> None:
        with self._lock:
            cur = self._locks.get(lock_key)
            if cur is not None and cur[0] == execution_id:
                del self._locks[lock_key]

    def active_count(self, *, tenant_id: str | None = None) -> int:
        with self._lock:
            self._evict_expired(time.monotonic())
            if tenant_id is not None:
                return sum(1 for (_h, t, _e) in self._locks.values() if t == tenant_id)
            return len(self._locks)


def make_occurrence_id(
    recurring_id: str,
    scheduled_for_utc: datetime,
    *,
    tenant_id: str,
) -> str:
    """Return a deterministic tenant-scoped occurrence identifier."""
    safe_tid = validate_identifier(tenant_id, label="tenant_id")
    digest = canonical_sha256(
        {
            "tenant_id": safe_tid,
            "id": recurring_id,
            "ts": scheduled_for_utc.astimezone(UTC).isoformat(),
        }
    )
    return f"occ_{digest[:24]}"


class RecurringExecutionService:
    """Tenant-bound recurring planner, idempotent execution, recovery & operator controls."""

    def __init__(
        self,
        *,
        context: TenantExecutionContext,
        refresh_manager: SourceRefreshManager | None = None,
        lock_manager: ExecutionLockManager | None = None,
        retry_config: RetryConfig | None = None,
        persist_dir: Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._defs: dict[tuple[str, str, int], RecurringReportDefinition] = {}
        self._execs: dict[str, RecurringExecutionRecord] = {}
        self._by_occurrence: dict[str, str] = {}
        self._cancelled: set[str] = set()
        self._refresh = refresh_manager or SourceRefreshManager()
        self._locks = lock_manager or ExecutionLockManager()
        self._retry_cfg = retry_config or RetryConfig(
            max_retries=2,
            base_delay_seconds=0.05,
            max_delay_seconds=0.5,
            jitter_ratio=0.1,
            retry_window_seconds=30.0,
        )
        self._hydration_status = HydrationStatus()
        self._context, self._persist_root = resolve_tenant_registry_root(
            persist_dir,
            context,
            subdir="registry/reporting_recurring",
            label="RecurringExecutionService",
        )
        if self._persist_root is not None:
            self._load_from_disk()

    @property
    def hydration_status(self) -> HydrationStatus:
        return self._hydration_status

    @property
    def context(self) -> TenantExecutionContext:
        return self._context

    @property
    def tenant_id(self) -> str:
        return self._context.tenant_id

    def _assert_tenant_id(self, supplied_tenant_id: str | None, *, action: str) -> str:
        if supplied_tenant_id is not None and supplied_tenant_id != self._context.tenant_id:
            raise SecurityError(
                f"Cross-tenant {action} denied by RecurringExecutionService.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        return self._context.tenant_id

    def _load_from_disk(self) -> None:
        if self._persist_root is None:
            return
        loaded = 0
        malformed = 0
        mismatched = 0
        persistence_errors = 0
        defs_dir = self._persist_root / "definitions"
        if defs_dir.exists() and not defs_dir.is_symlink():
            for path in sorted(defs_dir.glob("*.json")):
                if path.is_symlink():
                    mismatched += 1
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        malformed += 1
                        continue
                    defn = recurring_definition_from_dict(raw)
                    if defn.tenant_id != self._context.tenant_id:
                        mismatched += 1
                        continue
                    self._defs[
                        (self._context.tenant_id, defn.recurring_id.value, defn.version)
                    ] = defn
                    loaded += 1
                except OSError:
                    persistence_errors += 1
                    continue
                except (ValueError, KeyError, TypeError, ProcessingError, SecurityError):
                    malformed += 1
                    continue

        execs_dir = self._persist_root / "executions"
        if execs_dir.exists() and not execs_dir.is_symlink():
            for path in sorted(execs_dir.glob("*.json")):
                if path.is_symlink():
                    mismatched += 1
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        malformed += 1
                        continue
                    rec = recurring_execution_from_dict(raw)
                    if rec.tenant_id != self._context.tenant_id:
                        mismatched += 1
                        continue
                    self._execs[rec.execution_id.value] = rec
                    self._by_occurrence[rec.occurrence_id] = rec.execution_id.value
                    if rec.status is RecurringExecutionStatus.CANCELLED:
                        self._cancelled.add(rec.execution_id.value)
                    loaded += 1
                except OSError:
                    persistence_errors += 1
                    continue
                except (ValueError, KeyError, TypeError, ProcessingError, SecurityError):
                    malformed += 1
                    continue
        self._hydration_status = HydrationStatus(
            loaded_count=loaded,
            skipped_malformed_count=malformed,
            quarantined_mismatched_count=mismatched,
            persistence_error_count=persistence_errors,
        )
        log_degraded_hydration("reporting.recurring", self._hydration_status)

    def _save_def(self, defn: RecurringReportDefinition) -> RecurringReportDefinition:
        if self._persist_root is not None:
            _write_json(
                self._persist_root,
                f"definitions/{defn.recurring_id.value}_v{defn.version}.json",
                _serialize_definition(defn),
            )
        self._defs[(self._context.tenant_id, defn.recurring_id.value, defn.version)] = defn
        return defn

    def _save_exec(self, rec: RecurringExecutionRecord) -> RecurringExecutionRecord:
        if self._persist_root is not None:
            _write_json(
                self._persist_root,
                f"executions/{rec.execution_id.value}.json",
                _serialize_execution(rec),
            )
        self._execs[rec.execution_id.value] = rec
        self._by_occurrence[rec.occurrence_id] = rec.execution_id.value
        return rec

    def register_definition(
        self, definition: RecurringReportDefinition
    ) -> RecurringReportDefinition:
        self._assert_tenant_id(definition.tenant_id, action="register_definition")
        with self._lock:
            key = (self._context.tenant_id, definition.recurring_id.value, definition.version)
            if key in self._defs:
                existing = self._defs[key]
                if existing.definition_fingerprint() != definition.definition_fingerprint():
                    raise DataError(
                        f"Recurring definition '{key[1]}@v{key[2]}' already exists with "
                        "different content.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                    )
                return existing
            return self._save_def(definition)

    def get_definition(
        self,
        recurring_id: RecurringDefinitionId | str,
        *,
        tenant_id: str | None = None,
        version: int | None = None,
        context: TenantExecutionContext | None = None,
    ) -> RecurringReportDefinition:
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="get_definition")
        rid = (
            recurring_id.value
            if isinstance(recurring_id, RecurringDefinitionId)
            else recurring_id
        )
        with self._lock:
            if version is not None:
                rec = self._defs.get((bound_tid, rid, version))
                if rec is None:
                    raise DataError(
                        f"Recurring definition '{rid}@v{version}' not found.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                    )
            else:
                matches = [
                    d
                    for (k_tid, k_id, _v), d in self._defs.items()
                    if k_tid == bound_tid and k_id == rid
                ]
                if not matches:
                    raise DataError(
                        f"Recurring definition '{rid}' not found.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                    )
                matches.sort(key=lambda d: d.version, reverse=True)
                rec = matches[0]
            if rec.tenant_id != bound_tid:
                raise SecurityError(
                    "Tenant isolation violation accessing recurring definition.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            return rec

    def plan_due_runs(
        self,
        *,
        now_utc: datetime,
        tenant_id: str | None = None,
        context: TenantExecutionContext | None = None,
    ) -> tuple[RecurringExecutionRecord, ...]:
        """Idempotently create execution records for due/missed occurrences for this tenant."""
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="plan_due_runs")
        created: list[RecurringExecutionRecord] = []
        with self._lock:
            latest_map: dict[str, RecurringReportDefinition] = {}
            for (k_tid, k_id, _k_ver), d in self._defs.items():
                if k_tid != bound_tid or d.tenant_id != bound_tid:
                    continue
                cur = latest_map.get(k_id)
                if cur is None or d.version > cur.version:
                    latest_map[k_id] = d

            for defn in sorted(latest_map.values(), key=lambda x: x.recurring_id.value):
                if not defn.enabled or not defn.schedule.enabled or defn.schedule.paused:
                    continue
                to_run, skipped = compute_due_occurrences(
                    defn.schedule,
                    now_utc=now_utc,
                    since_utc=defn.schedule.last_run_utc,
                )
                for sk_ts in skipped:
                    occ = make_occurrence_id(
                        defn.recurring_id.value, sk_ts, tenant_id=bound_tid
                    )
                    if occ in self._by_occurrence:
                        continue
                    pw = resolve_reporting_period(
                        defn.period_policy,
                        sk_ts,
                        timezone_name=defn.schedule.timezone_name,
                        fiscal_year_start_month=defn.fiscal_year_start_month,
                        rolling_days=defn.rolling_days,
                        custom_start=defn.custom_period_start,
                        custom_end=defn.custom_period_end,
                    )
                    sk_rec = RecurringExecutionRecord(
                        execution_id=RecurringExecutionId.generate(),
                        occurrence_id=occ,
                        recurring_id=defn.recurring_id,
                        recurring_version=defn.version,
                        tenant_id=bound_tid,
                        customer_ref=defn.customer_ref,
                        trigger_kind=RunTriggerKind.SCHEDULED,
                        run_label=ReportRunLabel.ORIGINAL_SCHEDULED,
                        scheduled_for_utc=sk_ts,
                        resolved_period=pw,
                        status=RecurringExecutionStatus.SKIPPED,
                        failure_message=(
                            f"Skipped per policy {defn.schedule.missed_run_policy.value}."
                        ),
                    )
                    created.append(self._save_exec(sk_rec))

                for run_ts in to_run:
                    occ = make_occurrence_id(
                        defn.recurring_id.value, run_ts, tenant_id=bound_tid
                    )
                    if occ in self._by_occurrence:
                        continue
                    pw = resolve_reporting_period(
                        defn.period_policy,
                        run_ts,
                        timezone_name=defn.schedule.timezone_name,
                        fiscal_year_start_month=defn.fiscal_year_start_month,
                        rolling_days=defn.rolling_days,
                        custom_start=defn.custom_period_start,
                        custom_end=defn.custom_period_end,
                    )
                    src_states = self._refresh.check_required_sources(
                        bound_tid, defn.required_sources
                    )
                    if (
                        defn.schedule.missed_run_policy
                        is MissedRunPolicy.REQUIRE_OPERATOR_REVIEW
                        and len(to_run) > 1
                    ):
                        status = RecurringExecutionStatus.WAITING_FOR_APPROVAL
                    elif any(st is SourceRefreshStatus.MISSING for st in src_states.values()):
                        status = RecurringExecutionStatus.WAITING_FOR_DATA
                    elif any(
                        st in {SourceRefreshStatus.INVALID, SourceRefreshStatus.INCOMPLETE}
                        for st in src_states.values()
                    ):
                        status = RecurringExecutionStatus.BLOCKED
                    else:
                        status = RecurringExecutionStatus.READY

                    rec = RecurringExecutionRecord(
                        execution_id=RecurringExecutionId.generate(),
                        occurrence_id=occ,
                        recurring_id=defn.recurring_id,
                        recurring_version=defn.version,
                        tenant_id=bound_tid,
                        customer_ref=defn.customer_ref,
                        trigger_kind=RunTriggerKind.SCHEDULED,
                        run_label=ReportRunLabel.ORIGINAL_SCHEDULED,
                        scheduled_for_utc=run_ts,
                        resolved_period=pw,
                        status=status,
                    )
                    created.append(self._save_exec(rec))

                last_seen = (
                    max(to_run + skipped) if (to_run or skipped) else defn.schedule.last_run_utc
                )
                if last_seen is not None:
                    nxt = compute_next_occurrence(defn.schedule, after_utc=last_seen)
                    upd_sched = replace(
                        defn.schedule, last_run_utc=last_seen, next_run_utc=nxt
                    )
                    upd_def = replace(defn, schedule=upd_sched, updated_at=utc_now())
                    self._save_def(upd_def)
        return tuple(created)

    def execute_run(
        self,
        execution_id: RecurringExecutionId | str,
        *,
        tenant_id: str | None = None,
        stages: Sequence[tuple[str, Callable[[RecurringExecutionRecord], None], bool]],
        sleep_fn: Callable[[float], None] = time.sleep,
        timeout_seconds: float = 300.0,
        context: TenantExecutionContext | None = None,
    ) -> RecurringExecutionRecord:
        """Execute stages with tenant-scoped lock, checkpoint resume & bounded retries."""
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="execute_run")
        eid = execution_id.value if isinstance(execution_id, RecurringExecutionId) else execution_id
        with self._lock:
            rec = self._execs.get(eid)
            if rec is None:
                raise DataError(
                    f"Execution '{eid}' not found.", code=ErrorCode.SOURCE_NOT_FOUND
                )
            if rec.tenant_id != bound_tid:
                raise SecurityError(
                    "Tenant isolation violation executing run.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            if eid in self._cancelled:
                rec = replace(
                    rec, status=RecurringExecutionStatus.CANCELLED, updated_at=utc_now()
                )
                return self._save_exec(rec)

        lock_key = f"{bound_tid}:{rec.recurring_id.value}:{rec.resolved_period.label}"
        self._locks.acquire(lock_key, eid, bound_tid)
        try:
            rec = replace(rec, status=RecurringExecutionStatus.RUNNING, updated_at=utc_now())
            with self._lock:
                self._save_exec(rec)

            completed = list(rec.completed_stages)
            durations = dict(rec.stage_durations_ms)
            total_retries = rec.retry_count
            deadline = time.monotonic() + timeout_seconds

            for stage_name, fn, retryable in stages:
                if stage_name in completed:
                    continue
                if eid in self._cancelled:
                    rec = replace(
                        rec,
                        status=RecurringExecutionStatus.CANCELLED,
                        completed_stages=tuple(completed),
                        stage_durations_ms=durations,
                        retry_count=total_retries,
                        updated_at=utc_now(),
                    )
                    with self._lock:
                        return self._save_exec(rec)
                t0 = time.perf_counter()
                try:
                    _val, attempts_used, _hist = execute_with_retry(
                        StageId.DELIVERY_PREPARATION,
                        lambda f=fn, r=rec: f(r),  # type: ignore[misc]
                        stage_retryable=retryable,
                        retry_cfg=self._retry_cfg,
                        max_attempts_cap=self._retry_cfg.max_retries,
                        deadline_monotonic=deadline,
                        cancellation_check=lambda: eid in self._cancelled,
                        sleep_fn=sleep_fn,
                        rng_seed=42,
                    )
                    total_retries += max(0, attempts_used - 1)
                    durations[stage_name] = (time.perf_counter() - t0) * 1000.0
                    completed.append(stage_name)
                    rec = replace(
                        rec,
                        completed_stages=tuple(completed),
                        stage_durations_ms=durations,
                        retry_count=total_retries,
                        updated_at=utc_now(),
                    )
                    with self._lock:
                        self._save_exec(rec)
                except Exception as exc:
                    _cls, err_code, is_retryable = classify_error(exc)
                    durations[stage_name] = (time.perf_counter() - t0) * 1000.0
                    fail_status = (
                        RecurringExecutionStatus.PARTIALLY_COMPLETED
                        if completed
                        else RecurringExecutionStatus.FAILED
                    )
                    rec = replace(
                        rec,
                        status=fail_status,
                        completed_stages=tuple(completed),
                        stage_durations_ms=durations,
                        retry_count=total_retries,
                        failure_code=err_code.value,
                        failure_message=str(exc)[:300],
                        retryable=is_retryable,
                        updated_at=utc_now(),
                    )
                    with self._lock:
                        self._save_exec(rec)
                    return rec

            rec = replace(
                rec,
                status=RecurringExecutionStatus.COMPLETED,
                completed_stages=tuple(completed),
                stage_durations_ms=durations,
                retry_count=total_retries,
                failure_code=None,
                failure_message=None,
                retryable=False,
                updated_at=utc_now(),
            )
            with self._lock:
                self._save_exec(rec)
            ctx = LogContext(
                component="reporting.recurring",
                stage="rbi_recurring_execution",
            )
            _logger.info(
                "RBI-10 recurring execution completed",
                extra=ctx.to_extra(
                    execution_id=rec.execution_id.value,
                    recurring_id=rec.recurring_id.value,
                    status=rec.status.value,
                    retries=rec.retry_count,
                ),
            )
            return rec
        finally:
            self._locks.release(lock_key, eid)

    # --- Audited operator controls ---

    def _audit_op(
        self, actor: str, action: str, reason: str, recurring_id: str, exec_id: str | None = None
    ) -> OperatorActionRecord:
        if not actor.strip() or not reason.strip():
            raise ProcessingError(
                "Operator actions require non-empty actor and reason.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        return OperatorActionRecord(
            timestamp=utc_now(),
            actor=actor.strip(),
            action=action,
            reason=reason.strip(),
            recurring_id=recurring_id,
            execution_id=exec_id,
        )

    def pause_definition(
        self,
        recurring_id: RecurringDefinitionId,
        *,
        tenant_id: str | None = None,
        actor: str,
        reason: str,
        context: TenantExecutionContext | None = None,
    ) -> RecurringReportDefinition:
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="pause_definition")
        self._audit_op(actor, "PAUSE", reason, recurring_id.value)
        with self._lock:
            d = self.get_definition(recurring_id, tenant_id=bound_tid)
            upd = replace(d, schedule=replace(d.schedule, paused=True), updated_at=utc_now())
            return self._save_def(upd)

    def resume_definition(
        self,
        recurring_id: RecurringDefinitionId,
        *,
        tenant_id: str | None = None,
        actor: str,
        reason: str,
        context: TenantExecutionContext | None = None,
    ) -> RecurringReportDefinition:
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="resume_definition")
        self._audit_op(actor, "RESUME", reason, recurring_id.value)
        with self._lock:
            d = self.get_definition(recurring_id, tenant_id=bound_tid)
            upd = replace(d, schedule=replace(d.schedule, paused=False), updated_at=utc_now())
            return self._save_def(upd)

    def trigger_manual_run(
        self,
        recurring_id: RecurringDefinitionId,
        *,
        tenant_id: str | None = None,
        actor: str,
        reason: str,
        as_of_utc: datetime | None = None,
        is_historical_backfill: bool = False,
        custom_period: ResolvedPeriodWindow | None = None,
        parent_execution_id: str | None = None,
        context: TenantExecutionContext | None = None,
    ) -> RecurringExecutionRecord:
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="trigger_manual_run")
        now = as_of_utc or utc_now()
        act = self._audit_op(
            actor,
            "HISTORICAL_BACKFILL" if is_historical_backfill else "MANUAL_RUN",
            reason,
            recurring_id.value,
        )
        with self._lock:
            if parent_execution_id is not None:
                parent_rec = self._execs.get(parent_execution_id)
                if parent_rec is None:
                    raise DataError(
                        "Referenced parent execution was not found in this tenant.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                        customer_message="Referenced parent execution was not found.",
                    )
                if parent_rec.tenant_id != bound_tid:
                    raise SecurityError(
                        "Cross-tenant parent_execution_id denied.",
                        code=ErrorCode.ACCESS_VIOLATION,
                        customer_message="Access denied.",
                    )
            d = self.get_definition(recurring_id, tenant_id=bound_tid)
            pw = custom_period or resolve_reporting_period(
                d.period_policy,
                now,
                timezone_name=d.schedule.timezone_name,
                fiscal_year_start_month=d.fiscal_year_start_month,
                rolling_days=d.rolling_days,
                custom_start=d.custom_period_start,
                custom_end=d.custom_period_end,
            )
            exec_id = RecurringExecutionId.generate()
            occ = f"manual_{bound_tid}_{exec_id.value[6:18]}"
            rec = RecurringExecutionRecord(
                execution_id=exec_id,
                occurrence_id=occ,
                recurring_id=d.recurring_id,
                recurring_version=d.version,
                tenant_id=bound_tid,
                customer_ref=d.customer_ref,
                trigger_kind=(
                    RunTriggerKind.HISTORICAL_BACKFILL
                    if is_historical_backfill
                    else RunTriggerKind.MANUAL
                ),
                run_label=(
                    ReportRunLabel.HISTORICAL_BACKFILL
                    if is_historical_backfill
                    else ReportRunLabel.MANUAL_RERUN
                ),
                scheduled_for_utc=now,
                resolved_period=pw,
                status=RecurringExecutionStatus.READY,
                parent_execution_id=parent_execution_id,
                operator_actions=(replace(act, execution_id=exec_id.value),),
            )
            return self._save_exec(rec)

    def cancel_execution(
        self,
        execution_id: RecurringExecutionId | str,
        *,
        tenant_id: str | None = None,
        actor: str,
        reason: str,
        context: TenantExecutionContext | None = None,
    ) -> RecurringExecutionRecord:
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="cancel_execution")
        eid = execution_id.value if isinstance(execution_id, RecurringExecutionId) else execution_id
        with self._lock:
            rec = self._execs.get(eid)
            if rec is None:
                raise DataError(f"Execution '{eid}' not found.", code=ErrorCode.SOURCE_NOT_FOUND)
            if rec.tenant_id != bound_tid:
                raise SecurityError(
                    "Tenant isolation violation cancelling execution.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            act = self._audit_op(actor, "CANCEL", reason, rec.recurring_id.value, eid)
            upd = replace(
                rec,
                status=RecurringExecutionStatus.CANCELLED,
                operator_actions=rec.operator_actions + (act,),
                updated_at=utc_now(),
            )
            saved = self._save_exec(upd)
            self._cancelled.add(eid)
            return saved

    def get_execution(
        self,
        execution_id: RecurringExecutionId | str,
        *,
        tenant_id: str | None = None,
        context: TenantExecutionContext | None = None,
    ) -> RecurringExecutionRecord:
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="get_execution")
        eid = execution_id.value if isinstance(execution_id, RecurringExecutionId) else execution_id
        with self._lock:
            rec = self._execs.get(eid)
            if rec is None:
                raise DataError(f"Execution '{eid}' not found.", code=ErrorCode.SOURCE_NOT_FOUND)
            if rec.tenant_id != bound_tid:
                raise SecurityError(
                    "Tenant isolation violation reading execution.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            return rec

    def list_executions(
        self,
        *,
        tenant_id: str | None = None,
        context: TenantExecutionContext | None = None,
    ) -> tuple[RecurringExecutionRecord, ...]:
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="list_executions")
        with self._lock:
            return tuple(
                sorted(
                    (e for e in self._execs.values() if e.tenant_id == bound_tid),
                    key=lambda x: x.created_at,
                )
            )

    def cleanup_executions(
        self,
        *,
        older_than: datetime,
        tenant_id: str | None = None,
        statuses: frozenset[RecurringExecutionStatus] = _TERMINAL_CLEANUP_STATUSES,
        context: TenantExecutionContext | None = None,
    ) -> tuple[str, ...]:
        """Remove old terminal execution records strictly within this tenant's partition."""
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="cleanup_executions")
        removed: list[str] = []
        with self._lock:
            for eid, rec in list(self._execs.items()):
                if rec.tenant_id != bound_tid:
                    continue
                if rec.status not in statuses or rec.updated_at >= older_than:
                    continue
                if self._persist_root is not None:
                    target = resolve_safe_path(self._persist_root, f"executions/{eid}.json")
                    _removed, errors = safe_unlink_under_root(self._persist_root, target)
                    if errors:
                        continue
                del self._execs[eid]
                self._by_occurrence.pop(rec.occurrence_id, None)
                self._cancelled.discard(eid)
                removed.append(eid)
        return tuple(removed)

    def get_diagnostics(
        self,
        *,
        tenant_id: str | None = None,
        now_utc: datetime | None = None,
        context: TenantExecutionContext | None = None,
    ) -> dict[str, Any]:
        assert_registry_context_match(
            self._context, context, label="RecurringExecutionService"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="get_diagnostics")
        now = now_utc or utc_now()
        with self._lock:
            execs = [e for e in self._execs.values() if e.tenant_id == bound_tid]
            overdue = [
                e.execution_id.value
                for e in execs
                if e.status
                in {
                    RecurringExecutionStatus.DUE,
                    RecurringExecutionStatus.READY,
                    RecurringExecutionStatus.WAITING_FOR_DATA,
                }
                and (now - e.scheduled_for_utc) > timedelta(hours=24)
            ]
            return {
                "total_executions": len(execs),
                "failed_count": sum(
                    1 for e in execs if e.status is RecurringExecutionStatus.FAILED
                ),
                "blocked_count": sum(
                    1
                    for e in execs
                    if e.status
                    in {
                        RecurringExecutionStatus.BLOCKED,
                        RecurringExecutionStatus.WAITING_FOR_DATA,
                    }
                ),
                "overdue_execution_ids": overdue,
                "active_locks": self._locks.active_count(tenant_id=bound_tid),
            }
