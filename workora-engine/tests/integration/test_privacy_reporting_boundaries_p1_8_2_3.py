"""Adversarial P1.8.2.3 suite verifying tenant-scoped storage boundaries across all six
remediated reporting and ingestion writers using real filesystem paths & contents.

1. reconciliation_service.py
2. modelling_service.py
3. dashboard_service.py
4. calc_service.py
5. report_service.py
6. ingestion.py::_quarantine_file_stream()

Strictly synthetic data, isolated temporary directories, zero external network or AI calls.
"""

from __future__ import annotations

import json
import threading
from datetime import date
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import ExecutionId, FileId, JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.reporting.calc_models import (
    CalculationRequest,
    CalculationRequestId,
    PeriodWindow,
)
from workora_engine.services.reporting.calc_service import ReportingCalculationService
from workora_engine.services.reporting import (
    AnalyticalDatasetId,
    AnalyticalModelVersion,
    ApprovalStatus,
    DashboardDataPreparationService,
    FactSubtype,
    FactTableSpec,
    GrainDeclaration,
    ModelId,
    ModelStatus,
    ModelTopology,
    ReportColumnSpec,
    ReportTable,
    TimeBucketGranularity,
    prepare_time_series_dataset,
)
from workora_engine.services.reporting.dashboard_catalogue import build_initial_dashboard_catalogue
from workora_engine.services.reporting.dashboard_models import (
    CustomerDashboardConfig,
    DashboardConfigId,
)
from workora_engine.services.reporting.dashboard_registry import DashboardRegistry
from workora_engine.services.reporting.dashboard_service import DashboardPackageService
from workora_engine.services.reporting.ingestion import _quarantine_file_stream
from workora_engine.services.reporting.metric_models import (
    AdditivityClass,
    AggregationMethod,
    CurrencyPolicyMode,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricId,
    MetricInputBinding,
    MetricScope,
    MetricTimeSemantics,
    TimePeriodKind,
)
from workora_engine.services.reporting.metric_registry import MetricRegistry
from workora_engine.services.reporting.modelling_service import (
    _write_json as model_write_json,
)
from workora_engine.services.reporting.reconciliation_models import (
    ReconciliationConfigId,
    ReconciliationDefinition,
)
from workora_engine.services.reporting.reconciliation_service import (
    ReconciliationDefinitionRegistry,
    ReportingReconciliationService,
)
from workora_engine.services.reporting.report_models import (
    DeliveryPolicy,
    ReportGenerationId,
    ReportGenerationRequest,
    ReportOutputFormat,
)
from workora_engine.services.reporting.report_service import (
    ReportGenerationService,
    ReportPreparationService,
)
from workora_engine.services.reporting.template_catalogue import build_initial_template_catalogue
from workora_engine.services.reporting.template_models import (
    CustomerTemplateInstance,
    TemplateInstanceId,
)
from workora_engine.services.reporting.template_registry import TemplateRegistry
from workora_engine.storage import (
    LocalStorageBackend,
    TenantExecutionContext,
    TenantScopedStorageBackend,
)


def _ctx(tenant_id: str, org_id: str = "org_1") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant_id,
        org_id=org_id,
        actor_id="p1823_qa",
        verified_by_auth_layer=True,
    )


def _metric(name: str, tenant_id: str) -> MetricDefinition:
    return MetricDefinition(
        metric_id=MetricId.generate(),
        name=name,
        display_name=name,
        description="Synthetic metric",
        business_definition="Sum of amount.",
        category=MetricCategory.SALES,
        scope=MetricScope.TENANT,
        tenant_id=tenant_id,
        formula_expression="SUM(amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding(dataset_name="sales", field_name="amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="line",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="USD"
        ),
        time_semantics=MetricTimeSemantics(
            period_kind=TimePeriodKind.CALENDAR_MONTH, date_field="dt"
        ),
    )


