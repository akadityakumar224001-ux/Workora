"""Adversarial P1.8.2.5 suite verifying dir_fd cleanup race protection & backend context contract.

Covers:
A. Descriptor-relative O_NOFOLLOW cleanup:
   - Nested symlink pointing outside tenant root (unlinked without deleting target!)
   - Symlink substitution on intermediate/leaf directory
   - Symlinked cleanup root rejected
   - Traversal / outside-root target rejected
   - Max-depth enforcement
   - Concurrent cleanup race safety
   - Primary exception preserved when cleanup also encounters errors
   - Identical temporary paths isolated across tenants
B. Backend context contract:
   - Context-free isolated backend rejected by tenant-aware services
   - Verified tenant backend accepted by tenant-aware services
   - Context mismatch rejected
   - Repeated isolation wrapping cannot escape tenant root
   - Cross-tenant read/write/delete fail
   - Existing CLI workflow remains functional

Uses real temporary directories and inspects actual disk contents. Zero external network/AI.
"""

from __future__ import annotations

import io
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from workora_engine.cli.main import main as cli_main
from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import ExecutionId, FileId, JobId
from workora_engine.core.security import safe_rmtree_under_root, safe_unlink_under_root
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.ingestion.models import IngestionOptions
from workora_engine.ingestion.service import ingest_files
from workora_engine.operations.recovery import cleanup_orphaned_temp_resources
from workora_engine.services.document_extraction.dex10_reliability import (
    inspect_dex_batch_diagnostics,
    scan_and_clean_orphan_staging,
)
from workora_engine.services.reporting.modelling_service import (
    _write_json as model_write_json,
)
from workora_engine.services.reporting.profiling_service import (
    _write_json_artifact as profile_write_json,
)
from workora_engine.storage.tenant import TenantExecutionContext
from workora_engine.storage.tenant_local import (
    TenantScopedStorageBackend,
    resolve_tenant_write_target,
)


def _ctx(tid: str, oid: str) -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tid,
        org_id=oid,
        actor_id="qa_actor",
        verified_by_auth_layer=True,
    )


def _limits() -> LimitsConfig:
    return LimitsConfig(
        max_file_size_bytes=10_000_000,
        max_total_input_bytes=50_000_000,
        max_file_count=10,
        max_archive_entries=50,
        max_archive_decompressed_bytes=50_000_000,
        max_archive_compression_ratio=20,
        max_archive_nesting_depth=2,
        max_temp_storage_bytes=50_000_000,
        execution_timeout_seconds=60,
        max_error_rate_percent=10.0,
        csv_chunk_size_rows=1000,
    )


def test_safe_rmtree_blocks_nested_symlink_substitution_traversal_and_depth(
    tmp_path: Path,
) -> None:
    root = tmp_path / "tenant_root"
    root.mkdir()
    outside = tmp_path / "outside_tenant"
    outside.mkdir()
    secret = outside / "must_survive.txt"
    secret.write_text("KEEP_INTACT", encoding="utf-8")

    # 1. Nested symlink directory pointing outside tenant root: symlink unlinked, target untouched.
    target = root / "tmp" / "job1" / "exec1"
    (target / "sub").mkdir(parents=True)
    (target / "sub" / "local.txt").write_text("delete_me", encoding="utf-8")
    link_dir = target / "escape_link"
    link_dir.symlink_to(outside)

    removed, errors = safe_rmtree_under_root(root, target)
    assert errors == 0
    assert removed >= 2
    assert not target.exists()
    assert secret.exists() and secret.read_text(encoding="utf-8") == "KEEP_INTACT"

    # 2. Leaf directory substituted with symlink pointing outside root: refused, target untouched.
    leaf_link = root / "tmp" / "job1" / "leaf_sym"
    leaf_link.symlink_to(outside)
    _rem, err_leaf = safe_rmtree_under_root(root, leaf_link)
    assert err_leaf == 1
    assert secret.exists() and secret.read_text(encoding="utf-8") == "KEEP_INTACT"

    # 3. Intermediate directory substituted with symlink: refused, target untouched.
    mid_link = root / "tmp" / "mid_sym"
    mid_link.symlink_to(outside)
    _rem, err_mid = safe_rmtree_under_root(root, mid_link / "child")
    assert err_mid == 1
    assert secret.exists() and secret.read_text(encoding="utf-8") == "KEEP_INTACT"

    # 4. Symlinked cleanup root: refused, target untouched.
    root_link = tmp_path / "root_sym"
    root_link.symlink_to(outside)
    _rem, err_root = safe_rmtree_under_root(root_link, root_link / "sub")
    assert err_root == 1
    assert secret.exists()

    # 5. Traversal / outside-root target: refused, target untouched.
    _rem, err_out = safe_rmtree_under_root(root, outside)
    assert err_out == 1
    _rem, err_trav = safe_rmtree_under_root(root, root / "tmp" / ".." / ".." / "outside_tenant")
    assert err_trav == 1
    assert secret.exists()

    # 6. Depth limit enforced without crashing.
    deep = root / "deep"
    cur = deep
    for i in range(5):
        cur = cur / f"d{i}"
    cur.mkdir(parents=True)
    _rem, err_depth = safe_rmtree_under_root(root, deep, max_depth=2)
    assert err_depth >= 1

    # 7. Single-object cleanup unlinks an in-root symlink without touching its target.
    leaf = root / "safe-link"
    leaf.symlink_to(secret)
    removed_leaf, err_unlink = safe_unlink_under_root(root, leaf)
    assert removed_leaf and err_unlink == 0
    assert not leaf.is_symlink()
    assert secret.read_text(encoding="utf-8") == "KEEP_INTACT"


