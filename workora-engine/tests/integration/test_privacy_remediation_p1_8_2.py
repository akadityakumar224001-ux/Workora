"""Adversarial P1.8.2 remediation suite for backup, recovery, registries & recurring execution.

Strictly synthetic data, isolated temporary directories, zero external network or AI calls.
"""

from __future__ import annotations

import json
import threading
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.models import ExecutionId, JobId, JobRecord, canonical_sha256
from workora_engine.core.status import JobStatus, ServiceCode
from workora_engine.operations.backup import (
    create_metadata_backup,
    restore_metadata_backup,
)
from workora_engine.operations.recovery import (
    cleanup_orphaned_temp_resources,
    scan_incomplete_executions,
)
from workora_engine.services.document_extraction.metadata_store import DocumentMetadataStore
from workora_engine.services.document_extraction.models import (
    DocumentFormat,
    DocumentMetadata,
    DocumentValidationStatus,
    DuplicateRelation,
)
from workora_engine.services.reporting.dashboard_catalogue import build_initial_dashboard_catalogue
from workora_engine.services.reporting.dashboard_models import (
    CustomerDashboardConfig,
    DashboardConfigId,
)
from workora_engine.services.reporting.dashboard_registry import DashboardRegistry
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
from workora_engine.services.reporting.reconciliation_models import (
    ReconciliationConfigId,
    ReconciliationDefinition,
)
from workora_engine.services.reporting.reconciliation_service import (
    ReconciliationDefinitionRegistry,
)
from workora_engine.services.reporting.recurring_models import (
    RecurrenceType,
    RecurringDefinitionId,
    RecurringExecutionStatus,
    RecurringReportDefinition,
    ReportingPeriodPolicy,
    ScheduleDefinition,
    ScheduleId,
)
from workora_engine.services.reporting.recurring_service import (
    ExecutionLockManager,
    RecurringExecutionService,
    make_occurrence_id,
)
from workora_engine.services.reporting.registry import ReportingSourceRegistry
from workora_engine.services.reporting.template_catalogue import build_initial_template_catalogue
from workora_engine.services.reporting.template_models import (
    CustomerTemplateInstance,
    TemplateInstanceId,
)
from workora_engine.services.reporting.template_registry import TemplateRegistry
from workora_engine.storage import (
    LocalMetadataStore,
    LocalStorageBackend,
    TenantExecutionContext,
    TenantScopedStorageBackend,
    resolve_tenant_registry_root,
)


def _ctx(tenant_id: str, org_id: str = "org_1") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant_id,
        org_id=org_id,
        actor_id="p182_qa",
        verified_by_auth_layer=True,
    )


def _job(job_id: JobId, exec_id: ExecutionId, fp: str = "fp") -> JobRecord:
    return JobRecord(
        job_id=job_id,
        execution_id=exec_id,
        service_code=ServiceCode.DATA_PROCESSING,
        pipeline_version="1.0.0",
        config_version="1.0.0",
        config_fingerprint=canonical_sha256({"fp": fp}),
        input_files=(),
        status=JobStatus.CREATED,
    )


def _recon_def(
    rid: ReconciliationConfigId, tenant_id: str, ver: str = "1.0"
) -> ReconciliationDefinition:
    return ReconciliationDefinition(
        reconciliation_id=rid,
        name="recon_check",
        description="Synthetic check",
        version=ver,
        tenant_id=tenant_id,
        source_dataset_ref="src",
        target_dataset_ref="tgt",
        source_keys=("id",),
        target_keys=("id",),
    )


