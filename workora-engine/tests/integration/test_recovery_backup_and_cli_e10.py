"""Integration and failure-injection tests for E10 recovery, cleanup, backup, and CLI."""

from __future__ import annotations

import io
import json
import os
import shutil
import time
from dataclasses import replace
from pathlib import Path

import pytest

from workora_engine.cli.main import main
from workora_engine.core.config import load_app_config
from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError
from workora_engine.core.models import ExecutionId, JobId, JobRecord, canonical_sha256
from workora_engine.core.status import JobStatus, ServiceCode
from workora_engine.operations import (
    MetricsCollector,
    ShutdownCoordinator,
    cleanup_orphaned_temp_resources,
    create_metadata_backup,
    mark_interrupted_execution_failed,
    restore_metadata_backup,
    scan_incomplete_executions,
    verify_backup,
)
from workora_engine.processing import (
    CheckpointManager,
    DataProcessingPipelineInputs,
    PipelineConfig,
    StageId,
    run_data_processing_pipeline,
)
from workora_engine.schema import load_mapping_policy
from workora_engine.services.data_processing import (
    load_consolidation_config,
    load_deduplication_config,
)
from workora_engine.storage import (
    LocalMetadataStore,
    LocalStorageBackend,
    TenantExecutionContext,
    TenantScopedStorageBackend,
)
from workora_engine.validation import load_quality_config

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_ROOT = Path(__file__).resolve().parents[2]


def _run_sample_pipeline(tmp_path: Path, ws: Path) -> str:
    src = tmp_path / "sales.csv"
    src.write_text(
        "customer_id,customer_name,invoice_date,net_amount,currency\n"
        "001,Acme Ltd,2026-03-01,100.00,USD\n",
        encoding="utf-8",
    )
    app_cfg = load_app_config(_ROOT / "config" / "engine.json", _ROOT / "config" / "limits.json")
    dedup_cfg = replace(
        load_deduplication_config(_ROOT / "config" / "deduplication.example.json"),
        business_key_fields=("customer_id", "invoice_date"),
        conflict_check_fields=("net_amount",),
        legitimate_repeat_fields=(),
        fuzzy_enabled=False,
    )
    inputs = DataProcessingPipelineInputs(
        limits=app_cfg.limits,
        mapping_policy=load_mapping_policy(_ROOT / "config" / "mapping_policy.example.json"),
        consolidation_config=load_consolidation_config(
            _ROOT / "config" / "consolidation.example.json"
        ),
        quality_config=load_quality_config(_ROOT / "config" / "quality_rules.example.json"),
        deduplication_config=dedup_cfg,
        dataset_id="sales",
    )
    store = LocalStorageBackend(ws)
    meta = LocalMetadataStore(ws / "metadata", context=_P181_CTX)
    mc = MetricsCollector()
    res = run_data_processing_pipeline(
        (src,), inputs, PipelineConfig(), storage=store, metadata_store=meta
    )
    mc.record_pipeline_result(res)
    snap = mc.snapshot()
    assert snap.total_jobs == 1 and snap.succeeded_jobs == 1 and snap.files_ingested == 1
    assert res.output_manifest_key is not None
    # Verify E8 out_hashes collision fix preserved ALL execution_manifest hashes!
    assert res.manifest is not None
    exec_man_keys = [k for k in res.manifest.output_hashes if "execution_manifest" in k]
    assert len(exec_man_keys) >= 2
    return res.output_manifest_key