def test_all_six_writers_isolate_tenants_with_identical_ids_and_block_cross_tenant(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    st_b = TenantScopedStorageBackend(ws, ctx_b)
    areg_a = ArtifactRegistry(persist_dir=ws / "reg", context=ctx_a)
    areg_b = ArtifactRegistry(persist_dir=ws / "reg", context=ctx_b)
    shared_job = JobId.generate()
    shared_exec = ExecutionId.generate()
    shared_file = FileId.generate()

    # 1. Ingestion quarantine file isolation
    susp_a = tmp_path / "susp_a.bin"
    susp_b = tmp_path / "susp_b.bin"
    susp_a.write_bytes(b"PAYLOAD_A")
    susp_b.write_bytes(b"PAYLOAD_B")
    q_a = _quarantine_file_stream(st_a, shared_job, shared_file, susp_a, max_bytes=1024)
    q_b = _quarantine_file_stream(st_b, shared_job, shared_file, susp_b, max_bytes=1024)
    assert q_a is not None and q_a.startswith("tenants/tenant_a/quarantine/")
    assert q_b is not None and q_b.startswith("tenants/tenant_b/quarantine/")
    assert st_a.resolve_internal_path(q_a).read_bytes() == b"PAYLOAD_A"
    assert st_b.resolve_internal_path(q_b).read_bytes() == b"PAYLOAD_B"
    with pytest.raises(SecurityError):
        st_a.resolve_internal_path(q_b)
    assert not (ws / "quarantine").exists()

    # 2. Modelling writer isolation (identical key!)
    mk_a, _, _ = model_write_json(st_a, "models/m1/v1.json", {"owner": "A"}, context=ctx_a)
    mk_b, _, _ = model_write_json(st_b, "models/m1/v1.json", {"owner": "B"}, context=ctx_b)
    assert mk_a == "tenants/tenant_a/models/m1/v1.json"
    assert mk_b == "tenants/tenant_b/models/m1/v1.json"
    assert json.loads(st_a.resolve_internal_path(mk_a).read_text()) == {"owner": "A"}
    assert json.loads(st_b.resolve_internal_path(mk_b).read_text()) == {"owner": "B"}
    with pytest.raises(SecurityError):
        st_a.delete_object(mk_b)
    with pytest.raises(SecurityError):
        st_a.replace_object(mk_b, b"{}")
    assert not (ws / "models").exists()

    # 3. Reconciliation service outputs isolated with shared job & execution IDs
    rreg_a = ReconciliationDefinitionRegistry(persist_dir=ws, context=ctx_a)
    rreg_b = ReconciliationDefinitionRegistry(persist_dir=ws, context=ctx_b)
    rsvc_a = ReportingReconciliationService(registry=rreg_a, storage=st_a, artifact_registry=areg_a)
    rsvc_b = ReportingReconciliationService(registry=rreg_b, storage=st_b, artifact_registry=areg_b)
    rec_by_tenant = {}
    for rreg, rsvc, tid, amt in (
        (rreg_a, rsvc_a, "tenant_a", "10.00"),
        (rreg_b, rsvc_b, "tenant_b", "99.00"),
    ):
        rd = ReconciliationDefinition(
            reconciliation_id=ReconciliationConfigId.generate(),
            name="r",
            description="d",
            version="1.0.0",
            tenant_id=tid,
            source_dataset_ref="s",
            target_dataset_ref="t",
            source_keys=("id",),
            target_keys=("id",),
        )
        rreg.register(rd)
        rd = rreg.approve(rd.reconciliation_id, "1.0.0", approved_by="auditor")
        rec_by_tenant[tid] = rsvc.execute(
            rd,
            [{"id": "1", "amt": amt}],
            [{"id": "1", "amt": amt}],
            job_id=shared_job,
            core_execution_id=shared_exec,
        )
    assert not (ws / "reconciliations").exists()
    ra_arts = areg_a.list_artifacts(job_id=shared_job.value)
    rb_arts = areg_b.list_artifacts(job_id=shared_job.value)
    assert ra_arts and rb_arts
    assert all(a.storage_key.startswith("tenants/tenant_a/reconciliations/") for a in ra_arts)
    assert all(a.storage_key.startswith("tenants/tenant_b/reconciliations/") for a in rb_arts)
    with pytest.raises(SecurityError):
        st_a.resolve_internal_path(rb_arts[0].storage_key)

    # 4. Calculation service outputs isolated with shared job & execution IDs
    mreg_a = MetricRegistry(ws, context=ctx_a)
    mreg_b = MetricRegistry(ws, context=ctx_b)
    ma = mreg_a.approve_metric(
        mreg_a.register_metric(_metric("rev", "tenant_a")).metric_id, approved_by="lead"
    )
    mb = mreg_b.approve_metric(
        mreg_b.register_metric(_metric("rev", "tenant_b")).metric_id, approved_by="lead"
    )
    calc_a = ReportingCalculationService(mreg_a, storage=st_a, artifact_registry=areg_a)
    calc_b = ReportingCalculationService(mreg_b, storage=st_b, artifact_registry=areg_b)
    pw = PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31))
    calc_res_a = calc_a.execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=ma.metric_id,
            metric_version=ma.version,
            tenant_id="tenant_a",
            reporting_period=pw,
            dimensions=("region",),
            job_id=shared_job,
            execution_id=shared_exec,
        ),
        [{"dt": "2026-01-10", "region": "N", "amount": "111.00"}],
    )
    calc_res_b = calc_b.execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=mb.metric_id,
            metric_version=mb.version,
            tenant_id="tenant_b",
            reporting_period=pw,
            dimensions=("region",),
            job_id=shared_job,
            execution_id=shared_exec,
        ),
        [{"dt": "2026-01-10", "region": "S", "amount": "222.00"}],
    )
    calc_by_tenant = {"tenant_a": calc_res_a, "tenant_b": calc_res_b}
    assert not (ws / "calculations").exists()
    assert any(p.is_file() for p in (st_a.tenant_root_dir / "calculations").rglob("*.json"))
    assert any(p.is_file() for p in (st_b.tenant_root_dir / "calculations").rglob("*.json"))

    # 5. Dashboard packaging outputs isolated
    dreg_a = DashboardRegistry(persist_dir=ws, context=ctx_a)
    dreg_b = DashboardRegistry(persist_dir=ws, context=ctx_b)
    dash = next(
        d
        for d in build_initial_dashboard_catalogue()
        if d.dashboard_id.value == "dash_finance_profitability"
    )
    dprep = DashboardDataPreparationService()
    for dreg, st, areg, tid, amt in (
        (dreg_a, st_a, areg_a, "tenant_a", "111.00"),
        (dreg_b, st_b, areg_b, "tenant_b", "222.00"),
    ):
        dreg.register_dashboard(dash)
        cfg = dreg.save_config(
            CustomerDashboardConfig(
                config_id=DashboardConfigId.generate(),
                dashboard_id=dash.dashboard_id,
                dashboard_version=dash.version,
                tenant_id=tid,
                customer_ref=tid,
                reporting_period="2026-01",
                display_currency="USD",
            )
        )
        ts = prepare_time_series_dataset(
            [{"dt": "2026-01-10", "amount": amt}],
            dashboard_id=dash.dashboard_id.value,
            dashboard_version=dash.version,
            config_ref=f"{cfg.config_id.value}@cv1",
            date_field="dt",
            value_field="amount",
            granularity=TimeBucketGranularity.MONTH,
            currency="USD",
        )
        datasets = dprep.prepare_datasets(
            dash,
            cfg,
            calculation_results=(calc_by_tenant[tid],),
            reconciliation_result=rec_by_tenant[tid],
            extra_datasets={"time_series": ts},
        )
        pkg = DashboardPackageService(dreg, st, artifact_registry=areg).build_package(
            dash,
            cfg,
            datasets,
            reconciliation_result=rec_by_tenant[tid],
            allow_blocked_diagnostic=True,
            job_id=shared_job,
            execution_id=shared_exec,
        )
        assert pkg.package_dir.startswith(f"tenants/{tid}/dashboards/")
        assert (st.root_dir / pkg.package_dir / "manifest.json").exists()
        with pytest.raises(SecurityError):
            (st_b if tid == "tenant_a" else st_a).resolve_internal_path(
                f"{pkg.package_dir}/manifest.json"
            )
    assert not (ws / "dashboards").exists()

    # 6. Report generation outputs isolated (identical report_id across tenants!)
    treg_a = TemplateRegistry(persist_dir=ws, context=ctx_a)
    treg_b = TemplateRegistry(persist_dir=ws, context=ctx_b)
    tpl = next(
        t
        for t in build_initial_template_catalogue()
        if t.template_id.value == "rbi_finance_profitability"
    )
    shared_rep_id = ReportGenerationId.generate()
    for treg, mreg, st, areg, tid, metric_id, amt in (
        (treg_a, mreg_a, st_a, areg_a, "tenant_a", ma.metric_id.value, "111.00"),
        (treg_b, mreg_b, st_b, areg_b, "tenant_b", mb.metric_id.value, "222.00"),
    ):
        treg.register_template(tpl)
        inst = treg.save_instance(
            CustomerTemplateInstance(
                instance_id=TemplateInstanceId.generate(),
                template_id=tpl.template_id,
                template_version=tpl.version,
                tenant_id=tid,
                customer_ref=tid,
                selected_datasets={"ledger_transactions": "gl_jan"},
                metric_bindings={"net_revenue": (metric_id, "1.0.0")},
                parameters={"reporting_period": "2026-01", "reporting_currency": "USD"},
            )
        )
        model = AnalyticalModelVersion(
            model_id=ModelId.generate(),
            model_name="fin",
            model_version="1.0.0",
            topology=ModelTopology.FLAT,
            dataset_ids=(AnalyticalDatasetId.generate(),),
            source_versions=(("gl_jan", 1, "a" * 64),),
            profile_ids=(),
            facts=(
                FactTableSpec(
                    analytical_dataset_id=AnalyticalDatasetId.generate(),
                    name="ledger_transactions",
                    subtype=FactSubtype.TRANSACTION,
                    grain=GrainDeclaration(("id",), "line"),
                ),
            ),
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
            execution_id=shared_exec,
            job_id=shared_job,
        )
        detail = ReportTable(
            table_id="ledger",
            title="Ledger",
            columns=(
                ReportColumnSpec("id", "IDENTIFIER", False),
                ReportColumnSpec("amount", "DECIMAL", True),
            ),
            rows=({"id": "1", "amount": amt},),
            dataset_kind="detail",
        )
        rep = ReportGenerationService(
            ReportPreparationService(treg, mreg), st, artifact_registry=areg
        ).generate(
            ReportGenerationRequest(
                report_id=shared_rep_id,
                tenant_id=tid,
                customer_ref=tid,
                template_id=tpl.template_id,
                template_version=tpl.version,
                instance_id=inst.instance_id,
                config_version=inst.config_version,
                reporting_period="2026-01",
                requested_formats=(ReportOutputFormat.CSV,),
                delivery_policy=DeliveryPolicy.APPROVED_ONLY,
                job_id=shared_job,
                execution_id=shared_exec,
            ),
            model=model,
            calculation_results=(calc_by_tenant[tid],),
            reconciliation_result=rec_by_tenant[tid],
            detail_tables=(detail,),
        )
        assert rep.report_id == shared_rep_id
        assert rep.artifacts and rep.artifacts[0].artifact_id is not None
        rep_rec = next(
            a
            for a in areg.list_artifacts(job_id=shared_job.value)
            if a.artifact_id == rep.artifacts[0].artifact_id
        )
        assert rep_rec.storage_key.startswith(f"tenants/{tid}/reports/")
        with pytest.raises(SecurityError):
            (st_b if tid == "tenant_a" else st_a).resolve_internal_path(rep_rec.storage_key)
    assert not (ws / "reports").exists()
    assert any(p.is_file() for p in (st_a.tenant_root_dir / "reports").rglob("*.csv"))
    assert any(p.is_file() for p in (st_b.tenant_root_dir / "reports").rglob("*.csv"))


