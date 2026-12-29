"""Integration tests for RBI-10 planner, locks, E8 retries, recovery & operator controls."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.services.reporting import (
    ExecutionLockManager,
    RecurrenceType,
    RecurringDefinitionId,
    RecurringExecutionRecord,
    RecurringExecutionService,
    RecurringExecutionStatus,
    RecurringReportDefinition,
    ReportingPeriodPolicy,
    ReportRunLabel,
    ScheduleDefinition,
    ScheduleId,
    SourceRefreshManager,
    SourceVersionRecord,
)
from workora_engine.storage import TenantExecutionContext

_REC_CTX_A = TenantExecutionContext(
    tenant_id="tenant_a", org_id="org_a", actor_id="pytest", verified_by_auth_layer=True
)


def test_planner_idempotency_retry_recovery_locks_and_operator_controls(
    tmp_path: Path,
) -> None:
    refresh = SourceRefreshManager()
    locks = ExecutionLockManager(
        max_active_executions=2, max_per_customer=1, default_ttl_seconds=60
    )
    svc = RecurringExecutionService(
        context=_REC_CTX_A,
        refresh_manager=refresh,
        lock_manager=locks,
        persist_dir=tmp_path / "ws",
    )
    defn = RecurringReportDefinition(
        recurring_id=RecurringDefinitionId.generate(),
        name="daily_ops",
        tenant_id="tenant_a",
        customer_ref="acme",
        template_id="rbi_data_quality_reconciliation",
        template_version="1.0.0",
        config_ref="rtpl_1@cv1",
        required_sources=("ops_csv",),
        period_policy=ReportingPeriodPolicy.PREVIOUS_DAY,
        schedule=ScheduleDefinition(
            schedule_id=ScheduleId.generate(),
            recurrence_type=RecurrenceType.DAILY,
            start_date=date(2026, 1, 1),
            execution_time="06:00",
            timezone_name="UTC",
        ),
    )
    svc.register_definition(defn)

    # Tenant isolation on definition read!
    with pytest.raises(SecurityError) as exc_ten:
        svc.get_definition(defn.recurring_id, tenant_id="tenant_b")
    assert exc_ten.value.code is ErrorCode.ACCESS_VIOLATION

    # Missing source marks planned run as WAITING_FOR_DATA!
    planned = svc.plan_due_runs(now_utc=datetime(2026, 1, 1, 7, 0, tzinfo=UTC))
    assert len(planned) == 1
    assert planned[0].status is RecurringExecutionStatus.WAITING_FOR_DATA

    # Duplicate scheduler invocation creates ZERO duplicate executions!
    dup = svc.plan_due_runs(now_utc=datetime(2026, 1, 1, 7, 5, tzinfo=UTC))
    assert dup == ()

    # Add valid source and plan next day -> READY!
    refresh.record_source(SourceVersionRecord("ops_csv", 1, "a" * 64, "tenant_a"))
    day2 = svc.plan_due_runs(now_utc=datetime(2026, 1, 2, 7, 0, tzinfo=UTC))
    assert len(day2) == 1 and day2[0].status is RecurringExecutionStatus.READY

    # Transient retry succeeds on 2nd attempt via E8 execute_with_retry; permanent does not retry!
    calls = {"s1": 0, "s2": 0}

    def _s1(_r: RecurringExecutionRecord) -> None:
        calls["s1"] += 1
        if calls["s1"] == 1:
            raise InfrastructureError("Temporary flake", code=ErrorCode.STORAGE_UNAVAILABLE)

    def _s2(_r: RecurringExecutionRecord) -> None:
        calls["s2"] += 1
        raise DataError("Permanent validation error", code=ErrorCode.RECONCILIATION_MISMATCH)

    part = svc.execute_run(
        day2[0].execution_id,
        tenant_id="tenant_a",
        stages=(("ingest", _s1, True), ("reconcile", _s2, True)),
        sleep_fn=lambda _s: None,
    )
    assert calls["s1"] == 2  # retried transient error once!
    assert calls["s2"] == 1  # permanent error NOT retried!
    assert part.status is RecurringExecutionStatus.PARTIALLY_COMPLETED
    assert part.completed_stages == ("ingest",)
    assert part.retry_count == 1

    # Resume skips already-completed stage 'ingest' cleanly!
    resumed_calls = {"s1": 0, "s2": 0}

    def _s1_noop(_r: RecurringExecutionRecord) -> None:
        resumed_calls["s1"] += 1

    def _s2_ok(_r: RecurringExecutionRecord) -> None:
        resumed_calls["s2"] += 1

    done = svc.execute_run(
        day2[0].execution_id,
        tenant_id="tenant_a",
        stages=(("ingest", _s1_noop, True), ("reconcile", _s2_ok, True)),
    )
    assert resumed_calls["s1"] == 0 and resumed_calls["s2"] == 1
    assert done.status is RecurringExecutionStatus.COMPLETED

    # Pause & resume + audited manual backfill!
    svc.pause_definition(defn.recurring_id, tenant_id="tenant_a", actor="ops", reason="Maintenance")
    assert svc.plan_due_runs(now_utc=datetime(2026, 1, 5, 7, 0, tzinfo=UTC)) == ()
    svc.resume_definition(defn.recurring_id, tenant_id="tenant_a", actor="ops", reason="Done")

    backfill = svc.trigger_manual_run(
        defn.recurring_id,
        tenant_id="tenant_a",
        actor="analyst",
        reason="Historical restatement",
        is_historical_backfill=True,
        parent_execution_id=done.execution_id.value,
    )
    assert backfill.run_label is ReportRunLabel.HISTORICAL_BACKFILL
    assert backfill.parent_execution_id == done.execution_id.value
    assert len(backfill.operator_actions) == 1

    # Cancel prevents execution & records audit!
    cancelled = svc.cancel_execution(
        backfill.execution_id, tenant_id="tenant_a", actor="ops", reason="Superseded"
    )
    assert cancelled.status is RecurringExecutionStatus.CANCELLED

    # Per-customer lock concurrency enforcement!
    locks.acquire("k1", "e1", "tenant_x")
    with pytest.raises(ProcessingError) as exc_dup:
        locks.acquire("k1", "e2", "tenant_x")
    assert exc_dup.value.code is ErrorCode.DUPLICATE_EXECUTION
    with pytest.raises(ProcessingError) as exc_lim:
        locks.acquire("k2", "e2", "tenant_x")
    assert exc_lim.value.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED
    locks.release("k1", "e1")

    diag = svc.get_diagnostics(
        tenant_id="tenant_a", now_utc=datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
    )
    assert diag["total_executions"] >= 3
    assert diag["active_locks"] == 0