def test_concurrent_cleanup_identical_tmp_paths_and_primary_exception_preserved(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    st_b = TenantScopedStorageBackend(ws, ctx_b)
    iso_a = st_a.as_isolated_backend()
    iso_b = st_b.as_isolated_backend()

    shared_job = JobId.generate()
    shared_exec = ExecutionId.generate()

    # Identical temporary paths across tenants; cleaning Tenant A never touches Tenant B.
    iso_a.save_intermediate(shared_job, shared_exec, "stage1", "f1", b"TENANT_A_TMP")
    iso_b.save_intermediate(shared_job, shared_exec, "stage1", "f1", b"TENANT_B_TMP")
    assert iso_a.delete_temporary(shared_job, shared_exec) == 1
    b_file = (
        st_b.tenant_root_dir / "tmp" / shared_job.value / shared_exec.value / "stage1" / "f1"
    )
    assert b_file.read_bytes() == b"TENANT_B_TMP"

    # Concurrent cleanup of same directory succeeds cleanly with zero exceptions.
    target = st_b.tenant_root_dir / "tmp" / shared_job.value / shared_exec.value
    for i in range(10):
        (target / f"item_{i}.tmp").write_bytes(b"data")
    barrier = threading.Barrier(4)
    errs: list[Exception] = []

    def _clean() -> None:
        barrier.wait()
        try:
            safe_rmtree_under_root(st_b.tenant_root_dir, target)
        except Exception as exc:
            errs.append(exc)

    threads = [threading.Thread(target=_clean) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs
    assert not target.exists()

    # Primary exception is preserved even when cleanup encounters a symlink/error.
    outside = tmp_path / "ext"
    outside.mkdir()
    (outside / "keep.txt").write_text("SAFE", encoding="utf-8")
    in_dir = st_a.tenant_root_dir / "inputs" / shared_job.value
    in_dir.parent.mkdir(parents=True, exist_ok=True)
    in_dir.symlink_to(outside)

    bad_csv = tmp_path / "crash.csv"
    bad_csv.write_text("a,b\n1,2\n", encoding="utf-8")
    with (
        patch(
            "workora_engine.ingestion.service._ingest_single_file",
            side_effect=RuntimeError("PRIMARY_BOOM"),
        ),
        pytest.raises(RuntimeError, match="PRIMARY_BOOM"),
    ):
        ingest_files(
            (bad_csv,),
            limits=_limits(),
            job_id=shared_job,
            storage=st_a,
            tenant_context=ctx_a,
            options=IngestionOptions(cleanup_temp_on_error=True),
        )
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "SAFE"

    # Orphan recovery cleanup ignores symlinked exec dirs without touching external target.
    old_link = iso_a.root_dir / "tmp" / "job_old" / "exec_sym"
    old_link.parent.mkdir(parents=True, exist_ok=True)
    old_link.symlink_to(outside)
    future = datetime.now(timezone.utc) + timedelta(days=10)
    rep = cleanup_orphaned_temp_resources(
        iso_a, retention_hours=1, dry_run=False, now=future
    )
    assert rep.total_skipped >= 1
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "SAFE"


def test_isolated_backend_contract_and_cli_workflow_integrity(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    st_b = TenantScopedStorageBackend(ws, ctx_b)
    iso_a = st_a.as_isolated_backend()

    # Context-free isolated backend rejected by tenant-aware services.
    for fn in (
        lambda: resolve_tenant_write_target(iso_a, "models/x.json", context=ctx_a),
        lambda: model_write_json(iso_a, "models/x.json", {"k": 1}, context=ctx_a),
        lambda: profile_write_json(iso_a, "profiling/x.json", {"k": 1}),
        lambda: scan_and_clean_orphan_staging(iso_a, context=ctx_a),  # type: ignore[arg-type]
        lambda: inspect_dex_batch_diagnostics(
            None, storage=iso_a, context=ctx_a  # type: ignore[arg-type]
        ),
    ):
        with pytest.raises(SecurityError) as exc_info:
            fn()
        assert exc_info.value.code is ErrorCode.ACCESS_VIOLATION

    # Verified tenant backend accepted; context mismatch rejected.
    t_path, t_key = resolve_tenant_write_target(st_a, "models/ok.json", context=ctx_a)
    assert t_key == "tenants/tenant_a/models/ok.json"
    assert t_path.is_relative_to(st_a.tenant_root_dir)
    with pytest.raises(SecurityError) as e_mm:
        resolve_tenant_write_target(st_a, "models/bad.json", context=ctx_b)
    assert e_mm.value.code is ErrorCode.ACCESS_VIOLATION
    org_mismatch = _ctx("tenant_a", "org_b")
    with pytest.raises(SecurityError) as e_org:
        resolve_tenant_write_target(st_a, "models/bad_org.json", context=org_mismatch)
    assert e_org.value.code is ErrorCode.ACCESS_VIOLATION

    # Repeated isolation wrapping on iso_a cannot expose Tenant A's sibling files.
    assert not hasattr(iso_a, "as_isolated_backend")
    shared_job = JobId.generate()
    a_key = st_a.save_input(shared_job, FileId.generate(), b"SECRET_A_BYTES")
    nested_b = TenantScopedStorageBackend(iso_a.root_dir, ctx_b)
    assert nested_b.tenant_root_dir != st_a.tenant_root_dir
    assert nested_b.tenant_root_dir != st_b.tenant_root_dir
    with pytest.raises(SecurityError):
        nested_b.retrieve_input(a_key)
    with pytest.raises(SecurityError):
        st_b.delete_object(a_key)
    with pytest.raises(SecurityError):
        st_b.replace_object(a_key, b"OVERWRITE")
    assert st_a.retrieve_input(a_key) == b"SECRET_A_BYTES"

    # Existing CLI workflow (`ingest`) remains functional on a clean tenant workspace.
    cli_ws = tmp_path / "cli_ws"
    cli_st_a = TenantScopedStorageBackend(cli_ws, ctx_a)
    cfg_dir = Path(__file__).resolve().parents[2] / "config"
    engine_cfg = cfg_dir / "engine.json"
    limits_cfg = cfg_dir / "limits.json"
    sample = tmp_path / "sales.csv"
    sample.write_text("id,amount\n1,25.50\n2,30.00\n", encoding="utf-8")
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    code = cli_main(
        [
            "ingest",
            "--engine",
            str(engine_cfg),
            "--limits",
            str(limits_cfg),
            "--workspace",
            str(cli_ws),
            str(sample),
        ],
        stdout=out_buf,
        stderr=err_buf,
        tenant_context=ctx_a,
    )
    assert code == 0, out_buf.getvalue() + err_buf.getvalue()
    payload = json.loads(out_buf.getvalue())
    assert payload["accepted_count"] == 1
    assert any(p.is_file() for p in (cli_st_a.tenant_root_dir / "inputs").rglob("*.bin"))
    assert not (cli_ws / "inputs").exists()
    # Missing verified context rejected cleanly by CLI.
    out_bad = io.StringIO()
    assert cli_main(
        [
            "ingest",
            "--engine",
            str(engine_cfg),
            "--limits",
            str(limits_cfg),
            "--workspace",
            str(cli_ws),
            str(sample),
        ],
        stdout=out_bad,
        stderr=io.StringIO(),
        tenant_context=None,
    ) == 1
    # Ensure ArtifactRegistry still rejects cross-tenant context cleanly.
    reg_a = ArtifactRegistry(persist_dir=ws / "reg", context=ctx_a)
    with pytest.raises(SecurityError):
        reg_a.list_artifacts(context=ctx_b)