def test_generic_backend_symlink_traversal_and_concurrency_rejected(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    st_b = TenantScopedStorageBackend(ws, ctx_b)
    generic = LocalStorageBackend(ws)

    # Generic backend rejected on quarantine & modelling writers.
    susp = tmp_path / "s.bin"
    susp.write_bytes(b"evil")
    with pytest.raises(SecurityError) as e1:
        _quarantine_file_stream(generic, JobId.generate(), FileId.generate(), susp, max_bytes=1024)
    assert e1.value.code is ErrorCode.ACCESS_VIOLATION
    with pytest.raises(SecurityError) as e2:
        model_write_json(generic, "models/x.json", {"x": 1})
    assert e2.value.code is ErrorCode.ACCESS_VIOLATION

    # Context mismatch rejected!
    with pytest.raises(SecurityError):
        model_write_json(st_a, "models/x.json", {"x": 1}, context=ctx_b)

    # Symlinked output directory & traversal rejected with zero external write!
    outside = tmp_path / "outside"
    outside.mkdir()
    (st_a.tenant_root_dir / "models").symlink_to(outside)
    with pytest.raises(SecurityError) as e_sym:
        model_write_json(st_a, "models/escape.json", {"x": 1}, context=ctx_a)
    assert e_sym.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED
    assert list(outside.rglob("*")) == []
    with pytest.raises(SecurityError) as e_tr:
        model_write_json(st_a, "../escape.json", {"x": 1}, context=ctx_a)
    assert e_tr.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    # Concurrent tenant writes with identical key remain strictly separated!
    errs: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def _writer(st: TenantScopedStorageBackend, ctx: TenantExecutionContext, tag: str) -> None:
        barrier.wait()
        try:
            model_write_json(st, "conc/out.json", {"tag": tag}, context=ctx)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errs.append(exc)

    threads = [
        threading.Thread(
            target=_writer, args=(st_b if i % 2 else st_a, ctx_b if i % 2 else ctx_a, f"t{i}")
        )
        for i in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs
    assert (st_a.tenant_root_dir / "conc" / "out.json").exists()
    assert (st_b.tenant_root_dir / "conc" / "out.json").exists()
    assert not (ws / "conc").exists()