def test_crash_recovery_scan_mark_failed_cleanup_and_shutdown(tmp_path: Path) -> None:
    store = LocalStorageBackend(tmp_path / "ws")
    meta = LocalMetadataStore(tmp_path / "ws" / "metadata", context=_P181_CTX)
    cm = CheckpointManager(store)

    # 1. Interrupted RUNNING job WITH valid checkpoint -> recoverable=True.
    j1, e1 = JobId.generate(), ExecutionId.generate()
    meta.save_job(
        JobRecord(
            j1,
            e1,
            ServiceCode.DATA_PROCESSING,
            "0.8.0",
            "1.0.0",
            "a" * 64,
            (),
            JobStatus.RUNNING,
        )
    )
    cm.save_checkpoint(
        job_id=j1,
        execution_id=e1,
        stage_id=StageId.FILE_INGESTION,
        completed_boundary="ingested",
        input_fingerprint="i" * 64,
        config_fingerprint="a" * 64,
        pipeline_version="0.8.0",
        output_refs=(),
        lineage_metadata={},
        payload={"ok": True},
    )

    # 2. Interrupted RUNNING job WITH corrupt checkpoint -> recoverable=False.
    j2, e2 = JobId.generate(), ExecutionId.generate()
    meta.save_job(
        JobRecord(
            j2,
            e2,
            ServiceCode.DATA_PROCESSING,
            "0.8.0",
            "1.0.0",
            "b" * 64,
            (),
            JobStatus.RUNNING,
        )
    )
    bad_cp = store.root_dir / "tmp" / j2.value / e2.value / "cp_x" / "checkpoint_x_json"
    bad_cp.parent.mkdir(parents=True)
    bad_cp.write_text(json.dumps({"payload": {"k": 1}, "payload_sha256": "0" * 64}))

    # 3. Orphaned temp dir + symlink outside workspace.
    orphan = store.root_dir / "tmp" / "job_orph" / "exec_orph"
    orphan.mkdir(parents=True)
    (orphan / "stale.tmp").write_bytes(b"12345")
    old_ts = time.time() - 48 * 3600
    os.utime(orphan, (old_ts, old_ts))

    outside = tmp_path / "outside_secret"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe", encoding="utf-8")
    sym_dir = store.root_dir / "tmp" / "job_sym" / "exec_sym"
    sym_dir.parent.mkdir(parents=True)
    sym_dir.symlink_to(outside)

    rep = scan_incomplete_executions(store, meta)
    by_exec = {f.execution_id: f for f in rep.incomplete_executions}
    assert by_exec[e1.value].recoverable is True
    assert by_exec[e2.value].recoverable is False
    assert any("exec_orph" in o for o in rep.orphaned_temp_dirs)

    # Mark unrecoverable execution FAILED safely (idempotent second call returns False).
    assert mark_interrupted_execution_failed(j2, e2, metadata_store=meta) is True
    assert mark_interrupted_execution_failed(j2, e2, metadata_store=meta) is False

    # Cleanup dry-run then apply: protects active_execution_ids & skips symlinks!
    dry = cleanup_orphaned_temp_resources(
        store, active_execution_ids=frozenset({e1.value}), dry_run=True
    )
    assert dry.total_removed == 1 and orphan.exists()

    real = cleanup_orphaned_temp_resources(
        store, active_execution_ids=frozenset({e1.value}), dry_run=False
    )
    assert real.total_removed == 1 and not orphan.exists()
    assert (outside / "keep.txt").exists()  # symlink target NEVER touched!
    assert (store.root_dir / "tmp" / j1.value / e1.value).exists()  # active protected!

    # ShutdownCoordinator cancels active and late-registered executions.
    sc = ShutdownCoordinator()
    ev_active = sc.register_execution("exec_active")
    assert sc.request_shutdown("maintenance") == 1
    assert ev_active.is_set() is True
    ev_late = sc.register_execution("exec_late")
    assert ev_late.is_set() is True


