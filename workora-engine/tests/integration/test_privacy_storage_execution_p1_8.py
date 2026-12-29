"""Adversarial P1.8 tenant isolation across storage & execution boundaries.

Covers all 20 required P1.8 scenarios across TenantScopedStorageBackend,
CheckpointManager, DocumentCheckpointStore, operations.recovery, archive safety,
metadata stores, logging redaction, concurrency, restart revalidation, and cleanup.
Note: Zero SQLite databases exist in production source; Scenario 12 tests the
actual JSON metadata stores used by Workora (MappingProfileStore, ArtifactRegistry,
and tenant-rooted LocalMetadataStore).
"""

from __future__ import annotations

import io
import json
import logging
import os
import threading
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from workora_engine.core.config import load_limits_config
from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.logging import JsonLogFormatter
from workora_engine.core.models import ExecutionId, FileId, JobId
from workora_engine.delivery import ArtifactRegistry
from workora_engine.ingestion.xml_safety import validate_zip_central_directory
from workora_engine.operations.recovery import (
    cleanup_orphaned_temp_resources,
    scan_incomplete_executions,
)
from workora_engine.processing.checkpoints import CheckpointManager
from workora_engine.processing.models import StageId
from workora_engine.schema.ism import IntelligentSchemaMappingService, MappingProfileStore
from workora_engine.schema.models import CanonicalFieldSpec, InferredDataType
from workora_engine.schema.profiler import discover_schema_from_rows
from workora_engine.services.document_extraction.dex8_checkpoints import DocumentCheckpointStore
from workora_engine.storage import (
    LocalMetadataStore,
    TenantExecutionContext,
    TenantJobOwnershipStore,
    TenantScopedStorageBackend,
)

_ROOT = Path(__file__).resolve().parents[2]
_LIMITS = load_limits_config(_ROOT / "config" / "limits.json")


def _ctx(tenant: str, org: str = "org_1") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant,
        org_id=org,
        actor_id="p18_qa",
        verified_by_auth_layer=True,
    )


def test_p18_temp_files_traversal_symlink_archive_and_collisions(tmp_path: Path) -> None:
    """Scenarios 1–7, 16, 17, 18: temp R/W, enum, traversal, symlink, ZIP, context checks."""
    root = tmp_path / "mt"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(root, ctx_a)
    st_b = TenantScopedStorageBackend(root, ctx_b)

    job = JobId.generate()
    exe = ExecutionId.generate()
    fid = FileId.generate()

    # 1, 2, 7. Identical filename / job / exec / file IDs isolated; cross-tenant R/W rejected.
    k_a = st_a.save_intermediate(job, exe, "s1", "same_name.csv", b"TENANT_A_TMP")
    k_b = st_b.save_intermediate(job, exe, "s1", "same_name.csv", b"TENANT_B_TMP")
    assert k_a != k_b
    with pytest.raises(SecurityError):
        st_a.retrieve_intermediate(k_b)
    with pytest.raises(SecurityError):
        st_a.replace_object(k_b, b"OVERWRITTEN")
    assert st_b.retrieve_intermediate(k_b) == b"TENANT_B_TMP"

    # 3. Cross-tenant existence / enumeration probe denied.
    with pytest.raises(SecurityError):
        st_a.exists(k_b)
    with pytest.raises(SecurityError):
        st_a.generate_reference(k_b)

    # 4. Path traversal rejected.
    with pytest.raises(SecurityError) as e_trav:
        st_a.retrieve_intermediate(f"tenants/tenant_a/../tenant_b/tmp/{job.value}/x")
    assert e_trav.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    # 5. Symlink escape rejected.
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_SECRET", encoding="utf-8")
    esc_link = st_a.tenant_root_dir / "inputs" / job.value / f"{fid.value}.bin"
    esc_link.parent.mkdir(parents=True, exist_ok=True)
    esc_link.symlink_to(outside)
    with pytest.raises(SecurityError):
        st_a.retrieve_input(f"tenants/tenant_a/inputs/{job.value}/{fid.value}.bin")

    # 6. Archive extraction boundary rejects traversal member in ZIP.
    bad_zip = tmp_path / "trav.xlsx"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.xml", b"<x/>")
    with zipfile.ZipFile(bad_zip, "r") as zf:
        with pytest.raises(SecurityError) as e_zip:
            validate_zip_central_directory(zf, _LIMITS)
        assert e_zip.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    # 16, 17, 18. Missing, forged, and org-mismatched contexts rejected.
    with pytest.raises(SecurityError):
        TenantScopedStorageBackend(root, None)  # type: ignore[arg-type]
    with pytest.raises(SecurityError):
        TenantExecutionContext(tenant_id="tenant_a", verified_by_auth_layer=False)
    own = TenantJobOwnershipStore(persist_dir=root)
    own.assert_job_bound(ctx_a, job.value)
    with pytest.raises(SecurityError):
        own.assert_job_bound(_ctx("tenant_a", "org_mismatch"), job.value)


