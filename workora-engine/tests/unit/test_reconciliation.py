"""Unit tests for Decimal-safe cross-dataset reconciliation and cardinality rules."""

from decimal import Decimal

import pytest

from workora_engine.core.exceptions import ErrorCode, InputError, ProcessingError
from workora_engine.services.data_processing import (
    FxRatePolicy,
    MatchStatus,
    ReconciliationConfig,
    ReconciliationStrategy,
    RelationshipType,
    SourceRecord,
    ToleranceMode,
    reconcile_datasets,
    validate_reconciliation_config,
)


def _sr(rid: str, vals: dict[str, str], ds: str = "a") -> SourceRecord:
    return SourceRecord(
        record_id=rid,
        source_dataset_id=ds,
        source_file_id=f"file_{ds}",
        source_worksheet="",
        source_row_number=2,
        values=vals,
    )


def test_exact_1to1_decimal_tolerance_and_date_tolerance() -> None:
    a = [
        _sr("a1", {"ref": "TX1", "amt": "0.30", "cur": "USD", "dt": "2026-01-01"}, "a"),
        _sr("a2", {"ref": "TX2", "amt": "100.00", "cur": "USD", "dt": "2026-01-05"}, "a"),
        _sr("a3", {"ref": "ONLY_A", "amt": "25.00", "cur": "USD", "dt": "2026-01-06"}, "a"),
    ]
    b = [
        _sr("b1", {"ref": "tx1", "amt": "0.30", "cur": "USD", "dt": "2026-01-01"}, "b"),
        _sr("b2", {"ref": "TX2", "amt": "100.04", "cur": "USD", "dt": "2026-01-07"}, "b"),
        _sr("b3", {"ref": "ONLY_B", "amt": "99.00", "cur": "USD", "dt": "2026-01-08"}, "b"),
    ]
    cfg = ReconciliationConfig(
        match_fields_a=("ref",),
        match_fields_b=("ref",),
        amount_field_a="amt",
        amount_field_b="amt",
        currency_field_a="cur",
        currency_field_b="cur",
        date_field_a="dt",
        date_field_b="dt",
        numeric_tolerance=Decimal("0.05"),
        date_tolerance_days=2,
    )
    res = reconcile_datasets(a, b, cfg)
    assert res.reconciliation_ok is True
    counts = res.count_by_status()
    assert counts == {
        "EXACT_MATCH": 1,
        "MATCHED_WITH_VARIANCE": 1,
        "UNMATCHED_SOURCE_A": 1,
        "UNMATCHED_SOURCE_B": 1,
    }
    var_grp = next(g for g in res.groups if g.status is MatchStatus.MATCHED_WITH_VARIANCE)
    assert var_grp.variance == "-0.04"
    assert var_grp.date_delta_days == 2


def test_one_to_many_many_to_one_and_partial_sum_mismatch() -> None:
    # Exact 1:N where 0.10 + 0.20 == 0.30 exactly in Decimal!
    a = [
        _sr("a1", {"ref": "INV1", "amt": "0.30", "cur": "USD"}, "a"),
        _sr("a2", {"ref": "INV2", "amt": "100.00", "cur": "USD"}, "a"),
    ]
    b = [
        _sr("b1", {"ref": "INV1", "amt": "0.10", "cur": "USD"}, "b"),
        _sr("b2", {"ref": "INV1", "amt": "0.20", "cur": "USD"}, "b"),
        _sr("b3", {"ref": "INV2", "amt": "40.00", "cur": "USD"}, "b"),
        _sr("b4", {"ref": "INV2", "amt": "50.00", "cur": "USD"}, "b"),
    ]
    cfg = ReconciliationConfig(
        relationship_type=RelationshipType.ONE_TO_MANY,
        match_fields_a=("ref",),
        match_fields_b=("ref",),
        amount_field_a="amt",
        amount_field_b="amt",
        currency_field_a="cur",
        currency_field_b="cur",
    )
    res = reconcile_datasets(a, b, cfg)
    assert res.reconciliation_ok is True
    by_ref = {g.source_a_record_ids[0]: g for g in res.groups}
    assert by_ref["a1"].status is MatchStatus.EXACT_MATCH
    assert by_ref["a1"].variance == "0.00"
    assert by_ref["a2"].status is MatchStatus.PARTIAL_MATCH
    assert by_ref["a2"].variance == "10.00"

    # Symmetric N:1 check.
    cfg_n1 = ReconciliationConfig(
        relationship_type=RelationshipType.MANY_TO_ONE,
        match_fields_a=("ref",),
        match_fields_b=("ref",),
        amount_field_a="amt",
        amount_field_b="amt",
        currency_field_a="cur",
        currency_field_b="cur",
    )
    res_n1 = reconcile_datasets(b[:2], a[:1], cfg_n1)
    assert res_n1.groups[0].status is MatchStatus.EXACT_MATCH


