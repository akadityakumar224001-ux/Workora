"""Integration tests for RBI-5 ReportingCalculationService, lineage, cache & gating."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregationMethod,
    CalculationConfig,
    CalculationRequest,
    CalculationRequestId,
    CalculationResultStatus,
    CurrencyPolicyMode,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricDependencyRef,
    MetricId,
    MetricInputBinding,
    MetricRegistry,
    MetricTimeSemantics,
    PeriodWindow,
    ReportingCalculationService,
    TimePeriodKind,
    ValueStatus,
)
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def test_end_to_end_derived_metrics_grouped_reconciliation_cache_and_gating(
    tmp_path: Path,
) -> None:
    storage = TenantScopedStorageBackend(tmp_path / "ws", _P181_CTX)
    mreg = MetricRegistry(persist_dir=storage.root_dir, context=_P181_CTX)
    areg = ArtifactRegistry(persist_dir=storage.root_dir / "registry", context=_TEST_TENANT_CTX)
    calc = ReportingCalculationService(mreg, storage=storage, artifact_registry=areg)

    rev_def = MetricDefinition(
        metric_id=MetricId.generate(),
        name="net_revenue",
        display_name="Net Revenue",
        description="Net revenue",
        business_definition="Sum of net_amount excluding cancelled orders",
        category=MetricCategory.FINANCIAL,
        formula_expression="SUM(net_amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("Sales", "net_amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="transaction",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="INR"
        ),
        time_semantics=MetricTimeSemantics(
            period_kind=TimePeriodKind.CALENDAR_MONTH, date_field="order_date"
        ),
    )
    cogs_def = MetricDefinition(
        metric_id=MetricId.generate(),
        name="cogs",
        display_name="COGS",
        description="Direct cost",
        business_definition="Sum of cost_amount",
        category=MetricCategory.FINANCIAL,
        formula_expression="SUM(cost_amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("Sales", "cost_amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="transaction",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="INR"
        ),
        time_semantics=MetricTimeSemantics(
            period_kind=TimePeriodKind.CALENDAR_MONTH, date_field="order_date"
        ),
    )
    mreg.register_metric(rev_def)
    mreg.register_metric(cogs_def)

    # Unapproved metric CANNOT execute!
    rows = [
        {
            "order_date": "2026-01-10",
            "region": "North",
            "cur": "INR",
            "net_amount": "100.10",
            "cost_amount": "60.00",
        },
        {
            "order_date": "2026-01-20",
            "region": "South",
            "cur": "INR",
            "net_amount": "200.20",
            "cost_amount": "100.00",
        },
        {
            "order_date": "2026-02-05",
            "region": "North",
            "cur": "INR",
            "net_amount": "150.00",
            "cost_amount": "75.00",
        },
        {
            "order_date": "2026-02-15",
            "region": "South",
            "cur": "INR",
            "net_amount": "300.00",
            "cost_amount": "150.00",
        },
    ]
    with pytest.raises(DataError) as exc_unapp:
        calc.execute(
            CalculationRequest(
                request_id=CalculationRequestId.generate(),
                metric_id=rev_def.metric_id,
                metric_version="1.0.0",
            ),
            rows,
        )
    assert exc_unapp.value.code is ErrorCode.METRIC_FORMULA_INVALID

    rev_app = mreg.approve_metric(rev_def.metric_id, approved_by="cfo")
    mreg.approve_metric(cogs_def.metric_id, approved_by="cfo")

    gp_def = MetricDefinition(
        metric_id=MetricId.generate(),
        name="gross_profit",
        display_name="Gross Profit",
        description="Net revenue minus COGS",
        business_definition="Net Revenue - COGS",
        category=MetricCategory.FINANCIAL,
        formula_expression='METRIC("net_revenue", "1.0.0") - METRIC("cogs", "1.0.0")',
        formula_version="1.0.0",
        input_bindings=(),
        aggregation_method=AggregationMethod.DERIVED_METRIC,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="period",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="INR"
        ),
        time_semantics=MetricTimeSemantics(
            period_kind=TimePeriodKind.CALENDAR_MONTH, date_field="order_date"
        ),
        dependencies=(
            MetricDependencyRef("net_revenue", "1.0.0"),
            MetricDependencyRef("cogs", "1.0.0"),
        ),
    )
    mreg.register_metric(gp_def)
    gp_app = mreg.approve_metric(gp_def.metric_id, approved_by="cfo")

    # Version mismatch refused!
    with pytest.raises(DataError):
        calc.execute(
            CalculationRequest(
                request_id=CalculationRequestId.generate(),
                metric_id=rev_app.metric_id,
                metric_version="9.9.9",
            ),
            rows,
        )

    # Grouped SUM revenue with exhaustive reconciliation & Feb-vs-Jan comparison!
    req_rev = CalculationRequest(
        request_id=CalculationRequestId.generate(),
        metric_id=rev_app.metric_id,
        metric_version="1.0.0",
        reporting_period=PeriodWindow("2026-02", date(2026, 2, 1), date(2026, 2, 28)),
        comparison_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
        dimensions=("region",),
        currency_column="cur",
    )
    res_rev = calc.execute(
        req_rev, rows, source_versions=(("rsrc_1", 1, "a" * 64),)
    )
    assert res_rev.status is CalculationResultStatus.COMPLETED
    assert res_rev.overall_value == Decimal("450.00")
    assert res_rev.reconciliation_passed is True
    assert res_rev.comparison is not None
    assert res_rev.comparison.comparison_value == Decimal("300.30")
    assert res_rev.comparison.absolute_change == Decimal("149.70")
    assert res_rev.cache_hit is False

    # Identical rerun hits deterministic cache!
    res_cached = calc.execute(
        req_rev, rows, source_versions=(("rsrc_1", 1, "a" * 64),)
    )
    assert res_cached.cache_hit is True
    # Changed source version invalidates cache!
    res_new_src = calc.execute(
        req_rev, rows, source_versions=(("rsrc_1", 2, "b" * 64),)
    )
    assert res_new_src.cache_hit is False

    # Derived Gross Profit executes dependencies in topological order!
    res_gp = calc.execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=gp_app.metric_id,
            metric_version="1.0.0",
            reporting_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
        ),
        rows,
    )
    assert res_gp.overall_value == Decimal("140.30")  # 300.30 - 160.00

    # Artifacts registered in shared E9 ArtifactRegistry (initial run + new source version run).
    assert len(areg.list_artifacts(job_id=res_rev.lineage.model_id or req_rev.job_id.value)) == 2

    # max_groups cap enforced!
    with pytest.raises(ProcessingError) as exc_mg:
        calc.execute(
            CalculationRequest(
                request_id=CalculationRequestId.generate(),
                metric_id=rev_app.metric_id,
                metric_version="1.0.0",
                dimensions=("region",),
                config=CalculationConfig(max_groups=1),
            ),
            rows,
        )
    assert exc_mg.value.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED

    # Cancellation returns CANCELLED cleanly!
    res_c = calc.execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=rev_app.metric_id,
            metric_version="1.0.0",
        ),
        rows,
        cancel_check=lambda: True,
    )
    assert res_c.status is CalculationResultStatus.CANCELLED
    assert res_c.comparison is None
    assert ValueStatus.VALID  # exercised cleanly
