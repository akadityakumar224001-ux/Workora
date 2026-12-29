"""Mandatory tenant context & legacy caller migration tests (WORKORA P1.6).

Verifies that CLI storage/artifact commands, ingestion fallback paths, and strict
ArtifactRegistry factories ALL fail closed without a verified TenantExecutionContext,
and that zero silent default-tenant or legacy unscoped fallbacks remain.
"""

from __future__ import annotations

import csv
import io
import json
import threading
from pathlib import Path

import pytest

from workora_engine.cli.main import main
from workora_engine.core.config import load_limits_config
from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import ExecutionId, FileId, JobId, utc_now
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    PublicationStatus,
)
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.ingestion.service import ingest_files
from workora_engine.storage import (
    TenantExecutionContext,
    TenantJobOwnershipStore,
    TenantScopedStorageBackend,
)

_ROOT = Path(__file__).resolve().parents[2]
_LIMITS = load_limits_config(_ROOT / "config" / "limits.json")


def _ctx(tenant: str, org: str = "org_a") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant,
        org_id=org,
        actor_id="p16_verifier",
        verified_by_auth_layer=True,
    )


def _artifact(
    *,
    aid: str,
    job_id: str,
    exec_id: str,
    tenant_id: str | None,
    key: str,
) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=aid,
        execution_id=exec_id,
        job_id=job_id,
        artifact_name="out.csv",
        logical_name="out",
        artifact_type=ArtifactType.PROCESSED_DATA,
        original_filename="out.csv",
        storage_key=key,
        file_format="csv",
        mime_type="text/csv",
        size_bytes=8,
        sha256="b" * 64,
        created_at=utc_now(),
        artifact_version="1.0.0",
        source_stage="stage",
        lineage_ref="lin",
        validation_status=ArtifactValidationStatus.VALID,
        publication_status=PublicationStatus.PUBLISHED,
        tenant_id=tenant_id,
    )


def test_p16_ingestion_rejects_missing_or_conflicting_context(tmp_path: Path) -> None:
    """Scenarios 1, 2, 3, 9, 16, 17: ingest_files never falls back to unscoped storage."""
    sample = tmp_path / "data.csv"
    with sample.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows([["id", "val"], ["1", "10"]])

    # Missing context without storage (both ephemeral and workspace_dir paths) fails closed!
    with pytest.raises(SecurityError) as e_eph:
        ingest_files([sample], limits=_LIMITS)
    assert e_eph.value.code is ErrorCode.ACCESS_VIOLATION

    ws = tmp_path / "ws"
    with pytest.raises(SecurityError) as e_ws:
        ingest_files([sample], limits=_LIMITS, workspace_dir=ws)
    assert e_ws.value.code is ErrorCode.ACCESS_VIOLATION
    assert not ws.exists()  # No unscoped workspace directory created!

    # Conflicting context vs TenantScopedStorageBackend fails closed!
    st_a = TenantScopedStorageBackend(ws, _ctx("tenant_a"))
    with pytest.raises(SecurityError) as e_conf:
        ingest_files([sample], limits=_LIMITS, storage=st_a, tenant_context=_ctx("tenant_b"))
    assert e_conf.value.code is ErrorCode.ACCESS_VIOLATION

    # Valid verified context succeeds strictly inside tenants/tenant_a/!
    res = ingest_files([sample], limits=_LIMITS, workspace_dir=ws, tenant_context=_ctx("tenant_a"))
    assert res.all_files_accepted is True
    assert list((ws / "tenants" / "tenant_a").rglob("*.bin"))
    assert not (ws / "inputs").exists()


def test_p16_all_storage_cli_commands_reject_missing_tenant_context(tmp_path: Path) -> None:
    """Scenario 8: every storage/artifact CLI command denies execution without tenant context."""
    ws = tmp_path / "cli_ws"
    f = tmp_path / "in.csv"
    f.write_text("id,val\n1,10\n", encoding="utf-8")
    eng = str(_ROOT / "config" / "engine.json")
    lim = str(_ROOT / "config" / "limits.json")
    mp = str(_ROOT / "config" / "mapping_policy.example.json")
    cc = str(_ROOT / "config" / "consolidation.example.json")
    dc = str(_ROOT / "config" / "deduplication.example.json")
    rc = str(_ROOT / "config" / "reconciliation.example.json")
    qc = str(_ROOT / "config" / "quality_rules.example.json")
    pc = str(_ROOT / "config" / "pipeline.example.json")
    dl = str(_ROOT / "config" / "delivery.example.json")

    commands = [
        ["ingest", "--engine", eng, "--limits", lim, "--workspace", str(ws), str(f)],
        [
            "consolidate", "--engine", eng, "--limits", lim, "--mapping", mp,
            "--consolidation", cc, "--workspace", str(ws), str(f),
        ],
        ["deduplicate", "--config", dc, "--workspace", str(ws), str(f)],
        ["reconcile", "--config", rc, "--workspace", str(ws), str(f), str(f)],
        ["assess-quality", "--config", qc, "--workspace", str(ws), str(f)],
        [
            "run-pipeline", "--engine", eng, "--limits", lim, "--pipeline", pc,
            "--mapping", mp, "--consolidation", cc, "--quality", qc,
            "--workspace", str(ws), str(f),
        ],
        [
            "package-delivery", "--workspace", str(ws), "--config", dl,
            "--manifest-key", "outputs/x/y/manifest.json",
        ],
        ["recover-scan", "--workspace", str(ws)],
        ["cleanup-orphans", "--workspace", str(ws)],
    ]
    for argv in commands:
        out = io.StringIO()
        err = io.StringIO()
        code = main(argv, stdout=out, stderr=err)
        assert code == 1, f"CLI command unexpectedly succeeded without tenant context: {argv[0]}"
        body = json.loads(out.getvalue())
        assert body["valid"] is False
        assert body["error"]["code"] == ErrorCode.ACCESS_VIOLATION.value
        assert str(ws) not in body["error"]["message"]
    assert not ws.exists()


