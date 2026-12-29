"""Unit tests for RBI-6 matching, field/financial comparison, aggregates, verification & periods."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError, SecurityError
from workora_engine.core.status import ExceptionSeverity
from workora_engine.exceptions.models import ExceptionStatus
from workora_engine.services.data_processing.models import RoundingMode
from workora_engine.services.reporting import (
    AggregateCheckSpec,
    AggregateOp,
    ApprovalStatus,
    FieldComparisonMode,
    FieldComparisonRule,
    MatchingStrategy,
    PeriodCompletenessStatus,
    PeriodExpectationRule,
    ReconciliationConfigId,
    ReconciliationDefinition,
    ReconciliationException,
    ReconciliationExceptionId,
    ReconciliationExecutionId,
    ReconciliationMatchStatus,
    RelationshipCardinality,
    ToleranceRule,
    ToleranceUnit,
    analyze_duplicates,
    check_period_completeness,
    compare_field_values,
    match_records,
    reconcile_aggregates,
    transition_reconciliation_exception,
    verify_balance_rollforward,
)


def _defn(
    *,
    s_keys: tuple[str, ...] = ("inv_id",),
    t_keys: tuple[str, ...] = ("inv_id",),
    strategy: MatchingStrategy = MatchingStrategy.EXACT_KEY,
    card: RelationshipCardinality = RelationshipCardinality.ONE_TO_ONE,
    rules: tuple[FieldComparisonRule, ...] = (),
    key_aliases: dict[str, str] | None = None,
    date_tol: int = 0,
    num_tol: Decimal = Decimal("0"),
    allow_m2m: bool = False,
) -> ReconciliationDefinition:
    return ReconciliationDefinition(
        reconciliation_id=ReconciliationConfigId.generate(),
        name="sales_vs_ledger",
        description="Unit test reconciliation",
        version="1.0.0",
        source_dataset_ref="sales",
        target_dataset_ref="ledger",
        source_keys=s_keys,
        target_keys=t_keys,
        matching_strategy=strategy,
        key_aliases=key_aliases or {},
        date_match_tolerance_days=date_tol,
        numeric_match_tolerance=num_tol,
        comparison_rules=rules,
        expected_cardinality=card,
        allow_many_to_many=allow_m2m,
        approval_status=ApprovalStatus.APPROVED,
    )


def test_wildcard_tolerance_and_unapproved_m2m_blocked() -> None:
    with pytest.raises(SecurityError) as exc_wc:
        ToleranceRule(field_or_metric="*", unit=ToleranceUnit.ABSOLUTE, threshold=Decimal("1"))
    assert exc_wc.value.code is ErrorCode.UNSAFE_CONFIGURATION

    with pytest.raises(SecurityError) as exc_m2m:
        _defn(card=RelationshipCardinality.MANY_TO_MANY, allow_m2m=False)
    assert exc_m2m.value.code is ErrorCode.UNSAFE_CONFIGURATION


def test_record_matching_exact_variance_partial_unmatched_dup_ambiguous_invalid() -> None:
    amt_rule = FieldComparisonRule(
        source_field="amount",
        target_field="amount",
        mode=FieldComparisonMode.DECIMAL_FINANCIAL,
        tolerance=ToleranceRule(
            field_or_metric="amount",
            unit=ToleranceUnit.ABSOLUTE,
            threshold=Decimal("0.05"),
            currency="USD",
        ),
    )
    txt_rule = FieldComparisonRule(
        source_field="vendor",
        target_field="vendor",
        mode=FieldComparisonMode.WHITESPACE_NORMALISED,
    )
    d = _defn(strategy=MatchingStrategy.NORMALISED_KEY, rules=(amt_rule, txt_rule))
    src = [
        {"inv_id": " INV-01 ", "amount": "100.00", "vendor": "Acme  Corp"},
        {"inv_id": "INV-02", "amount": "200.00", "vendor": "Beta"},
        {"inv_id": "INV-03", "amount": "300.00", "vendor": "Gamma"},
        {"inv_id": "INV-04", "amount": "400.00", "vendor": "Delta"},
        {"inv_id": "INV-DUP", "amount": "50.00", "vendor": "Dup"},
        {"inv_id": "INV-DUP", "amount": "50.00", "vendor": "Dup"},
        {"inv_id": "INV-AMB", "amount": "75.00", "vendor": "Amb"},
        {"inv_id": "", "amount": "10.00", "vendor": "NoKey"},
    ]
    tgt = [
        {"inv_id": "inv-01", "amount": "100.00", "vendor": "acme corp"},
        {"inv_id": "INV-02", "amount": "200.03", "vendor": "Beta"},
        {"inv_id": "INV-03", "amount": "350.00", "vendor": "Gamma"},
        {"inv_id": "INV-ONLY-TGT", "amount": "999.00", "vendor": "OnlyTgt"},
        {"inv_id": "INV-DUP", "amount": "50.00", "vendor": "Dup"},
        {"inv_id": "INV-AMB", "amount": "75.00", "vendor": "Amb"},
        {"inv_id": "INV-AMB", "amount": "75.50", "vendor": "Amb2"},
    ]
    entries = match_records(src, tgt, d)
    by_key = {e.matching_keys: e for e in entries if e.matching_keys}
    assert by_key[("inv-01",)].status is ReconciliationMatchStatus.EXACT_MATCH
    assert by_key[("inv-02",)].status is ReconciliationMatchStatus.MATCHED_WITH_VARIANCE
    # Preserves actual difference inside tolerance!
    assert by_key[("inv-02",)].field_outcomes[0].difference == "-0.03"
    assert by_key[("inv-03",)].status is ReconciliationMatchStatus.PARTIAL_MATCH
    assert by_key[("inv-04",)].status is ReconciliationMatchStatus.UNMATCHED_SOURCE
    assert by_key[("inv-only-tgt",)].status is ReconciliationMatchStatus.UNMATCHED_TARGET
    assert by_key[("inv-dup",)].status is ReconciliationMatchStatus.DUPLICATE_SOURCE
    # Ambiguous never picks first candidate arbitrarily!
    amb = by_key[("inv-amb",)]
    assert amb.status is ReconciliationMatchStatus.AMBIGUOUS_MATCH
    assert len(amb.candidate_refs) == 2
    assert any(e.status is ReconciliationMatchStatus.INVALID_RECORD for e in entries)


def test_alias_date_numeric_tolerant_and_currency_guard() -> None:
    d_alias = _defn(
        strategy=MatchingStrategy.ALIAS_KEY,
        key_aliases={"ACME-OLD": "ACME-NEW"},
    )
    res_alias = match_records(
        [{"inv_id": "ACME-OLD"}], [{"inv_id": "ACME-NEW"}], d_alias
    )
    assert res_alias[0].status is ReconciliationMatchStatus.EXACT_MATCH

    d_date = _defn(
        s_keys=("dt",),
        t_keys=("dt",),
        strategy=MatchingStrategy.DATE_TOLERANT,
        date_tol=2,
    )
    res_date = match_records(
        [{"dt": "2026-01-10"}], [{"dt": "2026-01-12"}], d_date
    )
    assert res_date[0].status is ReconciliationMatchStatus.MATCHED_WITH_VARIANCE

    d_num = _defn(
        s_keys=("amt",),
        t_keys=("amt",),
        strategy=MatchingStrategy.NUMERIC_TOLERANT,
        num_tol=Decimal("0.10"),
    )
    res_num = match_records([{"amt": "100.00"}], [{"amt": "100.05"}], d_num)
    assert res_num[0].status is ReconciliationMatchStatus.MATCHED_WITH_VARIANCE

    # Incompatible currencies MUST fail loudly (never implicit conversion).
    d_cur = ReconciliationDefinition(
        reconciliation_id=ReconciliationConfigId.generate(),
        name="cur_guard",
        description="Currency test",
        version="1.0.0",
        source_dataset_ref="s",
        target_dataset_ref="t",
        source_keys=("id",),
        target_keys=("id",),
        currency_rule=__import__(
            "workora_engine.services.reporting.reconciliation_models",
            fromlist=["CurrencyRule"],
        ).CurrencyRule(source_currency_field="cur", target_currency_field="cur"),
    )
    with pytest.raises(DataError) as exc_cur:
        match_records([{"id": "1", "cur": "USD"}], [{"id": "1", "cur": "EUR"}], d_cur)
    assert exc_cur.value.code is ErrorCode.CURRENCY_MISMATCH


def test_field_comparisons_financial_null_rounding_and_e6_dedup_reuse() -> None:
    o_neg = compare_field_values(
        "-100.004",
        "-100.001",
        FieldComparisonRule(
            source_field="refund",
            target_field="refund",
            mode=FieldComparisonMode.DECIMAL_FINANCIAL,
            rounding_scale=2,
            rounding_mode=RoundingMode.HALF_UP,
        ),
    )
    assert o_neg.within_tolerance is True
    assert o_neg.exact_match is False
    assert o_neg.difference == "-0.003"

    o_null = compare_field_values(
        None,
        "0",
        FieldComparisonRule(
            source_field="amt",
            target_field="amt",
            mode=FieldComparisonMode.DECIMAL_FINANCIAL,
        ),
    )
    assert o_null.exact_match is False and o_null.is_missing_difference is True

    # Reuse E6 deduplicate_records cleanly!
    dedup = analyze_duplicates(
        [{"id": "1", "amt": "10"}, {"id": "1", "amt": "10"}],
        dataset_id="sales",
        business_key_fields=("id",),
    )
    assert dedup.count_by_classification().get("EXACT_DUPLICATE", 0) == 1


def test_aggregates_rollforward_completeness_and_critical_waiver_guard() -> None:
    src = [
        {"region": "N", "amt": "100.00", "ord": "O1"},
        {"region": "S", "amt": "50.00", "ord": "O2"},
        {"region": "S", "amt": "50.00", "ord": "O2"},
    ]
    tgt = [
        {"region": "N", "amt": "100.00", "ord": "O1"},
        {"region": "S", "amt": "99.00", "ord": "O2"},
    ]
    agg = reconcile_aggregates(
        src,
        tgt,
        (
            AggregateCheckSpec(
                name="rev_sum",
                op=AggregateOp.SUM,
                source_field="amt",
                target_field="amt",
                group_by_source=("region",),
                group_by_target=("region",),
            ),
            AggregateCheckSpec(
                name="ord_distinct",
                op=AggregateOp.COUNT_DISTINCT,
                source_field="ord",
                target_field="ord",
            ),
        ),
    )
    by_name = {a.name: a for a in agg}
    assert by_name["rev_sum"].passed is False
    assert by_name["rev_sum"].absolute_variance == Decimal("1.00")
    assert by_name["rev_sum[exhaustive_check]"].passed is True
    assert by_name["ord_distinct"].passed is True

    rf = verify_balance_rollforward(
        name="cash",
        opening_balance=Decimal("100.00"),
        movements=(Decimal("50.00"), Decimal("-20.00")),
        closing_balance=Decimal("130.00"),
    )
    assert rf.passed is True

    # Completeness distinguishes MISSING_SOURCE, ZERO_ACTIVITY, LATE_ARRIVING, PROCESSING_FAILURE!
    p_findings = check_period_completeness(
        [
            {"dt": "2026-01-15"},
            {"dt": "2026-04-02"},
        ],
        PeriodExpectationRule(
            date_field="dt",
            expected_periods=("2026-01", "2026-02", "2026-03", "2026-04", "2026-05"),
            cutoff_date=date(2026, 3, 31),
        ),
        zero_activity_periods=("2026-02",),
        failed_periods=("2026-05",),
    )
    p_map = {p.period_label: p.status for p in p_findings}
    assert p_map["2026-01"] is PeriodCompletenessStatus.COMPLETE
    assert p_map["2026-02"] is PeriodCompletenessStatus.ZERO_ACTIVITY
    assert p_map["2026-03"] is PeriodCompletenessStatus.MISSING_SOURCE
    assert p_map["2026-04"] is PeriodCompletenessStatus.LATE_ARRIVING
    assert p_map["2026-05"] is PeriodCompletenessStatus.PROCESSING_FAILURE

    # Critical waiver requires explicit authorisation!
    crit_exc = ReconciliationException(
        exception_id=ReconciliationExceptionId.generate(),
        reconciliation_id=ReconciliationConfigId.generate(),
        execution_id=ReconciliationExecutionId.generate(),
        source_ref="s",
        target_ref="t",
        record_refs=(),
        field_refs=("rev_sum",),
        exception_category="AGGREGATE_MISMATCH",
        severity=ExceptionSeverity.CRITICAL,
        description="Mismatch",
        evidence="diff=1",
        variance="1",
        applied_tolerance=None,
        recommended_investigation="Check",
    )
    with pytest.raises(ProcessingError) as exc_w:
        transition_reconciliation_exception(
            crit_exc, ExceptionStatus.WAIVED, actor="op", reason="Try auto waive"
        )
    assert exc_w.value.code is ErrorCode.INVALID_STATE_TRANSITION
    waived = transition_reconciliation_exception(
        crit_exc,
        ExceptionStatus.WAIVED,
        actor="cfo",
        reason="Immaterial rounding documented",
        allow_critical_waiver=True,
    )
    assert waived.status is ExceptionStatus.WAIVED
    assert len(waived.audit_events) == 1