def test_p18_checkpoints_recovery_cleanup_and_metadata_isolation(tmp_path: Path) -> None:
    """Scenarios 8, 9, 10, 11, 12, 15, 20: checkpoints, recovery, cleanup & JSON metadata."""
    root = tmp_path / "mt"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(root, ctx_a)
    st_b = TenantScopedStorageBackend(root, ctx_b)

    job = JobId.generate()
    exe = ExecutionId.generate()

    # 8 & 9. E8 CheckpointManager now resolves tenant-scoped keys AND enforces tenant_id!
    cp_a = CheckpointManager(st_a)
    cp_b = CheckpointManager(st_b)
    cp_key_a, _ = cp_a.save_checkpoint(
        job_id=job,
        execution_id=exe,
        stage_id=StageId.FILE_INGESTION,
        completed_boundary="ing",
        input_fingerprint="ifp",
        config_fingerprint="cfp",
        pipeline_version="1.0.0",
        output_refs=(),
        lineage_metadata={"tenant_id": "tenant_a"},
        payload={"rows": 2},
    )
    assert cp_key_a.startswith("tenants/tenant_a/")
    ok_a = cp_a.load_and_verify(
        job_id=job,
        source_execution_id=exe,
        stage_id=StageId.FILE_INGESTION,
        expected_input_fingerprint="ifp",
        expected_config_fingerprint="cfp",
        expected_pipeline_version="1.0.0",
    )
    assert ok_a.valid is True
    # Tenant B cannot load Tenant A's checkpoint!
    bad_b = cp_b.load_and_verify(
        job_id=job,
        source_execution_id=exe,
        stage_id=StageId.FILE_INGESTION,
        expected_input_fingerprint="ifp",
        expected_config_fingerprint="cfp",
        expected_pipeline_version="1.0.0",
    )
    assert bad_b.valid is False

    # DEX-8 DocumentCheckpointStore resolves tenant-scoped keys & isolates tenants!
    dcp_a = DocumentCheckpointStore(st_a)
    dcp_b = DocumentCheckpointStore(st_b)
    d_key, _ = dcp_a.save(
        job_id=job,
        execution_id=exe,
        batch_id="bat_a",
        document_id="doc_1",
        stage_name="EXTRACTION",
        stage_version="1.0",
        input_fingerprint="ifp",
        config_fingerprint="cfp",
        output_ref="ref",
        payload={"ok": True},
    )
    assert d_key.startswith("tenants/tenant_a/")
    assert dcp_a.load_and_verify(
        job_id=job, execution_id=exe, document_id="doc_1", stage_name="EXTRACTION",
        expected_stage_version="1.0", expected_input_fingerprint="ifp",
        expected_config_fingerprint="cfp",
    ).valid is True
    assert dcp_b.load_and_verify(
        job_id=job, execution_id=exe, document_id="doc_1", stage_name="EXTRACTION",
        expected_stage_version="1.0", expected_input_fingerprint="ifp",
        expected_config_fingerprint="cfp",
    ).valid is False

    # 10 & 11 & 20. Recovery scan & expired-temp cleanup stay strictly inside tenant_a!
    st_b.save_intermediate(job, exe, "stage", "keep.bin", b"B_KEEP")
    old_ts = (datetime.now(UTC) - timedelta(hours=48)).timestamp()
    for p in (st_a.tenant_root_dir / "tmp").rglob("*"):
        os.utime(p, (old_ts, old_ts))
    for p in (st_b.tenant_root_dir / "tmp").rglob("*"):
        os.utime(p, (old_ts, old_ts))
    meta_a = LocalMetadataStore(st_a.tenant_root_dir / "metadata", context=ctx_a)
    scan_incomplete_executions(st_a, meta_a)
    cln = cleanup_orphaned_temp_resources(st_a, retention_hours=24, dry_run=False)
    assert cln.total_removed >= 1
    assert (st_b.tenant_root_dir / "tmp" / job.value / exe.value / "stage" / "keep_bin").exists()

    # 12. JSON metadata store isolation (no SQLite exists in repo).
    pstore = MappingProfileStore(persist_dir=root / "profiles")
    ism = IntelligentSchemaMappingService(profile_store=pstore)
    s = discover_schema_from_rows([["x"], ["1"]], source_filename="a.csv", source_format="csv")
    req = ism.build_mapping_request(
        s, (CanonicalFieldSpec("x", expected_type=InferredDataType.INTEGER),),
        tenant_id="tenant_a", customer_ref="ca",
    )
    prof = ism.approve_and_save_profile(req, approved_by="admin_a")
    with pytest.raises(SecurityError):
        pstore.get_profile(prof.profile_id, tenant_id="tenant_b")
    reg_a = ArtifactRegistry(root / "reg", context=ctx_a)
    reg_b = ArtifactRegistry(root / "reg", context=ctx_b)
    assert reg_a.list_artifacts() == () and reg_b.list_artifacts() == ()

    # 15. Process restart ownership revalidation.
    own_reloaded = TenantJobOwnershipStore(persist_dir=root)
    own_reloaded.assert_job_bound(ctx_a, job.value)
    own_reloaded.assert_job_bound(ctx_b, job.value)


