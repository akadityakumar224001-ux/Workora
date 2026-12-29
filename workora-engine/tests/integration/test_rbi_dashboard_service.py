"""Integration tests for RBI-9 dataset prep, validation, packaging & E9 artifact registry."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode
from workora_engine.core.models import JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregationMethod,
    ApprovalStatus,
    CalculationRequest,
    CalculationRequestId,
    CurrencyPolicyMode,
    CustomerDashboardConfig,
    DashboardConfigId,
    DashboardDataPreparationService,
    DashboardPackageService,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricId,
    MetricInputBinding,
    MetricRegistry,
    MetricTimeSemantics,
    PeriodWindow,
    ReconciliationConfigId,
    ReconciliationDefinition,
    ReleaseEligibility,
    ReportingCalculationService,
    ReportingReconciliationService,
    TimeBucketGranularity,
    TimePeriodKind,
    build_initial_dashboard_catalogue,
    prepare_time_series_dataset,
)
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def test_end_to_end_dashboard_package_manifest_checksums_and_gates(tmp_path: Path) -> None:
    storage = TenantScopedStorageBackend(tmp_path / "ws", _P181_CTX)
    areg = ArtifactRegistry(persist_dir=storage.root_dir / "registry", context=_TEST_TENANT_CTX)
    dreg = __import__(
        "workora_engine.services.reporting.dashboard_registry",
        fromlist=["DashboardRegistry"],
    ).DashboardRegistry(persist_dir=storage.root_dir, context=_P181_CTX)
    for d in build_initial_dashboard_catalogue():
        dreg.register_dashboard(d)
    fin = dreg.get_dashboard("dash_finance_profitability", version="1.0.0")

    cfg = CustomerDashboardConfig(
        config_id=DashboardConfigId.generate(),
        dashboard_id=fin.dashboard_id,
        dashboard_version="1.0.0",
        tenant_id="tenant_a",
        customer_ref="acme_india",
        reporting_period="2026-01",
        display_currency="INR",
    )
    dreg.save_config(cfg)

    mreg = MetricRegistry(persist_dir=storage.root_dir, context=_P181_CTX)
    m_rev = MetricDefinition(
        metric_id=MetricId.generate(),
        name="net_revenue",
        display_name="Net Revenue",
        description="Rev",
        business_definition="Sum of amount",
        category=MetricCategory.FINANCIAL,
        formula_expression="SUM(amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("Sales", "amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="transaction_line",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="INR"
        ),
        time_semantics=MetricTimeSemantics(
            period_kind=TimePeriodKind.CALENDAR_MONTH, date_field="posting_date"
        ),
    )
    mreg.register_metric(m_rev)
    m_app = mreg.approve_metric(m_rev.metric_id, approved_by="cfo")
    rows = [
        {
            "txn_id": "T1",
            "posting_date": "2026-01-10",
            "region": "N",
            "amount": "100.10",
            "currency": "INR",
        },
        {
            "txn_id": "T2",
            "posting_date": "2026-01-20",
            "region": "S",
            "amount": "200.20",
            "currency": "INR",
        },
    ]
    calc_res = ReportingCalculationService(mreg).execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=m_app.metric_id,
            metric_version="1.0.0",
            reporting_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
            dimensions=("region",),
            currency_column="currency",
        ),
        rows,
    )
    rec_svc = ReportingReconciliationService(tenant_context=_P181_CTX)
    rec_ok = rec_svc.execute(
        ReconciliationDefinition(
            reconciliation_id=ReconciliationConfigId.generate(),
            name="gl",
            description="ok",
            version="1.0.0",
            source_dataset_ref="sales",
            target_dataset_ref="sales",
            source_keys=("txn_id",),
            target_keys=("txn_id",),
            approval_status=ApprovalStatus.APPROVED,
        ),
        rows,
        rows,
    )
    ts = prepare_time_series_dataset(
        rows,
        dashboard_id=fin.dashboard_id.value,
        dashboard_version="1.0.0",
        config_ref=f"{cfg.config_id.value}@cv1",
        date_field="posting_date",
        value_field="amount",
        granularity=TimeBucketGranularity.MONTH,
        currency="INR",
    )

    prep = DashboardDataPreparationService()
    datasets = prep.prepare_datasets(
        fin,
        cfg,
        calculation_results=(calc_res,),
        reconciliation_result=rec_ok,
        extra_datasets={"time_series": ts},
    )
    assert {"kpi_summary", "category_breakdown", "time_series", "quality_summary",
            "reconciliation_summary", "exceptions"}.issubset(datasets.keys())

    pkg_svc = DashboardPackageService(dreg, storage, artifact_registry=areg)
    job = JobId.generate()
    pkg = pkg_svc.build_package(
        fin, cfg, datasets, reconciliation_result=rec_ok, job_id=job
    )
    assert pkg.release_eligibility is ReleaseEligibility.ELIGIBLE
    assert pkg.artifact_id is not None
    assert len(areg.list_artifacts(job_id=job.value)) == 1

    manifest_path = storage.root_dir / pkg.package_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["vendor_neutral_schema"] == "workora.dashboard.package.v1"
    assert "datasets/kpi_summary.json" in manifest["files"]
    assert "visualisations.json" in manifest["files"]
    assert "drilldowns.json" in manifest["files"]

    # Idempotent rerun hits cache!
    pkg_hit = pkg_svc.build_package(fin, cfg, datasets, reconciliation_result=rec_ok)
    assert pkg_hit.cache_hit is True

    # BLOCKED reconciliation refuses packaging unless allow_blocked_diagnostic=True!
    rec_blk = rec_svc.execute(
        ReconciliationDefinition(
            reconciliation_id=ReconciliationConfigId.generate(),
            name="gl_blk",
            description="unapproved",
            version="1.0.0",
            source_dataset_ref="sales",
            target_dataset_ref="sales",
            source_keys=("txn_id",),
            target_keys=("txn_id",),
            approval_status=ApprovalStatus.PENDING_REVIEW,
        ),
        rows,
        rows,
    )
    with pytest.raises(DataError) as exc_blk:
        pkg_svc.build_package(fin, cfg, datasets, reconciliation_result=rec_blk)
    assert exc_blk.value.code is ErrorCode.RECONCILIATION_MISMATCH
