"""Date dimension generation, hierarchy validation, and SCD history checks (RBI-3)."""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.schema.models import DEFAULT_NULL_TOKENS
from workora_engine.schema.type_inference import is_null_token
from workora_engine.services.reporting.modelling_models import (
    DateDimensionConfig,
    DateDimensionRow,
    HierarchySpec,
    HierarchyValidationResult,
    ScdConfig,
    ScdStrategy,
    ScdValidationResult,
)


def _month_bounds(d: date) -> tuple[date, date]:
    last_day = calendar.monthrange(d.year, d.month)[1]
    return date(d.year, d.month, 1), date(d.year, d.month, last_day)


def _quarter_bounds(d: date) -> tuple[int, date, date]:
    q = (d.month - 1) // 3 + 1
    sm = (q - 1) * 3 + 1
    em = sm + 2
    last_day = calendar.monthrange(d.year, em)[1]
    return q, date(d.year, sm, 1), date(d.year, em, last_day)


def resolve_reporting_date(raw_dt: datetime, *, policy_timezone: str) -> date:
    """Convert a timezone-aware datetime to a reporting date under an explicit TZ policy.

    Naive datetimes are rejected so local-host timezone assumptions never leak into reporting.
    """
    if raw_dt.tzinfo is None:
        raise ProcessingError(
            "Cannot convert naive datetime without an explicit source timezone.",
            code=ErrorCode.CONFIGURATION_ERROR,
            customer_message="Timestamps must include timezone context before reporting.",
        )
    if policy_timezone.upper() == "UTC":
        return raw_dt.astimezone(UTC).date()
    try:
        tz = ZoneInfo(policy_timezone)
    except ZoneInfoNotFoundError as exc:
        raise ProcessingError(
            f"Unknown reporting timezone: {policy_timezone!r}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    return raw_dt.astimezone(tz).date()


def generate_date_dimension(config: DateDimensionConfig) -> tuple[DateDimensionRow, ...]:
    """Generate a gap-free canonical calendar & configurable fiscal date dimension."""
    # Validate TZ string up front even for pure calendar generation.
    if config.timezone_name.upper() != "UTC":
        try:
            ZoneInfo(config.timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ProcessingError(
                f"Unknown timezone_name: {config.timezone_name!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            ) from exc

    rows: list[DateDimensionRow] = []
    cur = config.start_date
    fs = config.fiscal_year_start_month
    as_of = config.as_of_date
    one_day = timedelta(days=1)

    while cur <= config.end_date:
        m_start, m_end = _month_bounds(cur)
        q, q_start, q_end = _quarter_bounds(cur)
        y_start = date(cur.year, 1, 1)
        y_end = date(cur.year, 12, 31)
        fiscal_month = ((cur.month - fs) % 12) + 1
        fiscal_quarter = ((fiscal_month - 1) // 3) + 1
        # Standard naming: if fiscal year starts Apr 2026 -> FY starts in 2026 (label 2026/2027).
        fiscal_year = cur.year if cur.month >= fs else (cur.year - 1 if fs > 1 else cur.year)
        is_partial = as_of is not None and m_start <= as_of < m_end

        rows.append(
            DateDimensionRow(
                date_key=cur.isoformat(),
                year=cur.year,
                quarter=q,
                month=cur.month,
                month_name=calendar.month_name[cur.month],
                iso_week=cur.isocalendar()[1],
                day=cur.day,
                day_of_week=cur.isoweekday(),
                is_weekend=cur.isoweekday() >= 6,
                month_start=m_start.isoformat(),
                month_end=m_end.isoformat(),
                quarter_start=q_start.isoformat(),
                quarter_end=q_end.isoformat(),
                year_start=y_start.isoformat(),
                year_end=y_end.isoformat(),
                fiscal_year=fiscal_year,
                fiscal_quarter=fiscal_quarter,
                fiscal_month=fiscal_month,
                is_partial_month=is_partial,
            )
        )
        cur += one_day
    return tuple(rows)


def validate_hierarchy(
    rows: Sequence[Mapping[str, Any]],
    hierarchy: HierarchySpec,
    *,
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
) -> HierarchyValidationResult:
    """Validate level completeness, unique parent roll-ups, leaf uniqueness & cycles."""
    issues: list[str] = []
    missing_parent = 0
    conflicting_parent = 0
    dup_leaf = 0
    cycle_detected = False

    levels = hierarchy.levels
    child_to_parent: dict[tuple[str, str], str] = {}
    leaf_counts: dict[tuple[str, ...], int] = {}
    adjacency: dict[str, set[str]] = {}

    for idx, row in enumerate(rows, start=1):
        vals: list[str | None] = []
        for lv in levels:
            raw = row.get(lv)
            if raw is None or is_null_token(str(raw), null_tokens):
                vals.append(None)
            else:
                vals.append(str(raw).strip())

        # Check missing parent where child exists.
        for pos in range(1, len(levels)):
            parent_v = vals[pos - 1]
            child_v = vals[pos]
            if child_v is not None and parent_v is None:
                missing_parent += 1
                if len(issues) < 20:
                    issues.append(
                        f"Row {idx}: '{levels[pos]}={child_v}' missing parent '{levels[pos - 1]}'."
                    )
            elif child_v is not None and parent_v is not None:
                key = (levels[pos], child_v)
                prev_parent = child_to_parent.get(key)
                if prev_parent is not None and prev_parent != parent_v:
                    conflicting_parent += 1
                    if len(issues) < 20:
                        issues.append(
                            f"Row {idx}: '{levels[pos]}={child_v}' maps to conflicting parents "
                            f"'{prev_parent}' and '{parent_v}'."
                        )
                else:
                    child_to_parent[key] = parent_v
                if levels[pos] != levels[pos - 1]:
                    adjacency.setdefault(f"{levels[pos]}:{child_v}", set()).add(
                        f"{levels[pos - 1]}:{parent_v}"
                    )

        full_path = tuple(v or "" for v in vals)
        leaf_counts[full_path] = leaf_counts.get(full_path, 0) + 1

    # Detect duplicate identical leaf paths.
    dup_leaf = sum(c - 1 for c in leaf_counts.values() if c > 1)
    if dup_leaf > 0:
        issues.append(f"Found {dup_leaf} duplicate hierarchy member path(s).")

    # Simple self-reference / cycle check across cross-level edges (DFS colour mark).
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    for node in adjacency:
        if state.get(node, 0) != 0:
            continue
        stack: list[tuple[str, bool]] = [(node, False)]
        while stack:
            cur_n, exiting = stack.pop()
            if exiting:
                state[cur_n] = 2
                continue
            if state.get(cur_n, 0) == 1:
                cycle_detected = True
                break
            if state.get(cur_n, 0) == 2:
                continue
            state[cur_n] = 1
            stack.append((cur_n, True))
            for nxt in adjacency.get(cur_n, ()):
                if state.get(nxt, 0) == 1:
                    cycle_detected = True
                    break
                stack.append((nxt, False))
            if cycle_detected:
                break
        if cycle_detected:
            issues.append("Circular hierarchy relationship detected.")
            break

    valid = (
        missing_parent == 0
        and conflicting_parent == 0
        and not cycle_detected
        and dup_leaf == 0
    )
    return HierarchyValidationResult(
        hierarchy_id=hierarchy.hierarchy_id,
        valid=valid,
        missing_parent_count=missing_parent,
        conflicting_parent_count=conflicting_parent,
        duplicate_leaf_count=dup_leaf,
        cycle_detected=cycle_detected,
        issues=tuple(issues),
    )


def _parse_iso_date(raw: Any) -> date | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def validate_scd_history(
    rows: Sequence[Mapping[str, Any]],
    scd: ScdConfig,
    *,
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
) -> ScdValidationResult:
    """Validate SCD Type 0/1/2/3 history invariants (overlap & multiple-current checks)."""
    issues: list[str] = []
    if scd.strategy is not ScdStrategy.TYPE_2:
        return ScdValidationResult(
            strategy=scd.strategy,
            valid=True,
            overlapping_interval_count=0,
            invalid_interval_count=0,
            multiple_current_count=0,
            issues=(),
        )

    if not scd.effective_from_column:
        return ScdValidationResult(
            strategy=scd.strategy,
            valid=False,
            overlapping_interval_count=0,
            invalid_interval_count=len(rows),
            multiple_current_count=0,
            issues=("SCD TYPE_2 requires effective_from_column.",),
        )

    intervals_by_key: dict[tuple[str, ...], list[tuple[date, date | None]]] = {}
    current_counts: dict[tuple[str, ...], int] = {}
    invalid_intervals = 0

    for idx, row in enumerate(rows, start=1):
        bkey_parts: list[str] = []
        skip = False
        for col in scd.business_key_columns:
            raw = row.get(col)
            if raw is None or is_null_token(str(raw), null_tokens):
                invalid_intervals += 1
                if len(issues) < 20:
                    issues.append(f"Row {idx}: null business key column '{col}'.")
                skip = True
                break
            bkey_parts.append(str(raw).strip())
        if skip:
            continue

        start = _parse_iso_date(row.get(scd.effective_from_column))
        end = _parse_iso_date(row.get(scd.effective_to_column)) if scd.effective_to_column else None
        if start is None or (end is not None and end < start):
            invalid_intervals += 1
            if len(issues) < 20:
                issues.append(f"Row {idx}: invalid effective interval [{start}, {end}).")
            continue

        bk = tuple(bkey_parts)
        intervals_by_key.setdefault(bk, []).append((start, end))
        if scd.is_current_column:
            cur_val = str(row.get(scd.is_current_column, "")).strip().casefold()
            if cur_val in {"true", "1", "yes", "y"}:
                current_counts[bk] = current_counts.get(bk, 0) + 1

    overlaps = 0
    for bk, spans in intervals_by_key.items():
        spans_sorted = sorted(spans, key=lambda s: (s[0], s[1] or date.max))
        for i in range(1, len(spans_sorted)):
            prev_s, prev_e = spans_sorted[i - 1]
            cur_s, _cur_e = spans_sorted[i]
            # Half-open [start, end): overlap iff prev_e is None (open-ended!) or cur_s < prev_e.
            if prev_e is None or cur_s < prev_e:
                overlaps += 1
                if len(issues) < 20:
                    issues.append(
                        f"Business key {bk}: overlapping intervals "
                        f"[{prev_s}, {prev_e}) and [{cur_s}, ...)."
                    )

    multi_cur = sum(1 for c in current_counts.values() if c > 1)
    if multi_cur > 0:
        issues.append(f"{multi_cur} business key(s) have multiple is_current=True rows.")

    valid = overlaps == 0 and invalid_intervals == 0 and multi_cur == 0
    return ScdValidationResult(
        strategy=scd.strategy,
        valid=valid,
        overlapping_interval_count=overlaps,
        invalid_interval_count=invalid_intervals,
        multiple_current_count=multi_cur,
        issues=tuple(issues),
    )
