"""Unit tests for Milestone E8 checkpoints, LocalMetadataStore, expiration, and resources."""

from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, InputError, ProcessingError
from workora_engine.core.models import ExecutionId, JobId, JobRecord, utc_now
from workora_engine.core.status import JobStatus, ServiceCode
from workora_engine.processing import (
    CheckpointManager,
    ResourceLimits,
    ResourceManager,
    StageId,
    expire_abandoned_job,
)
from workora_engine.storage import LocalMetadataStore, LocalStorageBackend

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def test_checkpoint_save_verify_and_tamper_or_drift_rejection(tmp_path: Path) -> None:
    store = LocalStorageBackend(tmp_path / "store")
    cm = CheckpointManager(store)
    jid = JobId.generate()
    eid = ExecutionId.generate()
    out_key = store.save_intermediate(jid, eid, "stage_out", "data_csv", b"a,b\n1,2\n")

    cp_key, cp = cm.save_checkpoint(
        job_id=jid,
        execution_id=eid,
        stage_id=StageId.STANDARDISATION_CONSOLIDATION,
        completed_boundary="consolidated",
        input_fingerprint="inp_fp_1",
        config_fingerprint="cfg_fp_1",
        pipeline_version="0.8.0",
        output_refs=(out_key,),
        lineage_metadata={"rows": 1},
        payload={"output_record_count": 1},
    )
    assert cp.stage_id is StageId.STANDARDISATION_CONSOLIDATION

    ok = cm.load_and_verify(
        job_id=jid,
        source_execution_id=eid,
        stage_id=StageId.STANDARDISATION_CONSOLIDATION,
        expected_input_fingerprint="inp_fp_1",
        expected_config_fingerprint="cfg_fp_1",
        expected_pipeline_version="0.8.0",
    )
    assert ok.valid is True
    assert ok.checkpoint is not None

    # Changed inputs -> rejected.
    bad_inp = cm.load_and_verify(
        job_id=jid,
        source_execution_id=eid,
        stage_id=StageId.STANDARDISATION_CONSOLIDATION,
        expected_input_fingerprint="inp_fp_CHANGED",
        expected_config_fingerprint="cfg_fp_1",
        expected_pipeline_version="0.8.0",
    )
    assert bad_inp.valid is False
    assert "Input fingerprint" in bad_inp.reason

    # Changed config -> rejected.
    bad_cfg = cm.load_and_verify(
        job_id=jid,
        source_execution_id=eid,
        stage_id=StageId.STANDARDISATION_CONSOLIDATION,
        expected_input_fingerprint="inp_fp_1",
        expected_config_fingerprint="cfg_fp_CHANGED",
        expected_pipeline_version="0.8.0",
    )
    assert bad_cfg.valid is False
    assert "Configuration fingerprint" in bad_cfg.reason

    # Changed pipeline version -> rejected.
    bad_ver = cm.load_and_verify(
        job_id=jid,
        source_execution_id=eid,
        stage_id=StageId.STANDARDISATION_CONSOLIDATION,
        expected_input_fingerprint="inp_fp_1",
        expected_config_fingerprint="cfg_fp_1",
        expected_pipeline_version="9.9.9",
    )
    assert bad_ver.valid is False

    # Missing referenced output -> rejected.
    store.delete_object(out_key)
    missing_ref = cm.load_and_verify(
        job_id=jid,
        source_execution_id=eid,
        stage_id=StageId.STANDARDISATION_CONSOLIDATION,
        expected_input_fingerprint="inp_fp_1",
        expected_config_fingerprint="cfg_fp_1",
        expected_pipeline_version="0.8.0",
    )
    assert missing_ref.valid is False
    assert "missing" in missing_ref.reason

    # Tampered payload SHA-256 -> rejected.
    cp_path = store.resolve_internal_path(cp_key)
    raw = json.loads(cp_path.read_text(encoding="utf-8"))
    raw["payload"]["output_record_count"] = 999
    cp_path.write_text(json.dumps(raw), encoding="utf-8")
    tampered = cm.load_and_verify(
        job_id=jid,
        source_execution_id=eid,
        stage_id=StageId.STANDARDISATION_CONSOLIDATION,
        expected_input_fingerprint="inp_fp_1",
        expected_config_fingerprint="cfg_fp_1",
        expected_pipeline_version="0.8.0",
    )
    assert tampered.valid is False
    assert "SHA-256 mismatch" in tampered.reason

    # Corrupted JSON -> rejected safely.
    cp_path.write_text("{corrupt", encoding="utf-8")
    corrupt = cm.load_and_verify(
        job_id=jid,
        source_execution_id=eid,
        stage_id=StageId.STANDARDISATION_CONSOLIDATION,
        expected_input_fingerprint="inp_fp_1",
        expected_config_fingerprint="cfg_fp_1",
        expected_pipeline_version="0.8.0",
    )
    assert corrupt.valid is False
    assert "corrupted" in corrupt.reason.lower()


