"""Unit tests for RBI-5 exact Decimal evaluator, currency, time & variance analytics."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode
from workora_engine.services.data_processing.models import RoundingMode
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregationMethod,
    CurrencyPolicyMode,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricId,
    MetricInputBinding,
    MetricPrecisionConfig,
    NullHandlingPolicy,
    PeriodWindow,
    TimeBucketGranularity,
    ValueStatus,
    ZeroDenominatorPolicy,
    apply_currency_policy,
    bucket_date_key,
    compute_moving_average,
    compute_period_comparison,
    compute_ranking_top_n,
    compute_running_total,
    compute_share_of_total,
    compute_variance_against_target,
    evaluate_metric_on_rows,
    filter_rows_by_period,
    parse_formula,
    round_for_presentation,
)


def _m(
    formula: str,
    *,
    null_pol: NullHandlingPolicy = NullHandlingPolicy.EXCLUDE,
    zero_pol: ZeroDenominatorPolicy = ZeroDenominatorPolicy.PROPAGATE_NULL,
    cur_mode: CurrencyPolicyMode = CurrencyPolicyMode.UNITLESS,
    src_cur: str | None = None,
    rep_cur: str | None = None,
    bindings: tuple[MetricInputBinding, ...] = (),
) -> MetricDefinition:
    return MetricDefinition(
        metric_id=MetricId.generate(),
        name="test_m",
        display_name="Test",
        description="Test",
        business_definition="Unit test metric",
        category=MetricCategory.FINANCIAL,
        formula_expression=formula,
        formula_version="1.0.0",
        input_bindings=bindings,
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="transaction",
        currency_semantics=MetricCurrencySemantics(
            mode=cur_mode, source_currency=src_cur, reporting_currency=rep_cur
        ),
        null_policy=null_pol,
        zero_denominator_policy=zero_pol,
        precision=MetricPrecisionConfig(intermediate_precision=28, presentation_scale=2),
    )


def test_exact_decimal_aggregations_and_zero_denom_policies() -> None:
    # Classic binary float trap: 0.1 + 0.2 == 0.30000000000000004 in float!
    rows = [
        {"order_id": "O1", "amt": "0.1", "discount": "0"},
        {"order_id": "O1", "amt": "0.2", "discount": "0"},
        {"order_id": "O2", "amt": "-0.05", "discount": "0.05"},
    ]
    v_sum, st, _c = evaluate_metric_on_rows(
        parse_formula("SUM(amt)").root, rows, metric_def=_m("SUM(amt)"), dep_values={}
    )
    assert v_sum == Decimal("0.25")
    assert st is ValueStatus.VALID

    # COUNT_DISTINCT counts 2 orders, NOT 3 rows!
    v_dist, _, _ = evaluate_metric_on_rows(
        parse_formula("COUNT_DISTINCT(order_id)").root,
        rows,
        metric_def=_m("COUNT_DISTINCT(order_id)"),
        dep_values={},
    )
    assert v_dist == Decimal(2)

    v_cnt, _, _ = evaluate_metric_on_rows(
        parse_formula("COUNT(order_id)").root,
        rows,
        metric_def=_m("COUNT(order_id)"),
        dep_values={},
    )
    assert v_cnt == Decimal(3)

    v_min, _, _ = evaluate_metric_on_rows(
        parse_formula("MIN(amt)").root, rows, metric_def=_m("MIN(amt)"), dep_values={}
    )
    v_max, _, _ = evaluate_metric_on_rows(
        parse_formula("MAX(amt)").root, rows, metric_def=_m("MAX(amt)"), dep_values={}
    )
    v_avg, _, _ = evaluate_metric_on_rows(
        parse_formula("AVG(amt)").root, rows, metric_def=_m("AVG(amt)"), dep_values={}
    )
    assert v_min == Decimal("-0.05")
    assert v_max == Decimal("0.2")
    assert v_avg is not None
    assert round_for_presentation(v_avg, scale=4, mode=RoundingMode.HALF_UP) == "0.0833"

    # Zero denominator policies.
    vz, stz, _ = evaluate_metric_on_rows(
        parse_formula("100 / 0").root,
        rows,
        metric_def=_m("100 / 0", zero_pol=ZeroDenominatorPolicy.PROPAGATE_NULL),
        dep_values={},
    )
    assert vz is None and stz is ValueStatus.UNDEFINED_ZERO_DENOM

    vz0, _, _ = evaluate_metric_on_rows(
        parse_formula("100 / 0").root,
        rows,
        metric_def=_m("100 / 0", zero_pol=ZeroDenominatorPolicy.TREAT_AS_ZERO),
        dep_values={},
    )
    assert vz0 == Decimal(0)

    with pytest.raises(DataError) as exc_zd:
        evaluate_metric_on_rows(
            parse_formula("100 / 0").root,
            rows,
            metric_def=_m("100 / 0", zero_pol=ZeroDenominatorPolicy.ERROR),
            dep_values={},
        )
    assert exc_zd.value.code is ErrorCode.METRIC_ZERO_DENOMINATOR

    # Null policies in aggregations: EXCLUDE, TREAT_AS_ZERO, PROPAGATE_NULL, ERROR.
    null_rows = [{"amt": "10.00"}, {"amt": None}, {"amt": "20.00"}]
    v_ex, _, c_ex = evaluate_metric_on_rows(
        parse_formula("SUM(amt)").root,
        null_rows,
        metric_def=_m("SUM(amt)", null_pol=NullHandlingPolicy.EXCLUDE),
        dep_values={},
    )
    assert v_ex == Decimal("30.00") and c_ex.null_count == 1

    v_tz, _, c_tz = evaluate_metric_on_rows(
        parse_formula("AVG(amt)").root,
        null_rows,
        metric_def=_m("AVG(amt)", null_pol=NullHandlingPolicy.TREAT_AS_ZERO),
        dep_values={},
    )
    assert v_tz == Decimal("10") and c_tz.null_count == 1

    v_pn, st_pn, c_pn = evaluate_metric_on_rows(
        parse_formula("SUM(amt)").root,
        null_rows,
        metric_def=_m("SUM(amt)", null_pol=NullHandlingPolicy.PROPAGATE_NULL),
        dep_values={},
    )
    assert v_pn is None and st_pn is ValueStatus.NULL_MISSING and c_pn.null_count == 1

    with pytest.raises(DataError) as exc_np:
        evaluate_metric_on_rows(
            parse_formula("SUM(amt)").root,
            null_rows,
            metric_def=_m("SUM(amt)", null_pol=NullHandlingPolicy.ERROR),
            dep_values={},
        )
    assert exc_np.value.code is ErrorCode.MISSING_MANDATORY_FIELD

    # Conditional IF / CASE / COALESCE / NULLIF.
    cond_v, _, _ = evaluate_metric_on_rows(
        parse_formula("IF(10 > 5, CASE(2 == 1, 100, 2 == 2, 200, 0), 999)").root,
        [],
        metric_def=_m("1"),
        dep_values={},
    )
    assert cond_v == Decimal(200)
    assert evaluate_metric_on_rows(
        parse_formula("COALESCE(NULLIF(5, 5), 42)").root, [], metric_def=_m("1"), dep_values={}
    )[0] == Decimal(42)


def test_currency_separation_and_fx_conversion() -> None:
    mixed_rows = [
        {"cur": "USD", "amt": "100.00"},
        {"cur": "EUR", "amt": "50.00"},
    ]
    # Refuse silent blending!
    with pytest.raises(DataError) as exc_mix:
        apply_currency_policy(
            mixed_rows,
            metric_def=_m("SUM(amt)", cur_mode=CurrencyPolicyMode.SOURCE_CURRENCY),
            currency_column="cur",
            reporting_currency=None,
            fx_rates={},
        )
    assert exc_mix.value.code is ErrorCode.CURRENCY_MISMATCH

    # Explicit FX conversion succeeds with exact Decimal!
    conv_rows, cur = apply_currency_policy(
        mixed_rows,
        metric_def=_m(
            "SUM(amt)",
            cur_mode=CurrencyPolicyMode.CONVERT_VIA_FX_SOURCE,
            rep_cur="USD",
            bindings=(MetricInputBinding("Sales", "amt"),),
        ),
        currency_column="cur",
        reporting_currency="USD",
        fx_rates={("EUR", "USD"): Decimal("1.10")},
    )
    assert cur == "USD"
    assert conv_rows[1]["amt"] == Decimal("55.0000")

    # Missing FX rate fails cleanly!
    with pytest.raises(DataError) as exc_fx:
        apply_currency_policy(
            mixed_rows,
            metric_def=_m(
                "SUM(amt)",
                cur_mode=CurrencyPolicyMode.CONVERT_VIA_FX_SOURCE,
                rep_cur="INR",
                bindings=(MetricInputBinding("Sales", "amt"),),
            ),
            currency_column="cur",
            reporting_currency="INR",
            fx_rates={},
        )
    assert exc_fx.value.code is ErrorCode.FX_RATE_MISSING


def test_time_buckets_period_comparisons_variance_and_analytics() -> None:
    assert (
        bucket_date_key(
            date(2026, 3, 31),
            TimeBucketGranularity.FISCAL_YEAR,
            fiscal_year_start_month=4,
        )
        == "FY2025"
    )
    assert (
        bucket_date_key(
            date(2026, 4, 1),
            TimeBucketGranularity.FISCAL_YEAR,
            fiscal_year_start_month=4,
        )
        == "FY2026"
    )
    assert bucket_date_key(date(2026, 1, 15), TimeBucketGranularity.QUARTER) == "2026-Q1"

    rows = [
        {"d": "2026-01-01T23:30:00+00:00", "v": "10"},  # Next day in Asia/Kolkata!
        {"d": "2026-01-02", "v": "20"},
    ]
    ist_filtered = filter_rows_by_period(
        rows,
        date_field="d",
        window=PeriodWindow("Jan2", date(2026, 1, 2), date(2026, 1, 2)),
        timezone_name="Asia/Kolkata",
    )
    assert len(ist_filtered) == 2

    # Comparisons: positive, zero baseline, sign flip, missing period, partial period.
    c_pos = compute_period_comparison("MoM", Decimal("120"), Decimal("100"))
    assert c_pos.status is ValueStatus.VALID and c_pos.percentage_change == Decimal("20")
    c_z = compute_period_comparison("Z", Decimal("10"), Decimal("0"))
    assert c_z.status is ValueStatus.UNDEFINED_ZERO_DENOM
    c_sf = compute_period_comparison("SF", Decimal("10"), Decimal("-10"))
    assert c_sf.status is ValueStatus.SIGN_CHANGE_BASE
    c_mp = compute_period_comparison("MP", Decimal("10"), None)
    assert c_mp.status is ValueStatus.MISSING_PERIOD
    c_pp = compute_period_comparison("PP", Decimal("10"), Decimal("8"), current_partial=True)
    assert c_pp.status is ValueStatus.PARTIAL_PERIOD
    c_bva = compute_variance_against_target("BvA", Decimal("90"), Decimal("100"))
    assert c_bva.percentage_change == Decimal("-10")

    # Running total, moving average, share of total, top-N ranking.
    assert compute_running_total([Decimal(10), None, Decimal(25)]) == (
        Decimal(10), Decimal(10), Decimal(35)
    )
    assert compute_moving_average([Decimal(10), Decimal(20), Decimal(30)], 2) == (
        None, Decimal(15), Decimal(25)
    )
    shares = compute_share_of_total([("A", Decimal(30)), ("B", Decimal(70))])
    assert shares[0][2] == Decimal(30) and shares[1][2] == Decimal(70)
    ranked = compute_ranking_top_n(
        [("A", Decimal(10)), ("B", Decimal(50)), ("C", Decimal(30))], top_n=2
    )
    assert ranked == ((1, "B", Decimal(50)), (2, "C", Decimal(30)))