def _metric_def(name: str, tenant_id: str) -> MetricDefinition:
    return MetricDefinition(
        metric_id=MetricId.generate(),
        name=name,
        display_name=name,
        description="Synthetic metric",
        business_definition="Sum of sales amount.",
        category=MetricCategory.SALES,
        scope=MetricScope.TENANT,
        tenant_id=tenant_id,
        formula_expression="SUM(amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding(dataset_name="sales", field_name="amount"),),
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


def _rec_def(
    rid: RecurringDefinitionId,
    sid: ScheduleId,
    tenant_id: str,
    name: str,
) -> RecurringReportDefinition:
    return RecurringReportDefinition(
        recurring_id=rid,
        name=name,
        tenant_id=tenant_id,
        customer_ref=f"cust_{tenant_id}",
        template_id="rbi_data_quality_reconciliation",
        template_version="1.0.0",
        config_ref="rtpl_1@cv1",
        required_sources=(),
        period_policy=ReportingPeriodPolicy.PREVIOUS_DAY,
        schedule=ScheduleDefinition(
            schedule_id=sid,
            recurrence_type=RecurrenceType.DAILY,
            start_date=date(2026, 1, 1),
            execution_time="06:00",
            timezone_name="UTC",
        ),
    )


# ---------------------------------------------------------------------------
# Phase 1: Backup & Restore Symlink, TOCTOU, Ownership & Rollback Hardening
# ---------------------------------------------------------------------------


def test_backup_restore_blocks_symlinks_traversal_and_cross_tenant_attacks(
    tmp_path: Path,
) -> None:
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    src_ws = tmp_path / "src_ws"
    (src_ws / "tenants" / "tenant_a" / "metadata").mkdir(parents=True)
    (src_ws / "tenants" / "tenant_a" / "metadata" / "a.json").write_text(
        json.dumps({"owner": "tenant_a", "v": 1}), encoding="utf-8"
    )
    (src_ws / "tenants" / "tenant_b" / "metadata").mkdir(parents=True)
    (src_ws / "tenants" / "tenant_b" / "metadata" / "b.json").write_text(
        json.dumps({"owner": "tenant_b", "v": 1}), encoding="utf-8"
    )

    bkp_root = tmp_path / "backups"
    bkp_a = create_metadata_backup(src_ws, bkp_root, label="a", tenant_context=ctx_a)
    assert bkp_a.file_count == 1

    # 1. Symlinked tenant directory -> blocked, zero external write!
    outside = tmp_path / "outside"
    outside.mkdir()
    tgt_sym_tenant = tmp_path / "tgt_sym_tenant"
    (tgt_sym_tenant / "tenants").mkdir(parents=True)
    (tgt_sym_tenant / "tenants" / "tenant_a").symlink_to(outside)
    with pytest.raises(SecurityError) as e1:
        restore_metadata_backup(
            Path(bkp_a.backup_dir),
            tgt_sym_tenant,
            allow_overwrite_newer=True,
            tenant_context=ctx_a,
        )
    assert e1.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED
    assert list(outside.rglob("*")) == []

    # 2. Symlinked intermediate directory (`tenants`) -> blocked!
    tgt_sym_mid = tmp_path / "tgt_sym_mid"
    tgt_sym_mid.mkdir()
    (tgt_sym_mid / "tenants").symlink_to(outside)
    with pytest.raises(SecurityError) as e2:
        restore_metadata_backup(
            Path(bkp_a.backup_dir),
            tgt_sym_mid,
            allow_overwrite_newer=True,
            tenant_context=ctx_a,
        )
    assert e2.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED
    assert list(outside.rglob("*")) == []

    # 3. Dangling symlink at target_workspace_dir -> blocked!
    dangling = tmp_path / "dangling_ws"
    dangling.symlink_to(tmp_path / "does_not_exist")
    with pytest.raises(SecurityError) as e3:
        restore_metadata_backup(
            Path(bkp_a.backup_dir), dangling, tenant_context=ctx_a
        )
    assert e3.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    # 4. Tenant mismatch & missing context on tenant-bound backup -> blocked!
    tgt_ok = tmp_path / "tgt_ok"
    with pytest.raises(SecurityError) as e4:
        restore_metadata_backup(Path(bkp_a.backup_dir), tgt_ok, tenant_context=ctx_b)
    assert e4.value.code is ErrorCode.ACCESS_VIOLATION
    with pytest.raises(SecurityError) as e5:
        restore_metadata_backup(Path(bkp_a.backup_dir), tgt_ok, tenant_context=None)
    assert e5.value.code is ErrorCode.ACCESS_VIOLATION

    # 5. Legacy unscoped backup rejected when tenant_context is requested!
    bkp_legacy = create_metadata_backup(src_ws, bkp_root, label="legacy")
    with pytest.raises(SecurityError) as e6:
        restore_metadata_backup(Path(bkp_legacy.backup_dir), tgt_ok, tenant_context=ctx_a)
    assert e6.value.code is ErrorCode.ACCESS_VIOLATION

    # 6. Traversal archive entry rejected cleanly!
    bad_bkp = tmp_path / "bad_bkp"
    bad_bkp.mkdir()
    bad_zip = bad_bkp / "bad_1.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.json", "{}")
    (bad_bkp / "BACKUP_MANIFEST.json").write_text(
        json.dumps(
            {
                "backup_version": "1.0.0",
                "backup_id": "bad_1",
                "created_at": datetime.now(tz=UTC).isoformat(),
                "entries": [{"path": "../escape.json", "sha256": "0" * 64, "size_bytes": 2}],
                "content_tree_sha256": "0" * 64,
                "tenant_id": "tenant_a",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ProcessingError) as e7:
        restore_metadata_backup(bad_bkp, tgt_ok, tenant_context=ctx_a)
    assert e7.value.code is ErrorCode.OUTPUT_VALIDATION_ERROR

    # 7. Valid same-tenant restore succeeds and never writes Tenant B!
    res = restore_metadata_backup(Path(bkp_a.backup_dir), tgt_ok, tenant_context=ctx_a)
    assert res.restored_files == 1
    assert (tgt_ok / "tenants" / "tenant_a" / "metadata" / "a.json").exists()
    assert not (tgt_ok / "tenants" / "tenant_b").exists()


# ---------------------------------------------------------------------------
# Phase 2: Recovery Scan & Orphan Cleanup Tenant Isolation
# ---------------------------------------------------------------------------


def test_recovery_scan_and_cleanup_strictly_isolated_and_reject_shared_root(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    st_b = TenantScopedStorageBackend(ws, ctx_b)
    meta_a = LocalMetadataStore(ws / "meta", context=ctx_a)

    # Create distinguishable temp dirs for A, B, and unscoped root/tmp.
    (st_a.tenant_root_dir / "tmp" / "job_alpha" / "exec_alpha").mkdir(parents=True)
    (st_b.tenant_root_dir / "tmp" / "job_beta" / "exec_beta").mkdir(parents=True)
    (ws / "tmp" / "job_root" / "exec_root").mkdir(parents=True)

    rep_a = scan_incomplete_executions(st_a, meta_a)
    assert rep_a.orphaned_temp_dirs == ("tmp/job_alpha/exec_alpha",)
    assert "beta" not in json.dumps(rep_a.to_dict())
    assert "exec_root" not in json.dumps(rep_a.to_dict())

    # Mismatched storage vs metadata context rejected!
    with pytest.raises(SecurityError) as e_mix:
        scan_incomplete_executions(st_b, meta_a)
    assert e_mix.value.code is ErrorCode.ACCESS_VIOLATION

    # Generic LocalStorageBackend over a workspace containing tenants/ rejected!
    generic = LocalStorageBackend(ws)
    with pytest.raises(SecurityError) as e_gen1:
        scan_incomplete_executions(generic, meta_a)
    assert e_gen1.value.code is ErrorCode.ACCESS_VIOLATION
    with pytest.raises(SecurityError) as e_gen2:
        cleanup_orphaned_temp_resources(generic, dry_run=True)
    assert e_gen2.value.code is ErrorCode.ACCESS_VIOLATION


# ---------------------------------------------------------------------------
# Phase 3: Registry Hardening (Atomicity, Generic Storage Rejection, Hydration)
# ---------------------------------------------------------------------------


def test_metadata_stores_do_not_publish_in_memory_on_disk_failure(tmp_path: Path) -> None:
    ctx = _ctx("tenant_a", "org_a")
    meta = LocalMetadataStore(tmp_path / "meta", context=ctx)
    job = _job(JobId.generate(), ExecutionId.generate(), fp="fail_test")
    with patch.object(
        meta,
        "_atomic_write_json",
        side_effect=InfrastructureError("disk full", code=ErrorCode.DISK_FULL),
    ):
        with pytest.raises(InfrastructureError):
            meta.save_job(job)
    assert meta.get_job(job.job_id, job.execution_id) is None
    assert meta.list_jobs() == ()

    dstore = DocumentMetadataStore(tmp_path / "doc_meta", context=ctx)
    dmeta = DocumentMetadata(
        document_id="doc_" + "a" * 32,
        job_id=JobId.generate(),
        execution_id=ExecutionId.generate(),
        batch_id=None,
        original_filename="inv.pdf",
        internal_storage_filename="inv.pdf",
        storage_key=None,
        quarantine_key=None,
        detected_format=DocumentFormat.PDF,
        mime_type="application/pdf",
        file_size_bytes=123,
        sha256="b" * 64,
        ingested_at=datetime.now(tz=UTC),
        status=DocumentValidationStatus.ACCEPTED,
        eligible_for_processing=True,
        page_count=1,
        source_reference="synthetic",
        duplicate_relation=DuplicateRelation.NEW_DOCUMENT,
        duplicate_of_document_id=None,
    )
    with patch.object(
        dstore,
        "_atomic_write_json",
        side_effect=InfrastructureError("disk full", code=ErrorCode.DISK_FULL),
    ):
        with pytest.raises(InfrastructureError):
            dstore.save_document(dmeta)
    assert dstore.get_document(dmeta.document_id) is None
    assert dstore.list_documents() == ()


def test_reporting_source_metric_recon_template_dashboard_hardening(tmp_path: Path) -> None:
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    base = tmp_path / "rbi"

    # Dangling symlink rejected as PATH_TRAVERSAL_DETECTED.
    dangling = tmp_path / "dangling_reg"
    dangling.symlink_to(tmp_path / "missing_target")
    with pytest.raises(SecurityError) as e_dan:
        resolve_tenant_registry_root(dangling, ctx_a, label="probe")
    assert e_dan.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    # ReportingSourceRegistry rejects generic LocalStorageBackend and mismatched tenant storage.
    rs_reg = ReportingSourceRegistry(base, context=ctx_a)
    generic = LocalStorageBackend(base)
    st_b = TenantScopedStorageBackend(base, ctx_b)
    with pytest.raises(SecurityError):
        rs_reg.cleanup_expired_sources(generic)
    with pytest.raises(SecurityError):
        rs_reg.cleanup_expired_sources(st_b)

    # MetricRegistry rejects foreign record tenant_id and foreign caller tenant_id.
    mreg = MetricRegistry(base, context=ctx_a)
    with pytest.raises(SecurityError):
        mreg.register_metric(_metric_def("rev", "tenant_b"))
    m_a = mreg.register_metric(_metric_def("rev", "tenant_a"))
    with pytest.raises(SecurityError):
        mreg.get_metric(m_a.metric_id, tenant_id="tenant_b")
    with pytest.raises(SecurityError):
        mreg.list_metrics(tenant_id="tenant_b")

    # ReconciliationDefinitionRegistry: RLock, tenant mismatch rejection, restart hydration,
    # concurrent writes, corrupt file tolerance.
    rreg_a = ReconciliationDefinitionRegistry(persist_dir=base, context=ctx_a)
    assert hasattr(rreg_a, "_lock")
    rid = ReconciliationConfigId.generate()
    with pytest.raises(SecurityError):
        rreg_a.register(_recon_def(rid, "tenant_b"))
    rreg_a.register(_recon_def(rid, "tenant_a", ver="1.0"))
    with pytest.raises(SecurityError):
        rreg_a.get(rid, "1.0", tenant_id="tenant_b")
    rreg_a_re = ReconciliationDefinitionRegistry(persist_dir=base, context=ctx_a)
    assert rreg_a_re.get(rid, "1.0").name == "recon_check"

    # Corrupt file placed in recon folder does not break reload.
    bad_r = (
        base
        / "tenants"
        / "tenant_a"
        / "registry"
        / "reporting_reconciliations"
        / "corrupt.json"
    )
    bad_r.write_text("{bad", encoding="utf-8")
    reloaded_r = ReconciliationDefinitionRegistry(persist_dir=base, context=ctx_a)
    assert len(reloaded_r.list_definitions()) == 1

    # TemplateRegistry: restart hydration + tenant-checked save/get/list + corrupt tolerance.
    treg_a = TemplateRegistry(persist_dir=base, context=ctx_a)
    tpl = build_initial_template_catalogue()[0]
    treg_a.register_template(tpl)
    iid = TemplateInstanceId.generate()
    with pytest.raises(SecurityError):
        treg_a.save_instance(
            CustomerTemplateInstance(
                instance_id=iid,
                template_id=tpl.template_id,
                template_version=tpl.version,
                tenant_id="tenant_b",
                customer_ref="cust_b",
            )
        )
    treg_a.save_instance(
        CustomerTemplateInstance(
            instance_id=iid,
            template_id=tpl.template_id,
            template_version=tpl.version,
            tenant_id="tenant_a",
            customer_ref="cust_a",
        )
    )
    with pytest.raises(SecurityError):
        treg_a.get_instance(iid, tenant_id="tenant_b")
    treg_a_re = TemplateRegistry(persist_dir=base, context=ctx_a)
    assert treg_a_re.get_template(tpl.template_id, version=tpl.version).name == tpl.name
    assert treg_a_re.get_instance(iid, tenant_id="tenant_a").customer_ref == "cust_a"

    # DashboardRegistry: restart hydration + tenant-checked save/get.
    dreg_a = DashboardRegistry(persist_dir=base, context=ctx_a)
    dash = build_initial_dashboard_catalogue()[0]
    dreg_a.register_dashboard(dash)
    cid = DashboardConfigId.generate()
    with pytest.raises(SecurityError):
        dreg_a.save_config(
            CustomerDashboardConfig(
                config_id=cid,
                dashboard_id=dash.dashboard_id,
                dashboard_version=dash.version,
                tenant_id="tenant_b",
                customer_ref="cust_b",
            )
        )
    dreg_a.save_config(
        CustomerDashboardConfig(
            config_id=cid,
            dashboard_id=dash.dashboard_id,
            dashboard_version=dash.version,
            tenant_id="tenant_a",
            customer_ref="cust_a",
        )
    )
    with pytest.raises(SecurityError):
        dreg_a.get_config(cid, tenant_id="tenant_b")
    dreg_a_re = DashboardRegistry(persist_dir=base, context=ctx_a)
    assert dreg_a_re.get_dashboard(dash.dashboard_id, version=dash.version).name == dash.name
    assert dreg_a_re.get_config(cid, tenant_id="tenant_a").customer_ref == "cust_a"


# ---------------------------------------------------------------------------
# Phase 4: RecurringExecutionService Tenant Isolation
# ---------------------------------------------------------------------------


def test_recurring_execution_service_full_tenant_isolation(tmp_path: Path) -> None:
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    base = tmp_path / "recurring"

    # Missing / unverified context rejected.
    with pytest.raises(TypeError):
        RecurringExecutionService(persist_dir=base)  # type: ignore[call-arg]
    with pytest.raises(SecurityError):
        RecurringExecutionService(
            persist_dir=base,
            context=TenantExecutionContext(tenant_id="tenant_a", verified_by_auth_layer=False),
        )

    shared_locks = ExecutionLockManager(max_active_executions=4, max_per_customer=2)
    svc_a = RecurringExecutionService(
        context=ctx_a, lock_manager=shared_locks, persist_dir=base
    )
    svc_b = RecurringExecutionService(
        context=ctx_b, lock_manager=shared_locks, persist_dir=base
    )

    # Identical recurring_id & schedule_id across two tenants -> zero collision!
    rid = RecurringDefinitionId.generate()
    sid = ScheduleId.generate()
    svc_a.register_definition(_rec_def(rid, sid, "tenant_a", "Sales A"))
    svc_b.register_definition(_rec_def(rid, sid, "tenant_b", "Sales B"))
    assert svc_a.get_definition(rid).name == "Sales A"
    assert svc_b.get_definition(rid).name == "Sales B"

    # Cross-tenant override rejected.
    with pytest.raises(SecurityError):
        svc_a.register_definition(_rec_def(RecurringDefinitionId.generate(), sid, "tenant_b", "X"))
    with pytest.raises(SecurityError):
        svc_a.get_definition(rid, tenant_id="tenant_b")
    with pytest.raises(SecurityError):
        svc_a.plan_due_runs(now_utc=datetime(2026, 1, 2, 7, 0, tzinfo=UTC), tenant_id="tenant_b")

    # Occurrence IDs include tenant identity.
    ts = datetime(2026, 1, 2, 6, 0, tzinfo=UTC)
    assert make_occurrence_id(rid.value, ts, tenant_id="tenant_a") != make_occurrence_id(
        rid.value, ts, tenant_id="tenant_b"
    )

    # Plan & run concurrently with identical recurring_id and period!
    now = datetime(2026, 1, 2, 7, 0, tzinfo=UTC)
    runs_a = svc_a.plan_due_runs(now_utc=now)
    runs_b = svc_b.plan_due_runs(now_utc=now)
    assert len(runs_a) >= 1 and len(runs_b) >= 1

    # Hold Tenant A's lock and verify Tenant B can still execute AND Tenant A's diagnostics
    # never count Tenant B's locks!
    entered_a = threading.Event()
    release_a = threading.Event()

    def _hold_a(_r: object) -> None:
        entered_a.set()
        release_a.wait(timeout=5)

    t_a = threading.Thread(
        target=lambda: svc_a.execute_run(
            runs_a[0].execution_id, stages=(("hold", _hold_a, False),)
        )
    )
    t_a.start()
    assert entered_a.wait(timeout=3)
    assert svc_a.get_diagnostics()["active_locks"] == 1
    assert svc_b.get_diagnostics()["active_locks"] == 0

    # Tenant B executes identical recurring_id:period cleanly while A holds lock!
    res_b = svc_b.execute_run(
        runs_b[0].execution_id, stages=(("ok", lambda _r: None, False),)
    )
    assert res_b.status is RecurringExecutionStatus.COMPLETED
    release_a.set()
    t_a.join(timeout=3)

    # Restart hydration preserves definitions & executions per tenant, ignoring corrupt files.
    corrupt = (
        base
        / "tenants"
        / "tenant_a"
        / "registry"
        / "reporting_recurring"
        / "executions"
        / "bad.json"
    )
    corrupt.write_text("{broken", encoding="utf-8")
    svc_a_re = RecurringExecutionService(context=ctx_a, persist_dir=base)
    svc_b_re = RecurringExecutionService(context=ctx_b, persist_dir=base)
    assert svc_a_re.get_definition(rid).name == "Sales A"
    assert svc_b_re.get_definition(rid).name == "Sales B"
    assert len(svc_a_re.list_executions()) == len(runs_a)
    assert len(svc_b_re.list_executions()) == len(runs_b)

    # Tenant-scoped cleanup removes only Tenant A's terminal executions.
    future = datetime.now(tz=UTC) + timedelta(days=1)
    removed_a = svc_a_re.cleanup_executions(older_than=future)
    assert runs_a[0].execution_id.value in removed_a
    assert svc_b_re.get_execution(runs_b[0].execution_id).status is (
        RecurringExecutionStatus.COMPLETED
    )