def test_metadata_backup_verify_restore_newer_guard_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    _run_sample_pipeline(tmp_path, ws)
    bkp_root = tmp_path / "backups"
    b_res = create_metadata_backup(
        ws, bkp_root, label="pre-upgrade", tenant_context=_P181_CTX
    )
    assert b_res.verified is True and b_res.file_count >= 2
    bkp_dir = Path(b_res.backup_dir)
    ok, errs = verify_backup(bkp_dir)
    assert ok is True and not errs

    # Restore into fresh workspace succeeds.
    target = tmp_path / "restored_ws"
    rst = restore_metadata_backup(bkp_dir, target, tenant_context=_P181_CTX)
    assert rst.restored_files == b_res.file_count and rst.rolled_back is False
    assert (target / "metadata" / "tenants" / "test_tenant" / "jobs").exists()

    # Newer live file refuses silent overwrite.
    live_job = next((target / "metadata" / "tenants" / "test_tenant" / "jobs").rglob("*.json"))
    future = time.time() + 3600
    os.utime(live_job, (future, future))
    with pytest.raises(DataError) as exc_info:
        restore_metadata_backup(
            bkp_dir, target, allow_overwrite_newer=False, tenant_context=_P181_CTX
        )
    assert exc_info.value.code is ErrorCode.CONFLICTING_RECORDS

    # Failed restore mid-way rolls back existing file intact!
    live_job.write_text('{"sentinel": "original"}', encoding="utf-8")
    orig_replace = os.replace
    calls = {"n": 0}

    def _fail_second(src: object, dst: object, **kw: object) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(28, "disk full mid-restore")
        orig_replace(src, dst, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", _fail_second)
    with pytest.raises(Exception):
        restore_metadata_backup(
            bkp_dir, target, allow_overwrite_newer=True, tenant_context=_P181_CTX
        )
    monkeypatch.setattr(os, "replace", orig_replace)
    assert live_job.read_text(encoding="utf-8") == '{"sentinel": "original"}'

    # Tampered backup manifest rejected before touching live metadata.
    mp = bkp_dir / "BACKUP_MANIFEST.json"
    bad_m = json.loads(mp.read_text(encoding="utf-8"))
    bad_m["content_tree_sha256"] = canonical_sha256({"tampered": True})
    mp.write_text(json.dumps(bad_m), encoding="utf-8")
    ok_bad, _ = verify_backup(bkp_dir)
    assert ok_bad is False
    with pytest.raises(ProcessingError) as bad_rst:
        restore_metadata_backup(bkp_dir, tmp_path / "never_created")
    assert bad_rst.value.code is ErrorCode.OUTPUT_VALIDATION_ERROR
    assert not (tmp_path / "never_created").exists()


def test_e10_cli_commands_roundtrip(tmp_path: Path) -> None:
    ws = tmp_path / "cli_ws"
    tenant_store = TenantScopedStorageBackend(ws, _TEST_CTX)
    _run_sample_pipeline(tmp_path, tenant_store.tenant_root_dir)
    bkp_root = tmp_path / "cli_backups"

    out_diag = io.StringIO()
    rc_d = main(
        [
            "diagnose",
            "--workspace",
            str(tenant_store.tenant_root_dir),
            "--engine",
            str(_ROOT / "config" / "engine.json"),
            "--limits",
            str(_ROOT / "config" / "limits.json"),
        ],
        stdout=out_diag,
    )
    assert rc_d == 0
    assert json.loads(out_diag.getvalue())["overall_status"] in {"HEALTHY", "WARNING"}

    out_rec = io.StringIO()
    assert (
        main(["recover-scan", "--workspace", str(ws)], stdout=out_rec, tenant_context=_TEST_CTX)
        == 0
    )
    assert json.loads(out_rec.getvalue())["scanned_jobs"] == 1

    out_cln = io.StringIO()
    assert (
        main(["cleanup-orphans", "--workspace", str(ws)], stdout=out_cln, tenant_context=_TEST_CTX)
        == 0
    )
    assert json.loads(out_cln.getvalue())["dry_run"] is True

    out_bkp = io.StringIO()
    assert (
        main(
            [
                "backup-metadata",
                "--workspace",
                str(tenant_store.tenant_root_dir),
                "--backup-dir",
                str(bkp_root),
            ],
            stdout=out_bkp,
        )
        == 0
    )
    bkp_dir = json.loads(out_bkp.getvalue())["backup_dir"]

    rst_ws = tmp_path / "cli_restored"
    out_rst = io.StringIO()
    assert (
        main(
            ["restore-metadata", "--backup", bkp_dir, "--workspace", str(rst_ws)],
            stdout=out_rst,
        )
        == 0
    )
    assert json.loads(out_rst.getvalue())["restored_files"] >= 2
    shutil.rmtree(rst_ws)