def test_p16_strict_artifact_registry_factory_and_ownership_checks(tmp_path: Path) -> None:
    """Scenarios 6, 7, 13, 14, 15: strict factory blocks unscoped access & foreign IDs."""
    rdir = tmp_path / "reg"
    # Pre-seed a legacy unscoped artifact on disk.
    leg = _artifact(
        aid="legacy_p16",
        job_id=JobId.generate().value,
        exec_id=ExecutionId.generate().value,
        tenant_id=None,
        key="outputs/legacy/out.csv",
    )
    lf = rdir / "artifacts" / "legacy_p16.json"
    lf.parent.mkdir(parents=True, exist_ok=True)
    lf.write_text(json.dumps(leg.to_dict()), encoding="utf-8")

    # Unverified context rejected by open_tenant_scoped().
    with pytest.raises(SecurityError):
        ArtifactRegistry.open_tenant_scoped(
            rdir,
            context=TenantExecutionContext(tenant_id="tenant_a", verified_by_auth_layer=False),
        )

    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    reg_a = ArtifactRegistry.open_tenant_scoped(rdir, context=ctx_a)
    reg_b = ArtifactRegistry.open_tenant_scoped(rdir, context=ctx_b)

    # Cross-tenant context passed to bound registry fails closed!
    with pytest.raises(SecurityError):
        reg_a.list_artifacts(context=ctx_b)
    with pytest.raises(SecurityError):
        reg_a.get_artifact("legacy_p16")

    # Legacy unscoped record remains quarantined & invisible.
    assert reg_a.quarantined_legacy_artifact_ids() == ("legacy_p16",)
    assert reg_a.list_artifacts() == ()

    # Concurrent registrations strictly isolate ownership.
    job = JobId.generate().value
    exe = ExecutionId.generate().value
    barrier = threading.Barrier(4)
    errs: list[Exception] = []
    lock = threading.Lock()

    def _reg_one(idx: int, reg: ArtifactRegistry, ctx: TenantExecutionContext) -> None:
        barrier.wait()
        try:
            reg.register_artifact(
                _artifact(
                    aid=f"a_{ctx.tenant_id}_{idx}",
                    job_id=job,
                    exec_id=exe,
                    tenant_id=ctx.tenant_id,
                    key=f"tenants/{ctx.tenant_id}/outputs/{job}/{exe}/o_{idx}.csv",
                ),
            )
        except Exception as exc:  # noqa: BLE001
            with lock:
                errs.append(exc)

    threads = [
        threading.Thread(target=_reg_one, args=(0, reg_a, ctx_a)),
        threading.Thread(target=_reg_one, args=(1, reg_a, ctx_a)),
        threading.Thread(target=_reg_one, args=(0, reg_b, ctx_b)),
        threading.Thread(target=_reg_one, args=(1, reg_b, ctx_b)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs
    assert len(reg_a.list_artifacts(job_id=job)) == 2
    assert len(reg_b.list_artifacts(job_id=job)) == 2
    assert all(a.tenant_id == "tenant_a" for a in reg_a.list_artifacts())
    assert all(a.tenant_id == "tenant_b" for a in reg_b.list_artifacts())


def test_p16_ownership_persists_across_restart_and_retry(tmp_path: Path) -> None:
    """Scenarios 4, 5, 11, 12: ownership ledger revalidates across restart/retry/org mismatch."""
    ws = tmp_path / "ws"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_a_wrong_org = _ctx("tenant_a", "org_spoof")
    ctx_b = _ctx("tenant_b", "org_b")
    job = JobId.generate()
    exe = ExecutionId.generate()
    fid = FileId.generate()

    st_a = TenantScopedStorageBackend(ws, ctx_a)
    in_key = st_a.save_input(job, fid, b"payload_a")
    cp_key = st_a.save_intermediate(job, exe, "cp", "state.json", b'{"step":1}')

    # Simulate process restart / retry with reloaded ownership ledger.
    own_reloaded = TenantJobOwnershipStore(persist_dir=ws)
    own_reloaded.assert_job_bound(ctx_a, job.value)
    with pytest.raises(SecurityError):
        own_reloaded.assert_job_bound(ctx_a_wrong_org, job.value)
    with pytest.raises(SecurityError):
        own_reloaded.assert_job_bound(ctx_b, job.value)

    st_retry = TenantScopedStorageBackend(ws, ctx_a, ownership_store=own_reloaded)
    assert st_retry.retrieve_input(in_key) == b"payload_a"
    assert st_retry.retrieve_intermediate(cp_key) == b'{"step":1}'

    # Wrong tenant attempting to read checkpoint key fails closed.
    st_b = TenantScopedStorageBackend(ws, ctx_b, ownership_store=own_reloaded)
    with pytest.raises(SecurityError):
        st_b.retrieve_intermediate(cp_key)