def test_local_metadata_store_persistence_threads_and_expiration(tmp_path: Path) -> None:
    meta_dir = tmp_path / "metadata"
    store1 = LocalMetadataStore(meta_dir, context=_P181_CTX)
    created_old = utc_now() - timedelta(hours=5)
    job = JobRecord(
        job_id=JobId.generate(),
        execution_id=ExecutionId.generate(),
        service_code=ServiceCode.DATA_PROCESSING,
        pipeline_version="0.8.0",
        config_version="1.0.0",
        config_fingerprint="a" * 64,
        input_files=(),
        status=JobStatus.CREATED,
        created_at=created_old,
    )
    store1.save_job(job)
    store1.record_transition(
        job.job_id, job.execution_id, JobStatus.CREATED, JobStatus.CREATED, reason="init"
    )

    # Reload from disk into a fresh store instance.
    store2 = LocalMetadataStore(meta_dir, context=_P181_CTX)
    loaded = store2.get_job(job.job_id, job.execution_id)
    assert loaded is not None
    assert loaded.job_id == job.job_id
    assert len(store2.find_by_fingerprint(job.idempotency_fingerprint)) == 1
    assert len(store2.get_transitions(job.job_id, job.execution_id)) == 1

    # Abandoned CREATED job expires cleanly; RUNNING/COMPLETED do not.
    expired = expire_abandoned_job(loaded, ttl_seconds=60, metadata_store=store2)
    assert expired is not None and expired.status is JobStatus.EXPIRED
    assert expire_abandoned_job(expired, ttl_seconds=1, metadata_store=store2) is None

    # Concurrent saves stay consistent.
    def _save_one() -> None:
        j = JobRecord(
            job_id=JobId.generate(),
            execution_id=ExecutionId.generate(),
            service_code=ServiceCode.DATA_PROCESSING,
            pipeline_version="0.8.0",
            config_version="1.0.0",
            config_fingerprint="b" * 64,
            input_files=(),
        )
        store2.save_job(j)

    threads = [threading.Thread(target=_save_one) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(store2.list_jobs()) == 9


def test_resource_manager_quotas_and_concurrency_cap(tmp_path: Path) -> None:
    rm = ResourceManager(
        ResourceLimits(
            max_file_size_bytes=10,
            max_total_input_bytes=15,
            max_file_count=2,
            max_concurrent_jobs=1,
            max_intermediate_bytes=100,
            max_temp_storage_bytes=200,
        )
    )
    f1 = tmp_path / "f1.csv"
    f2 = tmp_path / "f2.csv"
    f3 = tmp_path / "f3.csv"
    f1.write_bytes(b"123456789")
    f2.write_bytes(b"123456789")
    f3.write_bytes(b"1")

    with pytest.raises(InputError) as exc_info:
        rm.validate_input_paths(())
    assert exc_info.value.code is ErrorCode.EMPTY_FILE
    with pytest.raises(InputError) as exc_info:
        rm.validate_input_paths((tmp_path / "missing.csv",))
    assert exc_info.value.code is ErrorCode.FILE_NOT_FOUND
    with pytest.raises(InputError) as exc_info:
        rm.validate_input_paths((f1, f2, f3))
    assert exc_info.value.code is ErrorCode.FILE_LIMIT_EXCEEDED
    with pytest.raises(InputError) as exc_info:
        rm.validate_input_paths((f1, f2))
    assert exc_info.value.code is ErrorCode.FILE_LIMIT_EXCEEDED
    f1.write_bytes(b"12345678901")
    with pytest.raises(InputError) as exc_info:
        rm.validate_input_paths((f1,))
    assert exc_info.value.code is ErrorCode.FILE_TOO_LARGE

    with pytest.raises(ProcessingError):
        rm.check_intermediate_bytes(101)
    with pytest.raises(ProcessingError):
        rm.check_temp_bytes(201)
    with pytest.raises(ProcessingError) as exc_info:
        rm.check_deadline(time.monotonic() - 1.0, stage_name="test")
    assert exc_info.value.code is ErrorCode.TIMEOUT_ERROR

    with rm.acquire_job_slot():
        assert rm.active_jobs == 1
        with pytest.raises(ProcessingError) as exc_info:
            with rm.acquire_job_slot(blocking=False):
                pass
        assert exc_info.value.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED
    assert rm.active_jobs == 0
    assert rm.peak_active_jobs == 1
