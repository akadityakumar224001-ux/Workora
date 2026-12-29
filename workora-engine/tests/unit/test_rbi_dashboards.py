"""Unit tests for RBI-9 dashboard catalogue, visuals, filters, drill-downs & time series."""

from __future__ import annotations

from decimal import Decimal

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.services.reporting import (
    AnalyticalDatasetId,
    AnalyticalModelVersion,
    ApprovalStatus,
    CustomerDashboardConfig,
    DashboardConfigId,
    DashboardDataset,
    DashboardDatasetId,
    DashboardFilterDefinition,
    DashboardFilterOperator,
    DashboardRegistry,
    DataSensitivityLevel,
    DrillDownDefinition,
    ModelId,
    ModelStatus,
    ModelTopology,
    RelationshipCardinality,
    TemplateCategory,
    TemplateLifecycleStatus,
    TemplateReadinessStatus,
    TimeBucketGranularity,
    VisualisationComponentSpec,
    VisualisationType,
    apply_dashboard_filters,
    build_initial_dashboard_catalogue,
    prepare_time_series_dataset,
    validate_drilldown_against_model,
    validate_filter_condition,
    validate_visualisation_spec,
)

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _empty_model() -> AnalyticalModelVersion:
    return AnalyticalModelVersion(
        model_id=ModelId.generate(),
        model_name="fin",
        model_version="1.0.0",
        topology=ModelTopology.FLAT,
        dataset_ids=(AnalyticalDatasetId.generate(),),
        source_versions=(("s", 1, "a" * 64),),
        profile_ids=(),
        facts=(),
        dimensions=(),
        relationships=(),
        flat_dataset_id=None,
        date_dim_config={"fiscal_year_start_month": 4},
        config_fingerprint="f" * 64,
        validation_issues=(),
        status=ModelStatus.APPROVED,
        approval_status=ApprovalStatus.APPROVED,
        approved_by="arch",
        parent_model_version=None,
        execution_id=ExecutionId.generate(),
        job_id=JobId.generate(),
    )


def test_eight_dashboard_catalogue_honesty_and_registry_security() -> None:
    cat = build_initial_dashboard_catalogue()
    assert len(cat) == 8
    assert all(
        d.readiness_status
        not in {TemplateReadinessStatus.PILOT_READY, TemplateReadinessStatus.PRODUCTION_READY}
        for d in cat
    )
    blueprints = [
        d for d in cat if d.readiness_status is TemplateReadinessStatus.BLUEPRINT_DEFINED
    ]
    assert {d.dashboard_id.value for d in blueprints} == {
        "dash_data_quality_reconciliation",
        "dash_finance_profitability",
    }
    hr = next(d for d in cat if d.dashboard_id.value == "dash_hr_workforce")
    assert hr.sensitivity is DataSensitivityLevel.RESTRICTED_PII

    reg = DashboardRegistry(context=_P181_CTX)
    for d in cat:
        reg.register_dashboard(d)
    assert len(reg.list_dashboards(category=TemplateCategory.FINANCE_PROFITABILITY)) == 1
    assert len(reg.list_dashboards(readiness=TemplateReadinessStatus.CATALOGUE_ONLY)) == 6

    fin = reg.get_dashboard("dash_finance_profitability", version="1.0.0")
    with pytest.raises(ProcessingError) as exc_tr:
        reg.transition_status(fin.dashboard_id, "1.0.0", TemplateLifecycleStatus.DRAFT)
    assert exc_tr.value.code is ErrorCode.INVALID_STATE_TRANSITION

    cfg = CustomerDashboardConfig(
        config_id=DashboardConfigId.generate(),
        dashboard_id=fin.dashboard_id,
        dashboard_version="1.0.0",
        tenant_id="tenant_a",
        customer_ref="acme",
        selected_sections=("exec_overview",),
        display_currency="INR",
    )
    reg.save_config(cfg)
    with pytest.raises(SecurityError) as exc_ten:
        reg.get_config(cfg.config_id, tenant_id="tenant_b")
    assert exc_ten.value.code is ErrorCode.ACCESS_VIOLATION


