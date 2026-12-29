"""Adversarial P1.8.2.1 suite: MetricRegistry override, ZIP limits, TOCTOU, operator restore,
recurring parent ownership, and hydration observability.

Strictly synthetic data, isolated temporary directories, zero external network or AI calls.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.models import canonical_sha256
from workora_engine.operations.backup import (
    create_metadata_backup,
    restore_metadata_backup,
    verify_backup,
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
    MetricStatus,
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
    RecurringReportDefinition,
    ReportingPeriodPolicy,
    ScheduleDefinition,
    ScheduleId,
)
from workora_engine.services.reporting.recurring_service import RecurringExecutionService
from workora_engine.services.reporting.template_catalogue import build_initial_template_catalogue
from workora_engine.services.reporting.template_registry import TemplateRegistry
from workora_engine.storage import TenantExecutionContext


def _ctx(tenant_id: str, org_id: str = "org_1") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant_id,
        org_id=org_id,
        actor_id="p1821_qa",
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


def _build_custom_backup(
    backup_dir: Path,
    entries: list[tuple[str, bytes, int]],
    *,
    backup_id: str = "bkp_test",
    tenant_id: str | None = "tenant_a",
    compress: int = zipfile.ZIP_DEFLATED,
) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    zip_path = backup_dir / f"{backup_id}.zip"
    manifest_entries = []
    tree_items = []
    with zipfile.ZipFile(zip_path, "w", compression=compress) as zf:
        for rel, data, attr in entries:
            zi = zipfile.ZipInfo(rel)
            if attr:
                zi.external_attr = attr
            zf.writestr(zi, data, compress_type=compress)
            sha = hashlib.sha256(data).hexdigest()
            manifest_entries.append({"path": rel, "sha256": sha, "size_bytes": len(data)})
            tree_items.append({"path": rel, "sha256": sha, "size_bytes": len(data)})
    tree_sha = canonical_sha256(sorted(tree_items, key=lambda i: str(i["path"])))
    manifest: dict[str, object] = {
        "backup_version": "1.0.0",
        "backup_id": backup_id,
        "created_at": datetime.now(tz=UTC).isoformat(),
        "entries": manifest_entries,
        "content_tree_sha256": tree_sha,
    }
    if tenant_id is not None:
        manifest["tenant_id"] = tenant_id
    (backup_dir / "BACKUP_MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    return backup_dir


# ---------------------------------------------------------------------------
# Phase 1: MetricRegistry & TemplateRegistry create_new_version() Override
# ---------------------------------------------------------------------------


def test_metric_and_template_create_new_version_block_ownership_overrides(
    tmp_path: Path,
) -> None:
    ctx_a = _ctx("tenant_a", "org_a")
    mreg = MetricRegistry(tmp_path / "mr", context=ctx_a)
    base = mreg.register_metric(_metric("rev", "tenant_a"))
    before_ids = {m.metric_id.value for m in mreg.list_metrics()}
    defs_dir = tmp_path / "mr" / "tenants" / "tenant_a" / "registry" / "reporting_metrics" / (
        "definitions"
    )
    before_files = set(defs_dir.glob("*.json"))

    for bad_kwargs in (
        {"tenant_id": "tenant_b"},
        {"scope": MetricScope.GLOBAL},
        {"org_id": "org_b"},
        {"status": MetricStatus.APPROVED},
        {"approved_by": "spoofed"},
        {"metric_id": MetricId.generate()},
    ):
        with pytest.raises(SecurityError) as exc:
            mreg.create_new_version(
                base.metric_id, new_version="2.0.0", actor="attacker", **bad_kwargs
            )
        assert exc.value.code is ErrorCode.ACCESS_VIOLATION

    # Memory and disk completely unchanged after rejected attempts!
    assert {m.metric_id.value for m in mreg.list_metrics()} == before_ids
    assert set(defs_dir.glob("*.json")) == before_files

    # Legitimate same-tenant version creation succeeds and preserves owner on restart!
    v2 = mreg.create_new_version(
        base.metric_id, new_version="2.0.0", actor="analyst", description="Updated"
    )
    assert v2.tenant_id == "tenant_a"
    mreg_re = MetricRegistry(tmp_path / "mr", context=ctx_a)
    assert mreg_re.get_metric(v2.metric_id, tenant_id="tenant_a").tenant_id == "tenant_a"

    # TemplateRegistry also blocks ownership/identity/lifecycle overrides in create_new_version().
    treg = TemplateRegistry(persist_dir=tmp_path / "tr", context=ctx_a)
    tpl = build_initial_template_catalogue()[0]
    treg.register_template(tpl)
    with pytest.raises(SecurityError) as t_exc:
        treg.create_new_version(
            tpl.template_id, tpl.version, "9.0.0", tenant_id="tenant_b"
        )
    assert t_exc.value.code is ErrorCode.ACCESS_VIOLATION


# ---------------------------------------------------------------------------
# Phase 2: Backup ZIP Resource-Exhaustion Limits
# ---------------------------------------------------------------------------


def test_backup_zip_limits_reject_bombs_oversized_entries_and_bad_archives(
    tmp_path: Path,
) -> None:
    ctx_a = _ctx("tenant_a", "org_a")

    # 1. Single oversized entry rejected by verify_backup & restore_metadata_backup.
    big_data = b"{" + b'"a":' + b'"' + b"x" * 2048 + b'"}'
    b_single = _build_custom_backup(
        tmp_path / "b_single",
        [("tenants/tenant_a/meta/big.json", big_data, 0)],
        compress=zipfile.ZIP_STORED,
    )
    ok, errs = verify_backup(b_single, max_entry_bytes=512)
    assert ok is False and any("max_entry_bytes" in e for e in errs)
    tgt = tmp_path / "tgt_lim"
    with pytest.raises(ProcessingError) as e_single:
        restore_metadata_backup(b_single, tgt, tenant_context=ctx_a, max_entry_bytes=512)
    assert e_single.value.code is ErrorCode.OUTPUT_VALIDATION_ERROR
    assert not tgt.exists()

    # 2. Cumulative uncompressed size limit exceeded across multiple small files.
    b_cum = _build_custom_backup(
        tmp_path / "b_cum",
        [
            ("tenants/tenant_a/meta/f1.json", b"a" * 300, 0),
            ("tenants/tenant_a/meta/f2.json", b"b" * 300, 0),
        ],
        compress=zipfile.ZIP_STORED,
    )
    ok_c, errs_c = verify_backup(b_cum, max_total_bytes=500, max_entry_bytes=400)
    assert ok_c is False and any("max_total_bytes" in e for e in errs_c)

    # 3. Excessive entry count rejected.
    b_cnt = _build_custom_backup(
        tmp_path / "b_cnt",
        [(f"tenants/tenant_a/meta/e{i}.json", b"{}", 0) for i in range(5)],
        compress=zipfile.ZIP_STORED,
    )
    ok_n, errs_n = verify_backup(b_cnt, max_entries=3)
    assert ok_n is False and any("max_entries" in e for e in errs_n)

    # 4. Excessive compression ratio rejected (small synthetic repetitive payload).
    rep_data = b"A" * 50_000
    b_ratio = _build_custom_backup(
        tmp_path / "b_ratio",
        [("tenants/tenant_a/meta/rep.json", rep_data, 0)],
        compress=zipfile.ZIP_DEFLATED,
    )
    ok_r, errs_r = verify_backup(b_ratio, max_compression_ratio=20.0)
    assert ok_r is False and any("compression ratio" in e.lower() for e in errs_r)

    # 5. Symlink archive entry rejected.
    b_sym = _build_custom_backup(
        tmp_path / "b_sym",
        [("tenants/tenant_a/meta/link.json", b"/etc/passwd", (stat.S_IFLNK | 0o777) << 16)],
        compress=zipfile.ZIP_STORED,
    )
    ok_s, errs_s = verify_backup(b_sym)
    assert ok_s is False and any("non-regular" in e for e in errs_s)

    # 6. Negative declared size_bytes in manifest rejected.
    b_neg = _build_custom_backup(
        tmp_path / "b_neg", [("tenants/tenant_a/meta/ok.json", b"{}", 0)]
    )
    mp = b_neg / "BACKUP_MANIFEST.json"
    m = json.loads(mp.read_text(encoding="utf-8"))
    m["entries"][0]["size_bytes"] = -5
    mp.write_text(json.dumps(m), encoding="utf-8")
    ok_neg, _ = verify_backup(b_neg)
    assert ok_neg is False

    # 7. Corrupt / truncated ZIP rejected cleanly.
    b_cor = _build_custom_backup(
        tmp_path / "b_cor", [("tenants/tenant_a/meta/ok.json", b"{}", 0)]
    )
    (b_cor / "bkp_test.zip").write_bytes(b"PK\x03\x04truncated")
    ok_cor, _ = verify_backup(b_cor)
    assert ok_cor is False

    # 8. Valid backup within limits succeeds cleanly.
    b_ok = _build_custom_backup(
        tmp_path / "b_ok", [("tenants/tenant_a/meta/ok.json", b'{"ok":true}', 0)]
    )
    assert verify_backup(b_ok, max_total_bytes=10_000, max_entry_bytes=5_000, max_entries=5)[0]
    res = restore_metadata_backup(b_ok, tgt, tenant_context=ctx_a)
    assert res.restored_files == 1


# ---------------------------------------------------------------------------
# Phase 3 & 4: dir_fd Rollback + Unbound Operator Restore Isolation
# ---------------------------------------------------------------------------


def test_backup_rollback_preserves_live_file_and_unbound_restore_blocks_existing_tenant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")

    # 1. Ordinary operator backup (no tenant path) restores cleanly without context.
    ws_op = tmp_path / "ws_op"
    (ws_op / "metadata").mkdir(parents=True)
    (ws_op / "metadata" / "sys.json").write_text('{"sys":1}', encoding="utf-8")
    b_op = create_metadata_backup(ws_op, tmp_path / "bkps", label="op")
    tgt_op = tmp_path / "tgt_op"
    assert restore_metadata_backup(Path(b_op.backup_dir), tgt_op).restored_files == 1

    # 2. Unbound backup touching existing tenants/tenant_a/ fails even with allow_overwrite_newer!
    ws_unb = tmp_path / "ws_unb"
    (ws_unb / "tenants" / "tenant_a" / "metadata").mkdir(parents=True)
    (ws_unb / "tenants" / "tenant_a" / "metadata" / "t.json").write_text(
        '{"v":1}', encoding="utf-8"
    )
    b_unb = create_metadata_backup(ws_unb, tmp_path / "bkps", label="unb_tenant")

    tgt_shared = tmp_path / "tgt_shared"
    live_a = tgt_shared / "tenants" / "tenant_a" / "metadata" / "t.json"
    live_a.parent.mkdir(parents=True)
    live_a.write_text('{"v":999}', encoding="utf-8")
    live_b = tgt_shared / "tenants" / "tenant_b" / "metadata" / "b.json"
    live_b.parent.mkdir(parents=True)
    live_b.write_text('{"owner":"b"}', encoding="utf-8")

    with pytest.raises(SecurityError) as e_unb:
        restore_metadata_backup(
            Path(b_unb.backup_dir), tgt_shared, allow_overwrite_newer=True
        )
    assert e_unb.value.code is ErrorCode.ACCESS_VIOLATION
    assert live_a.read_text(encoding="utf-8") == '{"v":999}'
    assert live_b.read_text(encoding="utf-8") == '{"owner":"b"}'

    # 3. Tenant-bound mid-restore failure rolls back cleanly via dir_fd, preserving live file!
    b_a = _build_custom_backup(
        tmp_path / "b_a_2",
        [
            ("tenants/tenant_a/metadata/t.json", b'{"v":2}', 0),
            ("tenants/tenant_a/metadata/t2.json", b'{"v":2}', 0),
        ],
        tenant_id="tenant_a",
    )
    orig_replace = os.replace
    calls = {"n": 0}

    def _fail_second(src: object, dst: object, **kw: object) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(28, "simulated disk full")
        orig_replace(src, dst, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", _fail_second)
    with pytest.raises(Exception):
        restore_metadata_backup(
            b_a, tgt_shared, allow_overwrite_newer=True, tenant_context=ctx_a
        )
    monkeypatch.setattr(os, "replace", orig_replace)
    assert live_a.read_text(encoding="utf-8") == '{"v":999}'
    assert live_b.read_text(encoding="utf-8") == '{"owner":"b"}'
    assert not (tgt_shared / "tenants" / "tenant_a" / "metadata" / "t2.json").exists()

    # 4. Bound Tenant B cannot restore Tenant A's backup.
    with pytest.raises(SecurityError):
        restore_metadata_backup(b_a, tgt_shared, allow_overwrite_newer=True, tenant_context=ctx_b)


# ---------------------------------------------------------------------------
# Phase 5: RecurringExecutionService Parent Execution Ownership
# ---------------------------------------------------------------------------


def test_recurring_trigger_manual_run_validates_parent_ownership(tmp_path: Path) -> None:
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    base = tmp_path / "rec"
    svc_a = RecurringExecutionService(context=ctx_a, persist_dir=base)
    svc_b = RecurringExecutionService(context=ctx_b, persist_dir=base)

    rid = RecurringDefinitionId.generate()
    sid = ScheduleId.generate()
    for svc, tid in ((svc_a, "tenant_a"), (svc_b, "tenant_b")):
        svc.register_definition(
            RecurringReportDefinition(
                recurring_id=rid,
                name=f"run_{tid}",
                tenant_id=tid,
                customer_ref=tid,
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
        )

    parent_a = svc_a.trigger_manual_run(rid, actor="ops", reason="initial")
    parent_b = svc_b.trigger_manual_run(rid, actor="ops", reason="initial")

    # Foreign tenant parent_execution_id rejected before creating child record!
    with pytest.raises(DataError) as e_cross:
        svc_a.trigger_manual_run(
            rid,
            actor="ops",
            reason="spoofed parent",
            parent_execution_id=parent_b.execution_id.value,
        )
    assert e_cross.value.code is ErrorCode.SOURCE_NOT_FOUND
    assert len(svc_a.list_executions()) == 1

    # Nonexistent parent_execution_id rejected!
    with pytest.raises(DataError):
        svc_a.trigger_manual_run(
            rid,
            actor="ops",
            reason="missing parent",
            parent_execution_id="rex_0" + "0" * 31,
        )
    assert len(svc_a.list_executions()) == 1

    # Valid same-tenant parent succeeds!
    child_a = svc_a.trigger_manual_run(
        rid,
        actor="ops",
        reason="rerun",
        parent_execution_id=parent_a.execution_id.value,
    )
    assert child_a.parent_execution_id == parent_a.execution_id.value


# ---------------------------------------------------------------------------
# Phase 6: Hydration Observability
# ---------------------------------------------------------------------------


def test_hydration_status_reports_malformed_and_mismatched_without_deleting_files(
    tmp_path: Path,
) -> None:
    ctx_a = _ctx("tenant_a", "org_a")
    base = tmp_path / "hyd"

    # ReconciliationDefinitionRegistry
    rreg = ReconciliationDefinitionRegistry(persist_dir=base, context=ctx_a)
    rid = ReconciliationConfigId.generate()
    rreg.register(
        ReconciliationDefinition(
            reconciliation_id=rid,
            name="r1",
            description="d",
            version="1.0",
            tenant_id="tenant_a",
            source_dataset_ref="s",
            target_dataset_ref="t",
            source_keys=("id",),
            target_keys=("id",),
        )
    )
    rdir = base / "tenants" / "tenant_a" / "registry" / "reporting_reconciliations"
    bad_r = rdir / "bad.json"
    bad_r.write_text("{not_json", encoding="utf-8")
    foreign_r = rdir / "foreign.json"
    foreign_r.write_text(
        json.dumps(
            {
                **rreg.get(rid, "1.0").to_dict(),
                "tenant_id": "tenant_b",
            }
        ),
        encoding="utf-8",
    )
    rreg_re = ReconciliationDefinitionRegistry(persist_dir=base, context=ctx_a)
    st_r = rreg_re.hydration_status
    assert st_r.loaded_count == 1
    assert st_r.skipped_malformed_count == 1
    assert st_r.quarantined_mismatched_count == 1
    assert st_r.healthy is False
    # Malformed file NOT deleted automatically!
    assert bad_r.exists()
    # Recover after removing bad/foreign files -> healthy=True!
    bad_r.unlink()
    foreign_r.unlink()
    reloaded_r = ReconciliationDefinitionRegistry(persist_dir=base, context=ctx_a)
    assert reloaded_r.hydration_status.healthy

    # DashboardRegistry
    dreg = DashboardRegistry(persist_dir=base, context=ctx_a)
    dash = build_initial_dashboard_catalogue()[0]
    dreg.register_dashboard(dash)
    dreg.save_config(
        CustomerDashboardConfig(
            config_id=DashboardConfigId.generate(),
            dashboard_id=dash.dashboard_id,
            dashboard_version=dash.version,
            tenant_id="tenant_a",
            customer_ref="cust_a",
        )
    )
    cdir = base / "tenants" / "tenant_a" / "registry" / "reporting_dashboards" / "configs" / (
        "tenant_a"
    )
    (cdir / "corrupt.json").write_text("[1,2,3]", encoding="utf-8")
    d_st = DashboardRegistry(persist_dir=base, context=ctx_a).hydration_status
    assert d_st.loaded_count == 2
    assert d_st.skipped_malformed_count == 1
    assert d_st.healthy is False
