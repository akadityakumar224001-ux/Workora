"""Aggregate reconciliation, independent RBI-5 verification & period completeness (RBI-6)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from workora_engine.core.exceptions import DataError, ErrorCode
from workora_engine.services.reporting.calc_models import CalculationResult
from workora_engine.services.reporting.reconciliation_models import (
    AggregateCheckResult,
    AggregateCheckSpec,
    AggregateOp,
    AnalyticalVerificationResult,
    PeriodCompletenessFinding,
    PeriodCompletenessStatus,
    PeriodExpectationRule,
    ToleranceRule,
    ToleranceUnit,
)


def _to_dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, int):
        return Decimal(raw)
    text = str(raw).strip().replace(",", "")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _compute_agg(
    rows: Sequence[Mapping[str, Any]],
    field_name: str,
    op: AggregateOp,
) -> Decimal | None:
    if op is AggregateOp.COUNT:
        return Decimal(
            sum(
                1
                for r in rows
                if r.get(field_name) is not None and str(r.get(field_name)).strip() != ""
            )
        )
    if op is AggregateOp.COUNT_DISTINCT:
        vals = {
            str(r.get(field_name)).strip()
            for r in rows
            if r.get(field_name) is not None and str(r.get(field_name)).strip() != ""
        }
        return Decimal(len(vals))
    nums: list[Decimal] = []
    for r in rows:
        d = _to_dec(r.get(field_name))
        if d is not None:
            nums.append(d)
    if not nums:
        return None
    if op is AggregateOp.SUM:
        total = Decimal(0)
        for n in nums:
            total += n
        return total
    if op is AggregateOp.MIN:
        return min(nums)
    return max(nums)


def _eval_tol(
    abs_var: Decimal,
    baseline: Decimal,
    tolerance: ToleranceRule | None,
) -> tuple[bool, bool, str | None]:
    if tolerance is None:
        return abs_var == 0, abs_var == 0, None
    lbl = f"{tolerance.field_or_metric}:{tolerance.threshold}:{tolerance.unit.value}"
    if tolerance.unit is ToleranceUnit.PERCENT:
        within = (
            abs_var == 0
            if baseline == 0
            else ((abs_var / abs(baseline)) * Decimal(100)) <= tolerance.threshold
        )
    else:
        within = abs_var <= tolerance.threshold
    return within, within, lbl


def _check_single_currency(
    rows: Sequence[Mapping[str, Any]],
    currency_field: str | None,
    label: str,
) -> str | None:
    if not currency_field:
        return None
    seen = {
        str(r.get(currency_field, "")).strip().upper()
        for r in rows
        if r.get(currency_field) is not None and str(r.get(currency_field)).strip()
    }
    if len(seen) > 1:
        raise DataError(
            f"Aggregate '{label}' refuses to combine multiple currencies: {sorted(seen)}.",
            code=ErrorCode.CURRENCY_MISMATCH,
        )
    return next(iter(seen), None)


def reconcile_aggregates(
    source_rows: Sequence[Mapping[str, Any]],
    target_rows: Sequence[Mapping[str, Any]],
    specs: Sequence[AggregateCheckSpec],
) -> tuple[AggregateCheckResult, ...]:
    """Run overall, grouped, and exhaustive control-total reconciliation checks."""
    results: list[AggregateCheckResult] = []
    for spec in specs:
        s_cur = _check_single_currency(source_rows, spec.currency_field, f"{spec.name}:source")
        t_cur = _check_single_currency(target_rows, spec.currency_field, f"{spec.name}:target")
        if s_cur and t_cur and s_cur != t_cur:
            raise DataError(
                f"Aggregate '{spec.name}' currency mismatch: {s_cur} vs {t_cur}.",
                code=ErrorCode.CURRENCY_MISMATCH,
            )
        active_cur = s_cur or t_cur

        s_agg = _compute_agg(source_rows, spec.source_field, spec.op)
        t_agg = _compute_agg(target_rows, spec.target_field, spec.op)
        if s_agg is None and t_agg is None:
            results.append(
                AggregateCheckResult(
                    name=spec.name,
                    op=spec.op,
                    group_key={},
                    source_aggregate=None,
                    target_aggregate=None,
                    absolute_variance=None,
                    percentage_variance=None,
                    tolerance_applied=None,
                    source_record_count=len(source_rows),
                    target_record_count=len(target_rows),
                    passed=True,
                    within_tolerance=True,
                    currency=active_cur,
                    note="Both aggregates are empty/null (distinct from zero).",
                )
            )
        elif s_agg is None or t_agg is None:
            results.append(
                AggregateCheckResult(
                    name=spec.name,
                    op=spec.op,
                    group_key={},
                    source_aggregate=s_agg,
                    target_aggregate=t_agg,
                    absolute_variance=None,
                    percentage_variance=None,
                    tolerance_applied=None,
                    source_record_count=len(source_rows),
                    target_record_count=len(target_rows),
                    passed=False,
                    within_tolerance=False,
                    currency=active_cur,
                    note="One aggregate side is missing/null while the other has a value.",
                )
            )
        else:
            abs_var = abs(s_agg - t_agg)
            pct_var = (
                None if s_agg == 0 else ((s_agg - t_agg) / abs(s_agg)) * Decimal(100)
            )
            passed, within, tol_lbl = _eval_tol(abs_var, s_agg, spec.tolerance)
            results.append(
                AggregateCheckResult(
                    name=spec.name,
                    op=spec.op,
                    group_key={},
                    source_aggregate=s_agg,
                    target_aggregate=t_agg,
                    absolute_variance=s_agg - t_agg,
                    percentage_variance=pct_var,
                    tolerance_applied=tol_lbl,
                    source_record_count=len(source_rows),
                    target_record_count=len(target_rows),
                    passed=passed,
                    within_tolerance=within,
                    currency=active_cur,
                    note=(
                        "Aggregate match does not guarantee every underlying record matches."
                        if passed
                        else f"Aggregate variance {s_agg - t_agg} exceeds tolerance."
                    ),
                )
            )

        if spec.group_by_source and spec.group_by_target:
            s_grps: dict[tuple[str, ...], list[Mapping[str, Any]]] = defaultdict(list)
            t_grps: dict[tuple[str, ...], list[Mapping[str, Any]]] = defaultdict(list)
            for r in source_rows:
                k = tuple("" if r.get(c) is None else str(r.get(c)) for c in spec.group_by_source)
                s_grps[k].append(r)
            for r in target_rows:
                k = tuple("" if r.get(c) is None else str(r.get(c)) for c in spec.group_by_target)
                t_grps[k].append(r)
            grp_sum_src = Decimal(0)
            for gk in sorted(set(s_grps) | set(t_grps)):
                sr = s_grps.get(gk, [])
                tr = t_grps.get(gk, [])
                sa = _compute_agg(sr, spec.source_field, spec.op)
                ta = _compute_agg(tr, spec.target_field, spec.op)
                if sa is not None and spec.op in {AggregateOp.SUM, AggregateOp.COUNT}:
                    grp_sum_src += sa
                gmap = {
                    col: val for col, val in zip(spec.group_by_source, gk, strict=True)
                }
                if sa is None or ta is None:
                    g_ok = sa is None and ta is None
                    results.append(
                        AggregateCheckResult(
                            name=f"{spec.name}[group]",
                            op=spec.op,
                            group_key=gmap,
                            source_aggregate=sa,
                            target_aggregate=ta,
                            absolute_variance=None,
                            percentage_variance=None,
                            tolerance_applied=None,
                            source_record_count=len(sr),
                            target_record_count=len(tr),
                            passed=g_ok,
                            within_tolerance=g_ok,
                            currency=active_cur,
                            note="Missing group on one side." if not g_ok else "Both empty.",
                        )
                    )
                else:
                    diff = sa - ta
                    pct_v = None if sa == 0 else (diff / abs(sa)) * Decimal(100)
                    ok, within, tlbl = _eval_tol(abs(diff), sa, spec.tolerance)
                    results.append(
                        AggregateCheckResult(
                            name=f"{spec.name}[group]",
                            op=spec.op,
                            group_key=gmap,
                            source_aggregate=sa,
                            target_aggregate=ta,
                            absolute_variance=diff,
                            percentage_variance=pct_v,
                            tolerance_applied=tlbl,
                            source_record_count=len(sr),
                            target_record_count=len(tr),
                            passed=ok,
                            within_tolerance=within,
                            currency=active_cur,
                        )
                    )
            if (
                spec.verify_grouped_exhaustiveness
                and spec.op in {AggregateOp.SUM, AggregateOp.COUNT}
                and s_agg is not None
            ):
                diff_ex = grp_sum_src - s_agg
                results.append(
                    AggregateCheckResult(
                        name=f"{spec.name}[exhaustive_check]",
                        op=spec.op,
                        group_key={},
                        source_aggregate=grp_sum_src,
                        target_aggregate=s_agg,
                        absolute_variance=diff_ex,
                        percentage_variance=None,
                        tolerance_applied=None,
                        source_record_count=len(source_rows),
                        target_record_count=len(source_rows),
                        passed=diff_ex == 0,
                        within_tolerance=diff_ex == 0,
                        currency=active_cur,
                        note="Exhaustive grouped sum equals overall source total.",
                    )
                )
    return tuple(results)


def verify_balance_rollforward(
    *,
    name: str,
    opening_balance: Decimal,
    movements: Sequence[Decimal],
    closing_balance: Decimal,
    tolerance: Decimal = Decimal("0"),
) -> AggregateCheckResult:
    """Verify Opening Balance + Movements == Closing Balance using exact Decimal."""
    expected_close = opening_balance + sum(movements, Decimal(0))
    diff = expected_close - closing_balance
    ok = abs(diff) <= tolerance
    return AggregateCheckResult(
        name=name,
        op=AggregateOp.SUM,
        group_key={},
        source_aggregate=expected_close,
        target_aggregate=closing_balance,
        absolute_variance=diff,
        percentage_variance=(
            None if closing_balance == 0 else (diff / abs(closing_balance)) * Decimal(100)
        ),
        tolerance_applied=f"{name}:{tolerance}:ABSOLUTE",
        source_record_count=len(movements),
        target_record_count=1,
        passed=ok,
        within_tolerance=ok,
        note="Rollforward balanced." if ok else f"Rollforward imbalance: {diff}.",
    )


def verify_calculation_result(
    calc_result: CalculationResult,
    raw_rows: Sequence[Mapping[str, Any]],
    *,
    measure_field: str | None = None,
    op: AggregateOp | None = None,
    date_field: str | None = None,
    expected_source_sha256: str | None = None,
    tolerance: Decimal = Decimal("0"),
    period_monthly_totals: Mapping[str, Decimal] | None = None,
    expected_annual_total: Decimal | None = None,
) -> tuple[AnalyticalVerificationResult, ...]:
    """Independently verify an RBI-5 CalculationResult WITHOUT reusing RBI-5 evaluator code."""
    checks: list[AnalyticalVerificationResult] = []
    lref = f"{calc_result.metric_name}@{calc_result.metric_version}:{calc_result.result_id.value}"

    # 1. Lineage integrity verification.
    lin = calc_result.lineage
    lineage_ok = bool(lin.metric_id and lin.metric_version and lin.plan_fingerprint)
    sha_note = "Lineage fingerprints present."
    if expected_source_sha256 is not None:
        observed_shas = {h for _sid, _ver, h in lin.source_versions}
        if expected_source_sha256 not in observed_shas:
            lineage_ok = False
            sha_note = "Expected source SHA-256 missing from calculation lineage."
    checks.append(
        AnalyticalVerificationResult(
            check_name="lineage_integrity",
            verification_method="direct_lineage_metadata_inspection",
            expected_value=None,
            observed_value=None,
            difference=None,
            passed=lineage_ok,
            status="PASS" if lineage_ok else "FAIL",
            lineage_ref=lref,
            note=sha_note,
        )
    )

    # 2. Independent grouped-sum vs overall control total check.
    if calc_result.dimensions and calc_result.overall_value is not None and op in {
        AggregateOp.SUM,
        AggregateOp.COUNT,
    }:
        grp_sum = sum(
            (c.raw_value for c in calc_result.cells if c.raw_value is not None),
            Decimal(0),
        )
        diff = grp_sum - calc_result.overall_value
        ok = abs(diff) <= tolerance
        checks.append(
            AnalyticalVerificationResult(
                check_name="grouped_vs_overall_total",
                verification_method="independent_cell_resummation",
                expected_value=calc_result.overall_value,
                observed_value=grp_sum,
                difference=diff,
                passed=ok,
                status="PASS" if ok else "FAIL",
                lineage_ref=lref,
                note="Sum of grouped cells matches overall value." if ok else "Drift detected.",
            )
        )

    # 3. Independent raw-row recalculation (completely separate path from RBI-5 calc_evaluator!).
    if measure_field is not None and op is not None:
        scoped_rows: list[Mapping[str, Any]] = list(raw_rows)
        if calc_result.reporting_period is not None and date_field is not None:
            pw = calc_result.reporting_period
            filtered: list[Mapping[str, Any]] = []
            for r in scoped_rows:
                raw_d = r.get(date_field)
                d: date | None = None
                if isinstance(raw_d, datetime):
                    d = raw_d.date()
                elif isinstance(raw_d, date):
                    d = raw_d
                elif raw_d is not None and str(raw_d).strip():
                    try:
                        d = date.fromisoformat(str(raw_d).strip()[:10])
                    except ValueError:
                        d = None
                if d is not None and pw.start_date <= d <= pw.end_date:
                    filtered.append(r)
            scoped_rows = filtered

        indep_val = _compute_agg(scoped_rows, measure_field, op)
        obs = calc_result.overall_value
        if indep_val is None and obs is None:
            checks.append(
                AnalyticalVerificationResult(
                    check_name="independent_raw_recomputation",
                    verification_method=f"standalone_stdlib_{op.value.lower()}",
                    expected_value=None,
                    observed_value=None,
                    difference=None,
                    passed=True,
                    status="PASS",
                    lineage_ref=lref,
                    note="Both independent check and calculation returned null.",
                )
            )
        elif indep_val is None or obs is None:
            checks.append(
                AnalyticalVerificationResult(
                    check_name="independent_raw_recomputation",
                    verification_method=f"standalone_stdlib_{op.value.lower()}",
                    expected_value=indep_val,
                    observed_value=obs,
                    difference=None,
                    passed=False,
                    status="FAIL",
                    lineage_ref=lref,
                    note="Null/value mismatch between independent check and RBI-5 result.",
                )
            )
        else:
            diff = obs - indep_val
            ok = abs(diff) <= tolerance
            checks.append(
                AnalyticalVerificationResult(
                    check_name="independent_raw_recomputation",
                    verification_method=f"standalone_stdlib_{op.value.lower()}",
                    expected_value=indep_val,
                    observed_value=obs,
                    difference=diff,
                    passed=ok,
                    status="PASS" if ok else "FAIL",
                    lineage_ref=lref,
                    note=(
                        "Independent raw-row recomputation agrees."
                        if ok
                        else f"Independent recomputation mismatch: diff={diff}."
                    ),
                )
            )

        # Verify source row count agreement when ungrouped.
        if not calc_result.dimensions:
            rc_diff = Decimal(calc_result.rows_after_filter - len(scoped_rows))
            checks.append(
                AnalyticalVerificationResult(
                    check_name="source_row_count_match",
                    verification_method="direct_len_comparison",
                    expected_value=Decimal(len(scoped_rows)),
                    observed_value=Decimal(calc_result.rows_after_filter),
                    difference=rc_diff,
                    passed=rc_diff == 0,
                    status="PASS" if rc_diff == 0 else "FAIL",
                    lineage_ref=lref,
                )
            )

    # 4. Cross-period rollup (monthly sum vs annual total).
    if period_monthly_totals is not None and expected_annual_total is not None:
        m_sum = sum(period_monthly_totals.values(), Decimal(0))
        diff = m_sum - expected_annual_total
        ok = abs(diff) <= tolerance
        checks.append(
            AnalyticalVerificationResult(
                check_name="period_monthly_vs_annual",
                verification_method="independent_period_rollup",
                expected_value=expected_annual_total,
                observed_value=m_sum,
                difference=diff,
                passed=ok,
                status="PASS" if ok else "FAIL",
                lineage_ref=lref,
                note="Monthly totals sum to annual total." if ok else "Period rollup drift.",
            )
        )

    return tuple(checks)


def check_period_completeness(
    rows: Sequence[Mapping[str, Any]],
    rule: PeriodExpectationRule,
    *,
    observed_source_counts: Mapping[str, int] | None = None,
    observed_period_checksums: Mapping[str, str] | None = None,
    failed_periods: Sequence[str] = (),
    zero_activity_periods: Sequence[str] = (),
    duplicate_periods: Sequence[str] = (),
    partial_periods: Sequence[str] = (),
) -> tuple[PeriodCompletenessFinding, ...]:
    """Assess period completeness, distinguishing missing, zero-activity, partial & failed."""
    counts_by_period: dict[str, int] = defaultdict(int)
    late_by_period: dict[str, int] = defaultdict(int)
    for r in rows:
        raw_d = r.get(rule.date_field)
        d: date | None = None
        if isinstance(raw_d, datetime):
            d = raw_d.date()
        elif isinstance(raw_d, date):
            d = raw_d
        elif raw_d is not None and str(raw_d).strip():
            try:
                d = date.fromisoformat(str(raw_d).strip()[:10])
            except ValueError:
                d = None
        if d is None:
            continue
        if rule.period_granularity == "MONTH":
            label = f"{d.year}-{d.month:02d}"
        elif rule.period_granularity == "QUARTER":
            label = f"{d.year}-Q{(d.month - 1) // 3 + 1}"
        elif rule.period_granularity == "YEAR":
            label = f"{d.year}"
        else:
            label = d.isoformat()
        counts_by_period[label] += 1
        if rule.cutoff_date is not None and d > rule.cutoff_date:
            late_by_period[label] += 1

    all_labels = sorted(
        set(rule.expected_periods)
        | set(counts_by_period.keys())
        | set(failed_periods)
        | set(zero_activity_periods)
        | set(duplicate_periods)
        | set(partial_periods)
    )
    findings: list[PeriodCompletenessFinding] = []
    failed_set = set(failed_periods)
    zero_set = set(zero_activity_periods)
    dup_set = set(duplicate_periods)
    partial_set = set(partial_periods)

    prev_count: int | None = None
    for lbl in all_labels:
        cnt = counts_by_period.get(lbl, 0)
        obs_src = (
            observed_source_counts.get(lbl, 1 if cnt > 0 else 0)
            if observed_source_counts is not None
            else (1 if cnt > 0 else 0)
        )
        late = late_by_period.get(lbl, 0)
        if lbl in failed_set:
            st = PeriodCompletenessStatus.PROCESSING_FAILURE
            detail = "Processing failed for this period."
        elif lbl in dup_set:
            st = PeriodCompletenessStatus.DUPLICATE_PERIOD
            detail = "Duplicate period submission detected."
        elif lbl in partial_set:
            st = PeriodCompletenessStatus.PARTIAL_PERIOD
            detail = "Period marked partial/incomplete."
        elif late > 0:
            st = PeriodCompletenessStatus.LATE_ARRIVING
            detail = f"{late} late-arriving record(s) past cutoff {rule.cutoff_date}."
        elif cnt == 0 and lbl in zero_set:
            st = PeriodCompletenessStatus.ZERO_ACTIVITY
            detail = "Confirmed zero business activity (distinct from missing data)."
        elif obs_src == 0 and lbl in rule.expected_periods:
            st = PeriodCompletenessStatus.MISSING_SOURCE
            detail = "Expected source file missing for period."
        elif obs_src < rule.expected_sources_per_period and lbl in rule.expected_periods:
            st = PeriodCompletenessStatus.INCOMPLETE_SOURCE
            detail = f"Expected {rule.expected_sources_per_period} source(s), got {obs_src}."
        elif cnt == 0:
            st = PeriodCompletenessStatus.NO_DATA
            detail = "No records found for period."
        elif (
            rule.historical_checksums
            and observed_period_checksums
            and lbl in rule.historical_checksums
            and lbl in observed_period_checksums
            and rule.historical_checksums[lbl] != observed_period_checksums[lbl]
        ):
            st = PeriodCompletenessStatus.INCOMPLETE_SOURCE
            detail = "Unexpected historical checksum change detected."
        else:
            st = PeriodCompletenessStatus.COMPLETE
            detail = "Period complete."
            if prev_count is not None and prev_count > 0:
                change_pct = (Decimal(cnt - prev_count) / Decimal(prev_count)) * Decimal(100)
                if change_pct < -rule.volume_drop_warn_pct:
                    detail = f"Volume dropped {change_pct:.1f}% vs prior period."
                elif change_pct > rule.volume_spike_warn_pct:
                    detail = f"Volume spiked +{change_pct:.1f}% vs prior period."
            prev_count = cnt

        findings.append(
            PeriodCompletenessFinding(
                period_label=lbl,
                status=st,
                expected_sources=rule.expected_sources_per_period,
                observed_sources=obs_src,
                row_count=cnt,
                late_record_count=late,
                detail=detail,
            )
        )
    return tuple(findings)