def test_ambiguous_1to1_currency_mismatch_fx_policy_and_percent_tolerance() -> None:
    a = [_sr("a1", {"ref": "R1", "amt": "100.00", "cur": "USD"}, "a")]
    b_dup = [
        _sr("b1", {"ref": "R1", "amt": "100.00", "cur": "USD"}, "b"),
        _sr("b2", {"ref": "R1", "amt": "100.00", "cur": "USD"}, "b"),
    ]
    cfg_11 = ReconciliationConfig(
        relationship_type=RelationshipType.ONE_TO_ONE,
        match_fields_a=("ref",),
        match_fields_b=("ref",),
        amount_field_a="amt",
        amount_field_b="amt",
        currency_field_a="cur",
        currency_field_b="cur",
    )
    res_ambig = reconcile_datasets(a, b_dup, cfg_11)
    assert res_ambig.groups[0].status is MatchStatus.AMBIGUOUS_MATCH

    # Currency mismatch WITHOUT FX policy -> CONFLICT / CURRENCY_MISMATCH.
    b_eur = [_sr("b1", {"ref": "R1", "amt": "90.00", "cur": "EUR"}, "b")]
    res_cur = reconcile_datasets(a, b_eur, cfg_11)
    assert res_cur.groups[0].status is MatchStatus.CONFLICT
    assert any(e.error_code is ErrorCode.CURRENCY_MISMATCH for e in res_cur.exceptions)

    # Explicit FX policy converts EUR -> USD cleanly.
    fx = FxRatePolicy(
        target_currency="USD",
        rate_date="2026-01-01",
        source="ECB",
        rates_to_target={"EUR": Decimal("1.10")},
    )
    cfg_fx = ReconciliationConfig(
        match_fields_a=("ref",),
        match_fields_b=("ref",),
        amount_field_a="amt",
        amount_field_b="amt",
        currency_field_a="cur",
        currency_field_b="cur",
        fx_policy=fx,
        numeric_tolerance=Decimal("1.0"),
        tolerance_mode=ToleranceMode.PERCENT,
    )
    res_fx = reconcile_datasets(a, b_eur, cfg_fx)
    assert res_fx.groups[0].fx_applied is True
    assert res_fx.groups[0].status is MatchStatus.MATCHED_WITH_VARIANCE
    assert res_fx.groups[0].variance == "1.0000"


def test_partial_multifield_match_many_to_many_guard_and_errors() -> None:
    a = [_sr("a1", {"vendor": "Acme", "dt": "2026-01-01", "ref": "X1"}, "a")]
    b = [_sr("b1", {"vendor": "Acme", "dt": "2026-01-01", "ref": "X2"}, "b")]
    cfg_partial = ReconciliationConfig(
        strategy=ReconciliationStrategy.MULTI_FIELD,
        match_fields_a=("vendor", "dt", "ref"),
        match_fields_b=("vendor", "dt", "ref"),
        partial_match_min_fields=2,
    )
    res_p = reconcile_datasets(a, b, cfg_partial)
    assert res_p.groups[0].status is MatchStatus.PARTIAL_MATCH
    assert res_p.groups[0].matched_fields == ("vendor", "dt")

    # MANY_TO_MANY rejected unless explicitly opted in.
    with pytest.raises(ProcessingError):
        validate_reconciliation_config(
            ReconciliationConfig(
                relationship_type=RelationshipType.MANY_TO_MANY,
                match_fields_a=("vendor",),
                match_fields_b=("vendor",),
                allow_many_to_many=False,
            )
        )

    # Missing required columns rejected cleanly.
    with pytest.raises(InputError):
        reconcile_datasets(
            a,
            [_sr("b1", {"other": "1"}, "b")],
            ReconciliationConfig(match_fields_a=("vendor",), match_fields_b=("vendor",)),
        )
