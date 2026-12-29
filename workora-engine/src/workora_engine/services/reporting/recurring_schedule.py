"""Timezone/DST-aware recurrence scheduling & reporting period resolution (RBI-10)."""

from __future__ import annotations

import calendar
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from workora_engine.services.reporting.recurring_models import (
    MissedRunPolicy,
    RecurrenceType,
    ReportingPeriodPolicy,
    ResolvedPeriodWindow,
    ScheduleDefinition,
)


def _local_to_utc(d: date, hhmm: str, tz_name: str) -> datetime:
    hh, mm = (int(p) for p in hhmm.split(":"))
    tz = ZoneInfo(tz_name)
    local_dt = datetime.combine(d, time(hh, mm), tzinfo=tz)
    return local_dt.astimezone(UTC)


def _add_months_clamped(d: date, months: int, target_day: int) -> date:
    total_m = (d.year * 12 + (d.month - 1)) + months
    year = total_m // 12
    month = (total_m % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(target_day, last_day))


def _first_occurrence_on_or_after(sched: ScheduleDefinition, from_date: date) -> date | None:
    d = max(sched.start_date, from_date)
    rt = sched.recurrence_type
    if rt is RecurrenceType.ONCE:
        return sched.start_date if sched.start_date >= from_date else None
    if rt is RecurrenceType.DAILY:
        cand = d
    elif rt is RecurrenceType.CUSTOM_DAYS:
        step = sched.custom_interval_days or 1
        delta = (d - sched.start_date).days
        offset = 0 if delta <= 0 else ((delta + step - 1) // step) * step
        cand = sched.start_date + timedelta(days=offset)
    elif rt is RecurrenceType.WEEKLY:
        cand = d
        for _ in range(8):
            if cand.weekday() in sched.weekdays:
                break
            cand += timedelta(days=1)
    elif rt is RecurrenceType.MONTHLY:
        last_d = calendar.monthrange(d.year, d.month)[1]
        cand = date(d.year, d.month, min(sched.day_of_month, last_d))
        if cand < d:
            cand = _add_months_clamped(d, 1, sched.day_of_month)
    else:  # QUARTERLY
        q_month = ((d.month - 1) // 3) * 3 + 1
        last_d = calendar.monthrange(d.year, q_month)[1]
        cand = date(d.year, q_month, min(sched.day_of_month, last_d))
        if cand < d:
            cand = _add_months_clamped(date(d.year, q_month, 1), 3, sched.day_of_month)

    if sched.end_date is not None and cand > sched.end_date:
        return None
    return cand


def compute_next_occurrence(
    sched: ScheduleDefinition,
    *,
    after_utc: datetime | None = None,
) -> datetime | None:
    """Compute next UTC execution instant strictly after `after_utc` (DST-safe)."""
    if not sched.enabled or sched.paused:
        return None
    tz = ZoneInfo(sched.timezone_name)
    if after_utc is None:
        first_d = _first_occurrence_on_or_after(sched, sched.start_date)
        return (
            _local_to_utc(first_d, sched.execution_time, sched.timezone_name)
            if first_d
            else None
        )

    ref_utc = after_utc.astimezone(UTC)
    ref_local = ref_utc.astimezone(tz)
    cand_d = _first_occurrence_on_or_after(sched, ref_local.date())
    while cand_d is not None:
        cand_utc = _local_to_utc(cand_d, sched.execution_time, sched.timezone_name)
        if cand_utc > ref_utc:
            return cand_utc
        if sched.recurrence_type is RecurrenceType.ONCE:
            return None
        cand_d = _first_occurrence_on_or_after(sched, cand_d + timedelta(days=1))
    return None


def compute_due_occurrences(
    sched: ScheduleDefinition,
    *,
    now_utc: datetime,
    since_utc: datetime | None = None,
    max_scan: int = 366,
) -> tuple[list[datetime], list[datetime]]:
    """Return `(to_run_utc, skipped_utc)` applying configured MissedRunPolicy."""
    if not sched.enabled or sched.paused:
        return [], []
    now_u = now_utc.astimezone(UTC)
    cursor: datetime | None = (
        compute_next_occurrence(sched, after_utc=since_utc)
        if since_utc is not None
        else compute_next_occurrence(sched, after_utc=None)
    )
    due: list[datetime] = []
    while cursor is not None and cursor <= now_u and len(due) < max_scan:
        due.append(cursor)
        if sched.recurrence_type is RecurrenceType.ONCE:
            break
        cursor = compute_next_occurrence(sched, after_utc=cursor)

    if len(due) <= 1:
        return due, []

    pol = sched.missed_run_policy
    if pol is MissedRunPolicy.SKIP_MISSED:
        return [], due
    if pol is MissedRunPolicy.RUN_LATEST_ONLY:
        return [due[-1]], due[:-1]
    if pol is MissedRunPolicy.RUN_MISSED_ONCE:
        return [due[0]], due[1:]
    # REQUIRE_OPERATOR_REVIEW: emit all due occurrences so operator explicitly decides.
    return due, []


def resolve_reporting_period(
    policy: ReportingPeriodPolicy,
    as_of_utc: datetime,
    *,
    timezone_name: str = "UTC",
    fiscal_year_start_month: int = 1,
    rolling_days: int = 30,
    custom_start: date | None = None,
    custom_end: date | None = None,
) -> ResolvedPeriodWindow:
    """Resolve exact start/end dates & UTC instants respecting TZ & fiscal calendars."""
    tz = ZoneInfo(timezone_name)
    local_d = as_of_utc.astimezone(tz).date()
    is_partial = False

    if policy is ReportingPeriodPolicy.CUSTOM and custom_start and custom_end:
        start_d, end_d = custom_start, custom_end
        label = f"{start_d.isoformat()}..{end_d.isoformat()}"
    elif policy is ReportingPeriodPolicy.PREVIOUS_DAY:
        start_d = end_d = local_d - timedelta(days=1)
        label = start_d.isoformat()
    elif policy is ReportingPeriodPolicy.PREVIOUS_COMPLETE_WEEK:
        end_d = local_d - timedelta(days=local_d.weekday() + 1)
        start_d = end_d - timedelta(days=6)
        iso_y, iso_w, _ = start_d.isocalendar()
        label = f"{iso_y}-W{iso_w:02d}"
    elif policy is ReportingPeriodPolicy.PREVIOUS_COMPLETE_MONTH:
        first_cur = date(local_d.year, local_d.month, 1)
        end_d = first_cur - timedelta(days=1)
        start_d = date(end_d.year, end_d.month, 1)
        label = f"{start_d.year}-{start_d.month:02d}"
    elif policy is ReportingPeriodPolicy.PREVIOUS_COMPLETE_QUARTER:
        q_start_m = ((local_d.month - 1) // 3) * 3 + 1
        end_d = date(local_d.year, q_start_m, 1) - timedelta(days=1)
        pq_m = ((end_d.month - 1) // 3) * 3 + 1
        start_d = date(end_d.year, pq_m, 1)
        pq = (pq_m - 1) // 3 + 1
        label = f"{start_d.year}-Q{pq}"
    elif policy is ReportingPeriodPolicy.PREVIOUS_COMPLETE_YEAR:
        if fiscal_year_start_month == 1:
            start_d = date(local_d.year - 1, 1, 1)
            end_d = date(local_d.year - 1, 12, 31)
            label = f"{start_d.year}"
        else:
            fy_end_y = (
                local_d.year
                if local_d.month >= fiscal_year_start_month
                else local_d.year - 1
            )
            start_d = date(fy_end_y - 1, fiscal_year_start_month, 1)
            end_d = date(fy_end_y, fiscal_year_start_month, 1) - timedelta(days=1)
            label = f"FY{fy_end_y - 1}"
    elif policy is ReportingPeriodPolicy.MTD:
        start_d = date(local_d.year, local_d.month, 1)
        end_d = local_d
        last_d = calendar.monthrange(local_d.year, local_d.month)[1]
        is_partial = local_d.day < last_d
        label = f"{local_d.year}-{local_d.month:02d}-MTD"
    elif policy is ReportingPeriodPolicy.QTD:
        q_m = ((local_d.month - 1) // 3) * 3 + 1
        start_d = date(local_d.year, q_m, 1)
        end_d = local_d
        q_end_m = q_m + 2
        q_end_d = date(local_d.year, q_end_m, calendar.monthrange(local_d.year, q_end_m)[1])
        is_partial = local_d < q_end_d
        label = f"{local_d.year}-Q{(q_m - 1) // 3 + 1}-QTD"
    elif policy is ReportingPeriodPolicy.YTD:
        fy_y = local_d.year if local_d.month >= fiscal_year_start_month else local_d.year - 1
        start_d = date(fy_y, fiscal_year_start_month, 1)
        end_d = local_d
        next_fy_start = date(fy_y + 1, fiscal_year_start_month, 1)
        is_partial = local_d < (next_fy_start - timedelta(days=1))
        label = f"FY{fy_y}-YTD"
    else:  # ROLLING_DAYS
        end_d = local_d - timedelta(days=1)
        start_d = end_d - timedelta(days=max(1, rolling_days) - 1)
        label = f"ROLLING_{rolling_days}D_{end_d.isoformat()}"

    start_utc = datetime.combine(start_d, time(0, 0), tzinfo=tz).astimezone(UTC)
    end_utc = datetime.combine(end_d, time(23, 59, 59), tzinfo=tz).astimezone(UTC)
    return ResolvedPeriodWindow(
        label=label,
        start_date=start_d,
        end_date=end_d,
        start_utc=start_utc,
        end_utc=end_utc,
        timezone_name=timezone_name,
        is_partial=is_partial,
        fiscal_year_start_month=fiscal_year_start_month,
    )
