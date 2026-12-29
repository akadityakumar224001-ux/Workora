"""Unit tests for RBI-10 scheduling, DST, leap year, missed runs, periods & refresh impact."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from workora_engine.core.exceptions import ProcessingError
from workora_engine.services.reporting import (
    DependencyVersionPolicy,
    MissedRunPolicy,
    RecurrenceType,
    RecurringDefinitionId,
    RecurringReportDefinition,
    ReportingPeriodPolicy,
    ScheduleDefinition,
    ScheduleId,
    SourceRefreshManager,
    SourceRefreshStatus,
    SourceVersionRecord,
    assess_dependency_impact,
    compute_due_occurrences,
    compute_next_occurrence,
    resolve_reporting_period,
)


def _def(
    *,
    name: str = "monthly_fin",
    sources: tuple[str, ...] = ("gl",),
    metrics: dict[str, str] | None = None,
    dep_pol: DependencyVersionPolicy = DependencyVersionPolicy.PINNED_VERSION,
) -> RecurringReportDefinition:
    return RecurringReportDefinition(
        recurring_id=RecurringDefinitionId.generate(),
        name=name,
        tenant_id="tenant_a",
        customer_ref="acme",
        template_id="rbi_finance_profitability",
        template_version="1.0.0",
        config_ref="rtpl_1@cv1",
        required_sources=sources,
        metric_versions=metrics or {"net_revenue": "1.0.0"},
        dependency_policy=dep_pol,
        schedule=ScheduleDefinition(
            schedule_id=ScheduleId.generate(),
            recurrence_type=RecurrenceType.MONTHLY,
            start_date=date(2026, 1, 1),
            day_of_month=31,
            execution_time="06:00",
            timezone_name="Asia/Kolkata",
        ),
    )


def test_scheduling_month_end_leap_year_dst_and_missed_run_policies() -> None:
    # Month-end clamping: 31st -> Feb 28 (2026 non-leap) and Feb 29 (2024 leap)!
    s_non_leap = ScheduleDefinition(
        schedule_id=ScheduleId.generate(),
        recurrence_type=RecurrenceType.MONTHLY,
        start_date=date(2026, 1, 31),
        day_of_month=31,
        execution_time="09:00",
        timezone_name="UTC",
    )
    nxt_jan = compute_next_occurrence(s_non_leap)
    assert nxt_jan == datetime(2026, 1, 31, 9, 0, tzinfo=UTC)
    nxt_feb = compute_next_occurrence(s_non_leap, after_utc=nxt_jan)
    assert nxt_feb == datetime(2026, 2, 28, 9, 0, tzinfo=UTC)

    s_leap = ScheduleDefinition(
        schedule_id=ScheduleId.generate(),
        recurrence_type=RecurrenceType.MONTHLY,
        start_date=date(2024, 1, 31),
        day_of_month=31,
        execution_time="09:00",
        timezone_name="UTC",
    )
    assert compute_next_occurrence(
        s_leap, after_utc=datetime(2024, 1, 31, 9, 0, tzinfo=UTC)
    ) == datetime(2024, 2, 29, 9, 0, tzinfo=UTC)

    # DST transition check in America/New_York (EST -5 -> EDT -4 after 2026-03-08).
    s_dst = ScheduleDefinition(
        schedule_id=ScheduleId.generate(),
        recurrence_type=RecurrenceType.DAILY,
        start_date=date(2026, 3, 7),
        execution_time="09:00",
        timezone_name="America/New_York",
    )
    d1 = compute_next_occurrence(s_dst)
    assert d1 == datetime(2026, 3, 7, 14, 0, tzinfo=UTC)  # EST (-5)
    d2 = compute_next_occurrence(s_dst, after_utc=datetime(2026, 3, 8, 12, 0, tzinfo=UTC))
    assert d2 == datetime(2026, 3, 8, 13, 0, tzinfo=UTC)  # EDT (-4)

    # Weekly & Quarterly & invalid timezone/time rejected!
    s_wk = ScheduleDefinition(
        schedule_id=ScheduleId.generate(),
        recurrence_type=RecurrenceType.WEEKLY,
        start_date=date(2026, 1, 5),  # Monday
        weekdays=(0, 3),
        execution_time="08:00",
    )
    assert compute_next_occurrence(
        s_wk, after_utc=datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
    ) == datetime(2026, 1, 8, 8, 0, tzinfo=UTC)

    with pytest.raises(ProcessingError):
        ScheduleDefinition(
            schedule_id=ScheduleId.generate(),
            recurrence_type=RecurrenceType.DAILY,
            start_date=date(2026, 1, 1),
            timezone_name="Invalid/Zone",
        )

    # Missed-run policies over 3 missed daily runs.
    for pol, exp_run, exp_skip in (
        (MissedRunPolicy.SKIP_MISSED, 0, 3),
        (MissedRunPolicy.RUN_LATEST_ONLY, 1, 2),
        (MissedRunPolicy.RUN_MISSED_ONCE, 1, 2),
        (MissedRunPolicy.REQUIRE_OPERATOR_REVIEW, 3, 0),
    ):
        sd = ScheduleDefinition(
            schedule_id=ScheduleId.generate(),
            recurrence_type=RecurrenceType.DAILY,
            start_date=date(2026, 1, 1),
            execution_time="06:00",
            missed_run_policy=pol,
        )
        run_l, skip_l = compute_due_occurrences(
            sd, now_utc=datetime(2026, 1, 3, 12, 0, tzinfo=UTC)
        )
        assert len(run_l) == exp_run and len(skip_l) == exp_skip


def test_reporting_periods_fiscal_tz_and_partial_flags() -> None:
    # 2026-03-31 23:30 UTC is 2026-04-01 05:00 IST -> previous month is 2026-03!
    p_m = resolve_reporting_period(
        ReportingPeriodPolicy.PREVIOUS_COMPLETE_MONTH,
        datetime(2026, 3, 31, 23, 30, tzinfo=UTC),
        timezone_name="Asia/Kolkata",
    )
    assert p_m.label == "2026-03" and p_m.is_partial is False

    p_q = resolve_reporting_period(
        ReportingPeriodPolicy.PREVIOUS_COMPLETE_QUARTER,
        datetime(2026, 4, 15, 10, 0, tzinfo=UTC),
    )
    assert p_q.label == "2026-Q1"

    p_mtd = resolve_reporting_period(
        ReportingPeriodPolicy.MTD,
        datetime(2026, 5, 10, 10, 0, tzinfo=UTC),
    )
    assert p_mtd.is_partial is True

    p_fy = resolve_reporting_period(
        ReportingPeriodPolicy.PREVIOUS_COMPLETE_YEAR,
        datetime(2026, 4, 5, 10, 0, tzinfo=UTC),
        fiscal_year_start_month=4,
    )
    assert p_fy.label == "FY2025"
    assert p_fy.start_date == date(2025, 4, 1) and p_fy.end_date == date(2026, 3, 31)


def test_source_refresh_content_checksums_and_impact_analysis() -> None:
    mgr = SourceRefreshManager()
    d = _def(sources=("sales_gl",), metrics={"net_revenue": "1.0.0"})

    e1, m1 = mgr.record_source(
        SourceVersionRecord("sales_gl", 1, "a" * 64, "tenant_a", period_label="2026-01"),
        recurring_definitions=(d,),
    )
    assert e1.status is SourceRefreshStatus.NEW
    assert m1.affected_recurring_ids == (d.recurring_id.value,)

    # Identical checksum = UNCHANGED even if version number bumps!
    e2, _ = mgr.record_source(
        SourceVersionRecord("sales_gl", 2, "a" * 64, "tenant_a", period_label="2026-01"),
        recurring_definitions=(d,),
    )
    assert e2.status is SourceRefreshStatus.UNCHANGED
    assert len(mgr.get_history("tenant_a", "sales_gl")) == 1

    # Different checksum with replaces_version = REPLACED; history preserved!
    e3, _ = mgr.record_source(
        SourceVersionRecord(
            "sales_gl", 2, "b" * 64, "tenant_a", period_label="2026-01", replaces_version=1
        ),
        recurring_definitions=(d,),
    )
    assert e3.status is SourceRefreshStatus.REPLACED
    assert len(mgr.get_history("tenant_a", "sales_gl")) == 2

    # Missing/outdated detection.
    states = mgr.check_required_sources(
        "tenant_a", ("sales_gl", "missing_src"), expected_period="2026-02"
    )
    assert states["sales_gl"] is SourceRefreshStatus.OUTDATED
    assert states["missing_src"] is SourceRefreshStatus.MISSING

    # Metric update requires explicit upgrade for PINNED_VERSION definitions!
    impact = assess_dependency_impact(
        (d,), trigger_kind="METRIC", trigger_ref="net_revenue", tenant_id="tenant_a"
    )
    assert d.recurring_id.value in impact.affected_recurring_ids
    assert d.recurring_id.value in impact.requires_explicit_update