def test_visualisation_validation_and_safe_fallbacks() -> None:
    ds_neg = DashboardDataset(
        dataset_id=DashboardDatasetId.generate(),
        logical_name="bd",
        dashboard_id="dash_finance_profitability",
        dashboard_version="1.0.0",
        config_ref="rdcfg_1",
        source_dataset_refs=(),
        model_version="1.0.0",
        metric_versions={},
        calculation_execution_refs=(),
        reporting_period="2026-01",
        dimensions=("cat",),
        measures=("val",),
        data_grain="cat",
        field_types={"cat": "TEXT", "val": "DECIMAL"},
        rows=({"cat": "A", "val": Decimal("10")}, {"cat": "B", "val": Decimal("-5")}),
        row_count=2,
        data_freshness="now",
        quality_status="VALID",
    )
    pie = VisualisationComponentSpec(
        component_id="p1",
        component_type=VisualisationType.PIE_CHART,
        title="Mix",
        description="Pie",
        source_dataset_id="bd",
        category_field="cat",
        y_axis_measure="val",
    )
    issues, fb = validate_visualisation_spec(pie, {"bd": ds_neg})
    assert fb is VisualisationType.BAR_CHART
    assert any("negative" in i.message for i in issues)

    bad_line = VisualisationComponentSpec(
        component_id="l1",
        component_type=VisualisationType.LINE_CHART,
        title="Trend",
        description="Missing axis",
        source_dataset_id="bd",
        y_axis_measure="nonexistent",
    )
    l_issues, l_fb = validate_visualisation_spec(bad_line, {"bd": ds_neg})
    assert l_fb is VisualisationType.TABLE
    assert any(i.blocking for i in l_issues)


def test_filters_drilldowns_and_time_series_missing_periods() -> None:
    f_num = DashboardFilterDefinition(
        filter_id="amt_f",
        dataset_ref="sales",
        field_ref="amt",
        data_type="DECIMAL",
        allowed_operators=(
            DashboardFilterOperator.GREATER_THAN,
            DashboardFilterOperator.BETWEEN,
        ),
    )
    f_hr = DashboardFilterDefinition(
        filter_id="sal_f",
        dataset_ref="hr",
        field_ref="salary",
        data_type="DECIMAL",
        allowed_operators=(DashboardFilterOperator.GREATER_THAN,),
        restricted_access_tag="hr_comp",
    )
    with pytest.raises(SecurityError) as exc_hr:
        validate_filter_condition(f_hr, DashboardFilterOperator.GREATER_THAN, 50_000)
    assert exc_hr.value.code is ErrorCode.ACCESS_VIOLATION

    with pytest.raises(ProcessingError):
        validate_filter_condition(f_num, DashboardFilterOperator.CONTAINS, "10")

    filtered = apply_dashboard_filters(
        [{"amt": "10.00"}, {"amt": "50.00"}, {"amt": None}, {"amt": "100.00"}],
        ((f_num, DashboardFilterOperator.BETWEEN, (20, 80)),),
    )
    assert filtered == ({"amt": "50.00"},)

    dd_m2m = DrillDownDefinition(
        drilldown_id="dd1",
        starting_dataset="sales",
        levels=("unit", "account", "employee_id"),
        hierarchy_name="h",
        required_cardinality=RelationshipCardinality.MANY_TO_MANY,
        restricted_dimensions=("employee_id",),
        max_depth=2,
    )
    dd_issues = validate_drilldown_against_model(
        dd_m2m, _empty_model(), requested_level="employee_id"
    )
    codes = {i.code for i in dd_issues}
    assert ErrorCode.JOIN_FANOUT_DETECTED in codes
    assert ErrorCode.RESOURCE_LIMIT_EXCEEDED in codes
    assert ErrorCode.ACCESS_VIOLATION in codes

    # Time series preserves missing periods as None (NEVER invents 0!) + TZ awareness.
    ts = prepare_time_series_dataset(
        [
            {"dt": "2026-01-31T23:30:00+00:00", "amt": "10.25"},  # Feb 1 in Asia/Kolkata!
            {"dt": "2026-03-10", "amt": "20.50"},
        ],
        dashboard_id="dash_finance_profitability",
        dashboard_version="1.0.0",
        config_ref="rdcfg_1",
        date_field="dt",
        value_field="amt",
        granularity=TimeBucketGranularity.MONTH,
        expected_periods=("2026-01", "2026-02", "2026-03"),
        timezone_name="Asia/Kolkata",
        partial_periods=("2026-03",),
        currency="INR",
    )
    by_p = {r["period"]: r for r in ts.rows}
    assert by_p["2026-01"]["value"] is None and by_p["2026-01"]["is_missing"] is True
    assert by_p["2026-02"]["value"] == Decimal("10.25")
    assert by_p["2026-03"]["is_partial"] is True
    assert ts.missing_periods == ("2026-01",)
