"""Deterministic time-based, variance, and analytical operations for RBI-5."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from workora_engine.services.reporting.calc_models import (
    PeriodComparisonResult,
    PeriodWindow,
    TimeBucketGranularity,
    ValueStatus,
)
from workora_engine.services.reporting.date_and_hierarchies import resolve_reporting_date


def _parse_row_date(raw: Any, timezone_name: str) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return resolve_reporting_date(raw, policy_timezone=timezone_name)
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    if "T" in text or " " in text and len(text) > 10:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return resolve_reporting_date(dt, policy_timezone=timezone_name)
        except ValueError:
            pass
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def bucket_date_key(
    d: date,
    granularity: TimeBucketGranularity,
    *,
    fiscal_year_start_month: int = 1,
) -> str:
    """Map a calendar date into a deterministic reporting time bucket key."""
    if granularity is TimeBucketGranularity.DAY:
        return d.isoformat()
    if granularity is TimeBucketGranularity.WEEK:
        iso_y, iso_w, _ = d.isocalendar()
        return f"{iso_y}-W{iso_w:02d}"
    if granularity is TimeBucketGranularity.MONTH:
        return f"{d.year}-{d.month:02d}"
    if granularity is TimeBucketGranularity.QUARTER:
        q = (d.month - 1) // 3 + 1
        return f"{d.year}-Q{q}"
    if granularity is TimeBucketGranularity.YEAR:
        return f"{d.year}"
    fy = (
        d.year
        if d.month >= fiscal_year_start_month
        else (d.year - 1 if fiscal_year_start_month > 1 else d.year)
    )
    return f"FY{fy}"


def filter_rows_by_period(
    rows: Sequence[Mapping[str, Any]],
    *,
    date_field: str,
    window: PeriodWindow,
    timezone_name: str = "UTC",
) -> list[Mapping[str, Any]]:
    """Filter rows strictly within inclusive `[start_date, end_date]` under TZ policy."""
    out: list[Mapping[str, Any]] = []
    for row in rows:
        d = _parse_row_date(row.get(date_field), timezone_name)
        if d is not None and window.start_date <= d <= window.end_date:
            out.append(row)
    return out


def compute_period_comparison(
    label: str,
    current_value: Decimal | None,
    comparison_value: Decimal | None,
    *,
    current_partial: bool = False,
    comparison_partial: bool = False,
) -> PeriodComparisonResult:
    """Compute absolute and percentage change safely (zero-denom, sign-flip & partial guards)."""
    partial_note = ""
    if current_partial or comparison_partial:
        partial_note = "Partial/incomplete period comparison."
    if current_value is None:
        return PeriodComparisonResult(
            label=label,
            current_value=None,
            comparison_value=comparison_value,
            absolute_change=None,
            percentage_change=None,
            status=ValueStatus.NULL_MISSING,
            note=partial_note or "Current period value is missing.",
        )
    if comparison_value is None:
        return PeriodComparisonResult(
            label=label,
            current_value=current_value,
            comparison_value=None,
            absolute_change=None,
            percentage_change=None,
            status=ValueStatus.MISSING_PERIOD,
            note=partial_note or "Comparison period value is missing.",
        )
    abs_chg = current_value - comparison_value
    if comparison_value == 0:
        return PeriodComparisonResult(
            label=label,
            current_value=current_value,
            comparison_value=comparison_value,
            absolute_change=abs_chg,
            percentage_change=None,
            status=ValueStatus.UNDEFINED_ZERO_DENOM,
            note=partial_note or "Percentage change undefined because baseline is zero.",
        )
    pct_chg = (abs_chg / abs(comparison_value)) * Decimal(100)
    if (comparison_value < 0 < current_value) or (comparison_value > 0 > current_value):
        return PeriodComparisonResult(
            label=label,
            current_value=current_value,
            comparison_value=comparison_value,
            absolute_change=abs_chg,
            percentage_change=pct_chg,
            status=ValueStatus.SIGN_CHANGE_BASE,
            note=partial_note or "Sign flipped between baseline and current period.",
        )
    status = (
        ValueStatus.PARTIAL_PERIOD
        if (current_partial or comparison_partial)
        else ValueStatus.VALID
    )
    return PeriodComparisonResult(
        label=label,
        current_value=current_value,
        comparison_value=comparison_value,
        absolute_change=abs_chg,
        percentage_change=pct_chg,
        status=status,
        note=partial_note,
    )


def compute_variance_against_target(
    label: str,
    actual: Decimal | None,
    target: Decimal | None,
) -> PeriodComparisonResult:
    return compute_period_comparison(label, actual, target)


def compute_running_total(values: Sequence[Decimal | None]) -> tuple[Decimal | None, ...]:
    running = Decimal(0)
    out: list[Decimal | None] = []
    seen_any = False
    for v in values:
        if v is None:
            out.append(running if seen_any else None)
            continue
        seen_any = True
        running += v
        out.append(running)
    return tuple(out)


def compute_moving_average(
    values: Sequence[Decimal | None], window: int
) -> tuple[Decimal | None, ...]:
    """Compute rolling window average; emits None until `window` complete values exist."""
    if window <= 0:
        raise ValueError("window must be positive.")
    out: list[Decimal | None] = []
    for i in range(len(values)):
        if i + 1 < window:
            out.append(None)
            continue
        start = i + 1 - window
        slice_vals = values[start:i + 1]
        if any(v is None for v in slice_vals):
            out.append(None)
            continue
        valid = [v for v in slice_vals if v is not None]
        out.append(sum(valid, Decimal(0)) / Decimal(window))
    return tuple(out)


def compute_share_of_total(
    items: Sequence[tuple[str, Decimal]],
) -> tuple[tuple[str, Decimal, Decimal | None], ...]:
    """Return `(key, value, pct_of_total)` using exact Decimal (None if total == 0)."""
    total = sum((v for _k, v in items), Decimal(0))
    if total == 0:
        return tuple((k, v, None) for k, v in items)
    return tuple((k, v, (v / total) * Decimal(100)) for k, v in items)


def compute_ranking_top_n(
    items: Sequence[tuple[str, Decimal]],
    *,
    top_n: int,
    descending: bool = True,
) -> tuple[tuple[int, str, Decimal], ...]:
    ordered = sorted(items, key=lambda kv: (-kv[1] if descending else kv[1], kv[0]))
    return tuple((rank, k, v) for rank, (k, v) in enumerate(ordered[: max(top_n, 0)], start=1))
