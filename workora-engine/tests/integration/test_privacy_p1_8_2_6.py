"""P1.8.2.6 adversarial storage lifecycle and cleanup coordination tests."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pytest

from workora_engine.core.models import ExecutionId, FileId, JobId
from workora_engine.core.exceptions import InfrastructureError
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    PublicationStatus,
)
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.core.security import safe_rmtree_under_root, storage_lifecycle_lock
from workora_engine.processing.checkpoints import CheckpointManager
from workora_engine.processing.models import StageId
from workora_engine.processing.orchestrator import _delete_temporary_preserving_active_exception
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant import TenantExecutionContext
from workora_engine.storage.tenant_local import TenantScopedStorageBackend


def _context(tenant: str, org: str) -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant,
        org_id=org,
        actor_id="p1826_test_actor",
        verified_by_auth_layer=True,
    )


def _thread(target: Callable[[], None], errors: list[BaseException]) -> threading.Thread:
    def run() -> None:
        try:
            target()
        except BaseException as exc:  # capture worker failures as test failures
            errors.append(exc)

    return threading.Thread(target=run)


def test_write_and_cleanup_serialize_same_job_without_partial_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = LocalStorageBackend(tmp_path / "store")
    cleanup_storage = LocalStorageBackend(storage.root_dir)
    job = JobId.generate()
    execution = ExecutionId.generate()
    target = storage.root_dir / "tmp" / job.value / execution.value / "stage" / "item"
    replace_entered = threading.Event()
    allow_replace = threading.Event()
    cleanup_started = threading.Event()
    errors: list[BaseException] = []
    original_replace = __import__("os").replace

    def held_replace(src: str | Path, dst: str | Path) -> None:
        replace_entered.set()
        assert allow_replace.wait(3), "test did not release the atomic publisher"
        original_replace(src, dst)

    monkeypatch.setattr("workora_engine.storage.local.os.replace", held_replace)
    writer = _thread(
        lambda: storage.save_intermediate(job, execution, "stage", "item", b"complete"),
        errors,
    )

    def cleanup() -> None:
        cleanup_started.set()
        cleanup_storage.delete_temporary(job, execution)

    cleaner = _thread(cleanup, errors)
    writer.start()
    assert replace_entered.wait(3)
    assert not target.exists()  # the completed target is not visible before replace
    timed_out_removed, timed_out_errors = safe_rmtree_under_root(
        storage.root_dir, target.parent.parent, lock_timeout_seconds=0.05
    )
    assert timed_out_removed == 0 and timed_out_errors == 1
    assert not target.exists() and writer.is_alive()
    cleaner.start()
    assert cleanup_started.wait(3)
    allow_replace.set()
    writer.join(3)
    cleaner.join(3)

    assert not writer.is_alive() and not cleaner.is_alive()
    assert errors == []
    assert not target.exists()  # cleanup ran after publication, under the same job lock
    tmp_root = storage.root_dir / "tmp"
    leftovers = list(tmp_root.rglob(".tmp_*")) if tmp_root.exists() else []
    assert leftovers == []


def test_unrelated_jobs_and_tenants_do_not_share_lifecycle_locks(tmp_path: Path) -> None:
    root = tmp_path / "shared"
    ctx_a = _context("tenant_a", "org_a")
    ctx_b = _context("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(root, ctx_a).as_isolated_backend()
    st_b = TenantScopedStorageBackend(root, ctx_b).as_isolated_backend()
    job = JobId.generate()
    target_a = st_a.root_dir / "tmp" / job.value / "exec_a" / "x"
    target_b = st_b.root_dir / "tmp" / job.value / "exec_b" / "x"
    unrelated_job_target = st_a.root_dir / "tmp" / JobId.generate().value / "exec" / "x"
    entered = threading.Event()
    errors: list[BaseException] = []

    with storage_lifecycle_lock(st_a.root_dir, target_a):
        other_tenant = _thread(
            lambda: _acquire_and_signal(st_b.root_dir, target_b, entered), errors
        )
        other_job = _thread(
            lambda: _acquire_and_signal(st_a.root_dir, unrelated_job_target, entered), errors
        )
        other_tenant.start()
        other_job.start()
        other_tenant.join(2)
        other_job.join(2)
        assert not other_tenant.is_alive() and not other_job.is_alive()
    assert errors == []
    assert entered.is_set()


def _acquire_and_signal(root: Path, target: Path, entered: threading.Event) -> None:
    with storage_lifecycle_lock(root, target, timeout_seconds=1):
        entered.set()


def test_lock_timeout_and_exception_release_are_explicit(tmp_path: Path) -> None:
    root = tmp_path / "store"
    root.mkdir()
    target = root / "tmp" / "job_x" / "exec_x"
    held = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with storage_lifecycle_lock(root, target):
            held.set()
            assert release.wait(2)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert held.wait(2)
    with pytest.raises(TimeoutError, match="Storage lifecycle lock timed out"):
        with storage_lifecycle_lock(root, target, timeout_seconds=0.05):
            pytest.fail("timed-out lock was acquired")
    removed, errors = safe_rmtree_under_root(root, target, lock_timeout_seconds=0.05)
    release.set()
    holder.join(2)
    assert not holder.is_alive()
    assert removed == 0 and errors == 1

    with pytest.raises(KeyboardInterrupt):
        with storage_lifecycle_lock(root, target):
            raise KeyboardInterrupt
    acquired = threading.Event()
    errors: list[BaseException] = []
    thread = _thread(lambda: _acquire_and_signal(root, target, acquired), errors)
    thread.start()
    thread.join(2)
    assert not thread.is_alive()
    assert errors == [] and acquired.is_set()


def test_same_job_id_cleanup_is_tenant_local_and_failed_write_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "shared"
    st_a = TenantScopedStorageBackend(root, _context("tenant_a", "org_a")).as_isolated_backend()
    st_b = TenantScopedStorageBackend(root, _context("tenant_b", "org_b")).as_isolated_backend()
    job = JobId.generate()
    execution = ExecutionId.generate()
    key_a = st_a.save_intermediate(job, execution, "stage", "a", b"A")
    key_b = st_b.save_intermediate(job, execution, "stage", "b", b"B")
    st_a.delete_temporary(job, execution)
    assert not st_a.exists(key_a)
    assert st_b.retrieve_intermediate(key_b) == b"B"

    failed_job = JobId.generate()
    failed_file = FileId.generate()
    failed_target = st_b.root_dir / "inputs" / failed_job.value / f"{failed_file.value}.bin"
    original_replace = __import__("os").replace

    def fail_replace(_src: str | Path, _dst: str | Path) -> None:
        raise OSError("synthetic atomic publish failure")

    monkeypatch.setattr("workora_engine.storage.local.os.replace", fail_replace)
    with pytest.raises(InfrastructureError):
        st_b.save_input(failed_job, failed_file, b"never committed")
    assert not failed_target.exists()
    job_dir = failed_target.parent
    assert not list(job_dir.glob(".tmp_*")) if job_dir.exists() else True
    monkeypatch.setattr("workora_engine.storage.local.os.replace", original_replace)
    storage_key = st_b.save_input(failed_job, failed_file, b"retry committed")
    assert st_b.retrieve_input(storage_key) == b"retry committed"


def test_artifact_registry_memory_changes_only_after_durable_record_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context("tenant_a", "org_a")
    registry = ArtifactRegistry(tmp_path / "registry", context=context)
    now = datetime.now(timezone.utc)
    record = ArtifactRecord(
        artifact_id="artifact_atomicity",
        execution_id="exec_atomicity",
        job_id="job_atomicity",
        artifact_name="output.csv",
        logical_name="output.csv",
        artifact_type=ArtifactType.PRIMARY_DATA,
        original_filename="output.csv",
        storage_key="tenants/tenant_a/outputs/job_atomicity/exec_atomicity/output.csv",
        file_format="csv",
        mime_type="text/csv",
        size_bytes=1,
        sha256="a" * 64,
        created_at=now,
        artifact_version="1",
        source_stage="test",
        lineage_ref="synthetic",
        validation_status=ArtifactValidationStatus.VALID,
        publication_status=PublicationStatus.PUBLISHED,
        retention_until=now + timedelta(days=1),
        tenant_id="tenant_a",
    )

    def fail_persist(_rel_path: str, _payload: object) -> None:
        raise OSError("synthetic metadata failure")

    original_persist = registry._atomic_write
    monkeypatch.setattr(registry, "_atomic_write", fail_persist)
    with pytest.raises(OSError, match="synthetic metadata failure"):
        registry.register_artifact(record)
    assert registry.get_artifact(record.artifact_id) is None
    monkeypatch.setattr(registry, "_atomic_write", original_persist)
    registry.register_artifact(record)
    monkeypatch.setattr(registry, "_atomic_write", fail_persist)
    with pytest.raises(OSError, match="synthetic metadata failure"):
        registry.mark_artifact_deleted(record.artifact_id, "synthetic failure")
    current = registry.get_artifact(record.artifact_id)
    assert current is not None and current.publication_status is PublicationStatus.PUBLISHED


def test_concurrent_artifact_registration_and_deletion_are_serialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context("tenant_a", "org_a")
    registry = ArtifactRegistry(tmp_path / "registry", context=context)
    now = datetime.now(timezone.utc)
    record = ArtifactRecord(
        artifact_id="artifact_race",
        execution_id="exec_race",
        job_id="job_race",
        artifact_name="output.csv",
        logical_name="output.csv",
        artifact_type=ArtifactType.PRIMARY_DATA,
        original_filename="output.csv",
        storage_key="tenants/tenant_a/outputs/job_race/exec_race/output.csv",
        file_format="csv",
        mime_type="text/csv",
        size_bytes=1,
        sha256="b" * 64,
        created_at=now,
        artifact_version="1",
        source_stage="test",
        lineage_ref="synthetic",
        validation_status=ArtifactValidationStatus.VALID,
        publication_status=PublicationStatus.PUBLISHED,
        tenant_id="tenant_a",
    )
    errors: list[BaseException] = []
    persist_entered = threading.Event()
    allow_persist = threading.Event()
    original_persist = registry._atomic_write

    def held_persist(rel_path: str, payload: object) -> None:
        persist_entered.set()
        assert allow_persist.wait(3)
        original_persist(rel_path, payload)

    monkeypatch.setattr(registry, "_atomic_write", held_persist)

    def register() -> None:
        registry.register_artifact(record)

    def delete() -> None:
        registry.mark_artifact_deleted(record.artifact_id, "synthetic concurrent delete")

    registering = _thread(register, errors)
    deleting = _thread(delete, errors)
    registering.start()
    assert persist_entered.wait(3)
    deleting.start()
    allow_persist.set()
    registering.join(3)
    deleting.join(3)
    assert not registering.is_alive() and not deleting.is_alive()
    assert errors == []
    current = registry.get_artifact(record.artifact_id)
    assert current is not None
    assert current.publication_status is PublicationStatus.DELETED


def test_checkpoint_creation_racing_recovery_cleanup_stays_atomic(tmp_path: Path) -> None:
    tenant_storage = TenantScopedStorageBackend(
        tmp_path / "workspace", _context("tenant_a", "org_a")
    )
    manager = CheckpointManager(tenant_storage)
    job = JobId.generate()
    execution = ExecutionId.generate()
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    saved_keys: list[str] = []

    def create_checkpoint() -> None:
        barrier.wait()
        key, _record = manager.save_checkpoint(
            job_id=job,
            execution_id=execution,
            stage_id=StageId.FILE_INGESTION,
            completed_boundary="file_ingestion_complete",
            input_fingerprint="a" * 64,
            config_fingerprint="b" * 64,
            pipeline_version="synthetic-1",
            output_refs=(),
            lineage_metadata={"tenant_id": "tenant_a"},
            payload={"synthetic": "checkpoint"},
        )
        saved_keys.append(key)

    def recovery_cleanup() -> None:
        barrier.wait()
        tenant_storage.delete_temporary(job, execution)

    threads = [_thread(create_checkpoint, errors), _thread(recovery_cleanup, errors)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(3)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == [] and len(saved_keys) == 1
    key = saved_keys[0]
    if tenant_storage.exists(key):
        verified = manager.load_and_verify(
            job_id=job,
            source_execution_id=execution,
            stage_id=StageId.FILE_INGESTION,
            expected_input_fingerprint="a" * 64,
            expected_config_fingerprint="b" * 64,
            expected_pipeline_version="synthetic-1",
        )
        assert verified.valid
    tmp_root = tenant_storage.tenant_root_dir / "tmp" / job.value / execution.value
    assert not tmp_root.exists() or not list(tmp_root.rglob(".tmp_*"))


def test_cleanup_failure_does_not_replace_processing_exception() -> None:
    class FailingCleanupStorage:
        def delete_temporary(self, _job: JobId, _execution: ExecutionId) -> int:
            raise OSError("synthetic cleanup failure")

    failing_storage = FailingCleanupStorage()
    with pytest.raises(RuntimeError, match="primary processing failure"):
        try:
            raise RuntimeError("primary processing failure")
        finally:
            _delete_temporary_preserving_active_exception(
                failing_storage, JobId.generate(), ExecutionId.generate()  # type: ignore[arg-type]
            )