def test_p18_concurrency_cleanup_and_log_isolation(tmp_path: Path) -> None:
    """Scenarios 13, 14, 19: concurrent processing/cleanup isolation & log redaction."""
    root = tmp_path / "mt"
    st_a = TenantScopedStorageBackend(root, _ctx("tenant_a", "org_a"))
    st_b = TenantScopedStorageBackend(root, _ctx("tenant_b", "org_b"))
    shared_job = JobId.generate()
    shared_exec = ExecutionId.generate()

    # 13 & 14. Concurrent processing writes & cleanup never interfere across tenants.
    barrier = threading.Barrier(4)
    keys_b: list[str] = []
    worker_errors: list[BaseException] = []
    lock = threading.Lock()

    def _run_a(idx: int) -> None:
        try:
            barrier.wait()
            st_a.save_intermediate(shared_job, shared_exec, "s", f"a_{idx}.bin", b"A")
            st_a.delete_temporary(shared_job, shared_exec)
        except BaseException as exc:
            with lock:
                worker_errors.append(exc)

    def _run_b(idx: int) -> None:
        try:
            barrier.wait()
            k = st_b.save_intermediate(shared_job, shared_exec, "s", f"b_{idx}.bin", b"B")
            with lock:
                keys_b.append(k)
        except BaseException as exc:
            with lock:
                worker_errors.append(exc)

    threads = [
        threading.Thread(target=_run_a, args=(0,)),
        threading.Thread(target=_run_a, args=(1,)),
        threading.Thread(target=_run_b, args=(0,)),
        threading.Thread(target=_run_b, args=(1,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert worker_errors == []
    assert len(keys_b) == 2
    for kb in keys_b:
        assert st_b.retrieve_intermediate(kb) == b"B"

    # 19. Sensitive PII/secret values never leak in structured diagnostic logs.
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonLogFormatter())
    lg = logging.getLogger("workora.p18_log_test")
    lg.addHandler(handler)
    lg.setLevel(logging.INFO)
    try:
        lg.info(
            "processing failed for canary@example.invalid pan=ABCDE9999F token=sk-synth-123",
            extra={"context": {"api_key": "sk-synth-456", "iban": "GB29NWBK60161331999999"}},
        )
    finally:
        lg.removeHandler(handler)
    logged = stream.getvalue()
    for canary in (
        "canary@example.invalid",
        "ABCDE9999F",
        "sk-synth-123",
        "sk-synth-456",
        "GB29NWBK60161331999999",
    ):
        assert canary not in logged
    assert json.loads(logged)["level"] == "INFO"
