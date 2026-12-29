"""RBI-11 hardening, failure-injection, concurrency, backup/restore & security regression tests."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.operations.backup import (
    create_metadata_backup,
    restore_metadata_backup,
    verify_backup,
)
from workora_engine.services.reporting import (
    CustomerDashboardConfig,
    CustomerTemplateInstance,
    DashboardConfigId,
    DashboardPackageService,
    DashboardRegistry,
    ExecutionLockManager,
    RecurrenceType,
    RecurringDefinitionId,
    RecurringExecutionService,
    RecurringReportDefinition,
    ReportGenerationId,
    ReportGenerationRequest,
    ReportGenerationService,
    ReportOutputFormat,
    ReportPreparationService,
    ScheduleDefinition,
    ScheduleId,
    SourceRefreshManager,
    SourceVersionRecord,
    TemplateInstanceId,
    TemplateRegistry,
    build_initial_dashboard_catalogue,
    build_initial_template_catalogue,
    validate_csv_file,
    validate_pdf_file,
    validate_xlsx_file,
)

from workora_engine.storage import TenantExecutionContext
from workora_engine.storage.local import LocalStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def test_regression_error_code_category_fixes(tmp_path: Path) -> None:
    """Verify DEF-RBI11-001 through DEF-RBI11-004 raise ProcessingError (never ValueError)."""
    ws = tmp_path / "ws"
    storage = LocalStorageBackend(ws)

    # DEF-RBI11-001: dashboard_registry invalid selected section.
    dreg = DashboardRegistry(persist_dir=ws, context=_P181_CTX)
    for d in build_initial_dashboard_catalogue():
        dreg.register_dashboard(d)
    fin = dreg.get_dashboard("dash_finance_profitability", version="1.0.0")
    bad_dcfg = CustomerDashboardConfig(
        config_id=DashboardConfigId.generate(),
        dashboard_id=fin.dashboard_id,
        dashboard_version="1.0.0",
        tenant_id="tenant_a",
        customer_ref="acme",
        selected_sections=("no_such_section",),
    )
    with pytest.raises(ProcessingError) as exc_1:
        dreg.save_config(bad_dcfg)
    assert exc_1.value.code is ErrorCode.CONFIGURATION_ERROR

    # DEF-RBI11-004: dashboard_service non-reconciliation validation failure.
    ok_dcfg = CustomerDashboardConfig(
        config_id=DashboardConfigId.generate(),
        dashboard_id=fin.dashboard_id,
        dashboard_version="1.0.0",
        tenant_id="tenant_a",
        customer_ref="acme",
    )
    dreg.save_config(ok_dcfg)
    pkg_svc = DashboardPackageService(dreg, storage)
    with pytest.raises(ProcessingError) as exc_4:
        pkg_svc.build_package(fin, ok_dcfg, {})  # missing datasets -> non-recon blocker
    assert exc_4.value.code is ErrorCode.CONFIGURATION_ERROR

    # DEF-RBI11-002: report_service CATALOGUE_ONLY template.
    treg = TemplateRegistry(persist_dir=ws, context=_P181_CTX)
    for t in build_initial_template_catalogue():
        treg.register_template(t)
    t1 = treg.get_template("rbi_executive_management", version="1.0.0")
    t1_inst = CustomerTemplateInstance(
        instance_id=TemplateInstanceId.generate(),
        template_id=t1.template_id,
        template_version="1.0.0",
        tenant_id="tenant_a",
        customer_ref="acme",
    )
    treg.save_instance(t1_inst)
    gen = ReportGenerationService(ReportPreparationService(treg), storage)
    with pytest.raises(ProcessingError) as exc_2:
        gen.generate(
            ReportGenerationRequest(
                report_id=ReportGenerationId.generate(),
                tenant_id="tenant_a",
                customer_ref="acme",
                template_id=t1.template_id,
                template_version="1.0.0",
                instance_id=t1_inst.instance_id,
                config_version=1,
                reporting_period="2026-01",
                requested_formats=(ReportOutputFormat.PDF,),
            )
        )
    assert exc_2.value.code is ErrorCode.CONFIGURATION_ERROR

    # DEF-RBI11-003: report_service invalid customer configuration.
    t3 = treg.get_template("rbi_finance_profitability", version="1.0.0")
    t3_bad = CustomerTemplateInstance(
        instance_id=TemplateInstanceId.generate(),
        template_id=t3.template_id,
        template_version="1.0.0",
        tenant_id="tenant_a",
        customer_ref="acme",
        parameters={"unknown_param": "boom"},
    )
    treg.save_instance(t3_bad)
    with pytest.raises(ProcessingError) as exc_3:
        gen.generate(
            ReportGenerationRequest(
                report_id=ReportGenerationId.generate(),
                tenant_id="tenant_a",
                customer_ref="acme",
                template_id=t3.template_id,
                template_version="1.0.0",
                instance_id=t3_bad.instance_id,
                config_version=1,
                reporting_period="2026-01",
                requested_formats=(ReportOutputFormat.PDF,),
            )
        )
    assert exc_3.value.code is ErrorCode.CONFIGURATION_ERROR


def test_failure_injection_corrupted_outputs_symlinks_and_lock_expiry(tmp_path: Path) -> None:
    # Corrupted CSV / XLSX / PDF detected immediately.
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_bytes(b"\xff\xfe\x00invalid")
    with pytest.raises(ProcessingError) as ec:
        validate_csv_file(bad_csv)
    assert ec.value.code is ErrorCode.OUTPUT_VALIDATION_ERROR

    bad_xlsx = tmp_path / "bad.xlsx"
    bad_xlsx.write_bytes(b"PK\x03\x04corrupt")
    with pytest.raises(ProcessingError) as ex:
        validate_xlsx_file(bad_xlsx)
    assert ex.value.code is ErrorCode.OUTPUT_VALIDATION_ERROR

    bad_pdf = tmp_path / "bad.pdf"
    bad_pdf.write_bytes(b"%PDF-1.4\ntruncated")
    with pytest.raises(ProcessingError) as ep:
        validate_pdf_file(bad_pdf)
    assert ep.value.code is ErrorCode.OUTPUT_VALIDATION_ERROR

    # Symlinked persist_dir blocked across RBI registries.
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    sym = tmp_path / "sym"
    sym.symlink_to(real_dir)
    for cls in (TemplateRegistry, DashboardRegistry):
        with pytest.raises(SecurityError) as es:
            cls(persist_dir=sym, context=_P181_CTX)
        assert es.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED
    with pytest.raises(SecurityError) as es_rec:
        RecurringExecutionService(persist_dir=sym, context=_P181_CTX)
    assert es_rec.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    # Expired lock auto-evicts so crashed worker never deadlocks future runs.
    locks = ExecutionLockManager(default_ttl_seconds=60)
    locks.acquire("job_k", "exec_old", "tenant_a")
    locks._locks["job_k"] = ("exec_old", "tenant_a", time.monotonic() - 1.0)
    locks.acquire("job_k", "exec_new", "tenant_a")
    assert locks.active_count() == 1


def test_concurrency_lock_exclusivity_and_duplicate_planning(tmp_path: Path) -> None:
    locks = ExecutionLockManager(max_active_executions=10, max_per_customer=10)
    winners: list[str] = []
    conflicts = 0
    guard = threading.Lock()

    def _compete(tid: int) -> None:
        nonlocal conflicts
        try:
            locks.acquire("shared_key", f"exec_{tid}", "tenant_a")
            with guard:
                winners.append(f"exec_{tid}")
        except ProcessingError as exc:
            if exc.code is ErrorCode.DUPLICATE_EXECUTION:
                with guard:
                    conflicts += 1

    threads = [threading.Thread(target=_compete, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(winners) == 1 and conflicts == 7

    # Concurrent plan_due_runs() creates exactly ONE execution per occurrence!
    rmgr = SourceRefreshManager()
    rmgr.record_source(SourceVersionRecord("gl", 1, "a" * 64, "tenant_a"))
    svc = RecurringExecutionService(
        context=_P181_CTX, refresh_manager=rmgr, persist_dir=tmp_path / "ws"
    )
    svc.register_definition(
        RecurringReportDefinition(
            recurring_id=RecurringDefinitionId.generate(),
            name="concurrent_daily",
            tenant_id="tenant_a",
            customer_ref="acme",
            template_id="rbi_data_quality_reconciliation",
            template_version="1.0.0",
            config_ref="rtpl_1@cv1",
            required_sources=("gl",),
            schedule=ScheduleDefinition(
                schedule_id=ScheduleId.generate(),
                recurrence_type=RecurrenceType.DAILY,
                start_date=date(2026, 1, 1),
                execution_time="06:00",
            ),
        )
    )
    now = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
    created_counts: list[int] = []

    def _plan() -> None:
        res = svc.plan_due_runs(now_utc=now)
        with guard:
            created_counts.append(len(res))

    pt = [threading.Thread(target=_plan) for _ in range(6)]
    for t in pt:
        t.start()
    for t in pt:
        t.join()
    assert sum(created_counts) == 1
    assert len(svc.list_executions(tenant_id="tenant_a")) == 1


def test_backup_and_restore_roundtrip_covering_rbi_registries_and_manifests(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    treg = TemplateRegistry(persist_dir=ws, context=_P181_CTX)
    for t in build_initial_template_catalogue()[:2]:
        treg.register_template(t)
    dreg = DashboardRegistry(persist_dir=ws, context=_P181_CTX)
    dreg.register_dashboard(build_initial_dashboard_catalogue()[0])

    # Simulate DEF-RBI11-005 manifests inside reports/ and dashboards/.
    rep_m = ws / "reports" / "tenant_a" / "rrep_1_v1" / "manifest.json"
    rep_m.parent.mkdir(parents=True)
    rep_m.write_text(json.dumps({"report": "rrep_1"}), encoding="utf-8")
    dash_m = ws / "dashboards" / "tenant_a" / "rdpkg_1" / "manifest.json"
    dash_m.parent.mkdir(parents=True)
    dash_m.write_text(json.dumps({"package": "rdpkg_1"}), encoding="utf-8")

    bkp_root = tmp_path / "backups"
    bkp = create_metadata_backup(ws, bkp_root, label="rbi11_test")
    assert bkp.verified is True and bkp.file_count >= 5

    ok, errs = verify_backup(Path(bkp.backup_dir))
    assert ok is True and errs == []

    # Restore into an isolated empty workspace and verify exact files!
    restored_ws = tmp_path / "restored"
    res = restore_metadata_backup(Path(bkp.backup_dir), restored_ws)
    assert res.restored_files == bkp.file_count
    assert (restored_ws / "reports" / "tenant_a" / "rrep_1_v1" / "manifest.json").exists()
    assert (restored_ws / "dashboards" / "tenant_a" / "rdpkg_1" / "manifest.json").exists()

    # Corrupt archive fails verify_backup() cleanly!
    Path(bkp.archive_path).write_bytes(b"corrupted zip")
    ok_bad, errs_bad = verify_backup(Path(bkp.backup_dir))
    assert ok_bad is False and errs_bad
