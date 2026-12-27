"""Unit tests for RBI-3 keys, grain, entities, join safety, date dim, hierarchies & SCD."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError
from workora_engine.schema.models import InferredDataType
from workora_engine.services.reporting import (
    BusinessEntityType,
    DateDimensionConfig,
    GrainDeclaration,
    HierarchySpec,
    JoinType,
    JoinValidationOutcome,
    KeyClassification,
    RelationshipCardinality,
    RelationshipDefinition,
    RelationshipId,
    ScdConfig,
    ScdStrategy,
    analyse_candidate_keys,
    evaluate_key_columns,
    execute_safe_join,
    generate_date_dimension,
    identify_business_entity,
    resolve_reporting_date,
    validate_bridge_weights,
    validate_grain,
    validate_hierarchy,
    validate_join_safety,
    validate_scd_history,
)
from workora_engine.services.reporting.modelling_models import AnalyticalDatasetId


def test_entity_key_composite_leading_zeros_and_grain() -> None:
    ent = identify_business_entity("monthly_workforce_snapshot", ["employee_id", "month", "dept"])
    assert ent.entity_type is BusinessEntityType.EMPLOYEE
    assert ent.manual_confirmation_required is True

    # Leading-zero IDs preserved; composite tuple keys prevent 'AB'+'1' vs 'A'+'B1' collision!
    order_lines = [
        {"order_id": "AB", "line_no": "1", "sku": "001"},
        {"order_id": "A", "line_no": "B1", "sku": "001"},
        {"order_id": "001", "line_no": "1", "sku": "002"},
    ]
    grain = GrainDeclaration("One row per order line", ("order_id", "line_no"), is_confirmed=True)
    g_res = validate_grain(order_lines, grain)
    assert g_res.classification is KeyClassification.VERIFIED_UNIQUE
    assert g_res.has_leading_zeros is True

    # Non-unique single key vs null-containing key.
    dup_res = evaluate_key_columns(order_lines, ("order_id", "sku"))
    assert dup_res.classification is KeyClassification.CANDIDATE_UNIQUE
    null_res = evaluate_key_columns(
        [{"id": "1"}, {"id": "NULL"}, {"id": "2"}], ("id",)
    )
    assert null_res.classification is KeyClassification.NULL_CONTAINING

    # Bounded composite discovery finds (employee_id, month) on workforce snapshot.
    wf = [
        {"employee_id": "001", "month": "2026-01", "dept": "Ops"},
        {"employee_id": "001", "month": "2026-02", "dept": "Ops"},
        {"employee_id": "002", "month": "2026-01", "dept": "Sales"},
    ]
    cands = analyse_candidate_keys(wf, ["employee_id", "month", "dept"])
    assert any(
        c.is_composite
        and c.columns == ("employee_id", "month")
        and c.classification is KeyClassification.CANDIDATE_UNIQUE
        for c in cands
    )


def test_join_safety_blocks_revenue_multiplication_and_many_to_many() -> None:
    ds_sales = AnalyticalDatasetId.generate()
    ds_cust = AnalyticalDatasetId.generate()

    sales = [
        {"order_id": "O1", "customer_id": "C1", "revenue": "1000.00"},
        {"order_id": "O2", "customer_id": "C2", "revenue": "500.00"},
        {"order_id": "O3", "customer_id": "C_ORPHAN", "revenue": "250.00"},
    ]
    # Duplicate customer rows (C1 appears twice!) -> dangerous revenue multiplication!
    bad_customers = [
        {"customer_id": "C1", "name": "Acme Old"},
        {"customer_id": "C1", "name": "Acme New"},
        {"customer_id": "C2", "name": "Globex"},
    ]
    rel_n1 = RelationshipDefinition(
        relationship_id=RelationshipId.generate(),
        left_dataset_id=ds_sales,
        right_dataset_id=ds_cust,
        left_keys=("customer_id",),
        right_keys=("customer_id",),
        expected_cardinality=RelationshipCardinality.MANY_TO_ONE,
        join_type=JoinType.LEFT,
        max_row_expansion_ratio=1.0,
    )
    rep_bad = validate_join_safety(rel_n1, sales, bad_customers)
    assert rep_bad.outcome is JoinValidationOutcome.BLOCKED_FANOUT
    assert rep_bad.row_multiplication_detected is True
    assert rep_bad.projected_output_row_count == 4  # O1 doubled!
    with pytest.raises(DataError) as exc_fan:
        execute_safe_join(rel_n1, sales, bad_customers)
    assert exc_fan.value.code is ErrorCode.JOIN_FANOUT_DETECTED

    # Many-to-many blocked without approved bridge!
    sales_dup = [*sales, {"order_id": "O4", "customer_id": "C1", "revenue": "100.00"}]
    rep_m2m = validate_join_safety(rel_n1, sales_dup, bad_customers)
    assert rep_m2m.outcome is JoinValidationOutcome.BLOCKED_FANOUT
    assert rep_m2m.actual_cardinality is RelationshipCardinality.MANY_TO_MANY

    # Clean unique customer dim succeeds and preserves exact total revenue (1750.00)!
    good_customers = [
        {"customer_id": "C1", "name": "Acme"},
        {"customer_id": "C2", "name": "Globex"},
    ]
    joined, rep_ok = execute_safe_join(rel_n1, sales_dup, good_customers)
    assert rep_ok.actual_cardinality is RelationshipCardinality.MANY_TO_ONE
    assert rep_ok.outcome is JoinValidationOutcome.SAFE_WITH_WARNINGS  # 1 orphan row
    assert rep_ok.unmatched_left_rows == 1
    assert len(joined) == 4
    total_rev = sum(Decimal(r["revenue"]) for r in joined)
    assert total_rev == Decimal("1850.00")

    # Incompatible types blocked!
    rep_t = validate_join_safety(
        rel_n1,
        sales,
        good_customers,
        left_types={"customer_id": InferredDataType.INTEGER},
        right_types={"customer_id": InferredDataType.DATE},
    )
    assert rep_t.outcome is JoinValidationOutcome.BLOCKED_INCOMPATIBLE_TYPES

    # Expected 1:1 with duplicate left blocked as BLOCKED_CARDINALITY.
    rel_11 = RelationshipDefinition(
        relationship_id=RelationshipId.generate(),
        left_dataset_id=ds_sales,
        right_dataset_id=ds_cust,
        left_keys=("customer_id",),
        right_keys=("customer_id",),
        expected_cardinality=RelationshipCardinality.ONE_TO_ONE,
    )
    with pytest.raises(DataError) as exc_card:
        execute_safe_join(rel_11, sales_dup, good_customers)
    assert exc_card.value.code is ErrorCode.JOIN_CARDINALITY_VIOLATION

    # Bridge weight validation (exact Decimal == 1.0000).
    ok_b, errs_b = validate_bridge_weights(
        [
            {"invoice_id": "I1", "cost_centre": "A", "weight": "0.6000"},
            {"invoice_id": "I1", "cost_centre": "B", "weight": "0.4000"},
        ],
        ("invoice_id",),
        "weight",
    )
    assert ok_b is True and not errs_b
    bad_b, errs_bad = validate_bridge_weights(
        [
            {"invoice_id": "I1", "cost_centre": "A", "weight": "0.6000"},
            {"invoice_id": "I1", "cost_centre": "B", "weight": "0.5000"},
        ],
        ("invoice_id",),
        "weight",
    )
    assert bad_b is False and errs_bad


def test_date_dim_fiscal_tz_hierarchies_and_scd2() -> None:
    # Fiscal year starting April + partial month flag on 2026-04-15.
    dim_rows = generate_date_dimension(
        DateDimensionConfig(
            start_date=date(2026, 3, 30),
            end_date=date(2026, 4, 2),
            fiscal_year_start_month=4,
            timezone_name="UTC",
            as_of_date=date(2026, 4, 15),
        )
    )
    assert len(dim_rows) == 4
    mar31 = next(r for r in dim_rows if r.date_key == "2026-03-31")
    apr01 = next(r for r in dim_rows if r.date_key == "2026-04-01")
    assert mar31.fiscal_year == 2025 and mar31.fiscal_month == 12
    assert apr01.fiscal_year == 2026 and apr01.fiscal_month == 1
    assert apr01.is_partial_month is True

    # TZ-aware conversion works; naive datetime rejected!
    d_ist = resolve_reporting_date(
        datetime(2026, 1, 1, 23, 0, tzinfo=UTC), policy_timezone="Asia/Kolkata"
    )
    assert d_ist == date(2026, 1, 2)
    with pytest.raises(ProcessingError):
        resolve_reporting_date(datetime(2026, 1, 1, 12, 0), policy_timezone="UTC")

    # Hierarchy validation: valid vs conflicting parent & missing parent.
    hier = HierarchySpec("geo", "Geography", ("country", "region", "city"))
    ok_h = validate_hierarchy(
        [
            {"country": "IN", "region": "West", "city": "Mumbai"},
            {"country": "IN", "region": "West", "city": "Pune"},
        ],
        hier,
    )
    assert ok_h.valid is True
    bad_h = validate_hierarchy(
        [
            {"country": "IN", "region": "West", "city": "Mumbai"},
            {"country": "IN", "region": "South", "city": "Mumbai"},
            {"country": "IN", "region": "", "city": "Jaipur"},
        ],
        hier,
    )
    assert bad_h.valid is False
    assert bad_h.conflicting_parent_count == 1
    assert bad_h.missing_parent_count == 1

    # SCD-2: valid non-overlapping vs overlapping + multiple is_current=True!
    scd = ScdConfig(
        strategy=ScdStrategy.TYPE_2,
        business_key_columns=("customer_id",),
        effective_from_column="valid_from",
        effective_to_column="valid_to",
        is_current_column="is_current",
    )
    assert validate_scd_history(
        [
            {
                "customer_id": "C1",
                "valid_from": "2025-01-01",
                "valid_to": "2026-01-01",
                "is_current": "false",
            },
            {"customer_id": "C1", "valid_from": "2026-01-01", "valid_to": "", "is_current": "true"},
        ],
        scd,
    ).valid is True
    bad_scd = validate_scd_history(
        [
            {
                "customer_id": "C1",
                "valid_from": "2025-01-01",
                "valid_to": "2026-06-01",
                "is_current": "true",
            },
            {"customer_id": "C1", "valid_from": "2026-01-01", "valid_to": "", "is_current": "true"},
        ],
        scd,
    )
    assert bad_scd.valid is False
    assert bad_scd.overlapping_interval_count == 1
    assert bad_scd.multiple_current_count == 1
