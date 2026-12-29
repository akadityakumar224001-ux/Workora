"""Deployment-boundary checks for process-local storage lifecycle locks."""

from __future__ import annotations

import multiprocessing
import os
from pathlib import Path

from workora_engine.core.models import ExecutionId, FileId, JobId
from workora_engine.storage.local import LocalStorageBackend


def _paused_writer(
    root_text: str,
    job_text: str,
    execution_text: str,
    entered: object,
    release: object,
    result: object,
) -> None:
    backend = LocalStorageBackend(Path(root_text))
    original_replace = os.replace

    def pause_replace(src: str | Path, dst: str | Path) -> None:
        entered.set()  # type: ignore[attr-defined]
        if not release.wait(5):  # type: ignore[attr-defined]
            raise TimeoutError("parent did not release writer")
        original_replace(src, dst)

    os.replace = pause_replace
    try:
        backend.save_intermediate(
            JobId(job_text), ExecutionId(execution_text), "stage", "output", b"complete"
        )
        result.put("committed")  # type: ignore[attr-defined]
    except BaseException as exc:
        result.put(type(exc).__name__)  # type: ignore[attr-defined]
    finally:
        os.replace = original_replace


def _tenant_writer(root_text: str, tenant: str, job_text: str, result: object) -> None:
    from workora_engine.storage.tenant import TenantExecutionContext
    from workora_engine.storage.tenant_local import TenantScopedStorageBackend

    context = TenantExecutionContext(
        tenant_id=tenant,
        org_id=f"org_{tenant}",
        actor_id="process_test",
        verified_by_auth_layer=True,
    )
    storage = TenantScopedStorageBackend(Path(root_text), context)
    key = storage.save_input(JobId(job_text), FileId.generate(), tenant.encode())
    result.put((tenant, key))  # type: ignore[attr-defined]


def _acquire_then_exit(root_text: str, acquired: object) -> None:
    LocalStorageBackend(Path(root_text))
    acquired.put("acquired")  # type: ignore[attr-defined]


def _same_key_writer(
    root_text: str,
    job_text: str,
    execution_text: str,
    content: bytes,
    attempting: object,
    release: object,
    result: object,
) -> None:
    attempting.set()  # type: ignore[attr-defined]
    try:
        backend = LocalStorageBackend(Path(root_text))
        backend.save_intermediate(
            JobId(job_text), ExecutionId(execution_text), "stage", "shared", content
        )
        result.put("committed")  # type: ignore[attr-defined]
        release.wait(5)  # type: ignore[attr-defined]
    except BaseException as exc:
        result.put(type(exc).__name__)  # type: ignore[attr-defined]


def test_shared_root_process_cleanup_does_not_share_thread_lock(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    root = tmp_path / "shared_root"
    job = JobId.generate()
    execution = ExecutionId.generate()
    entered = ctx.Event()
    release = ctx.Event()
    result = ctx.Queue()
    alias_parent = tmp_path / "alias_parent"
    alias_parent.symlink_to(tmp_path, target_is_directory=True)
    alias_root = alias_parent / root.name
    writer = ctx.Process(
        target=_paused_writer,
        args=(str(alias_root), job.value, execution.value, entered, release, result),
    )
    writer.start()
    assert entered.wait(5)

    # The root lease rejects this process before it can start cleanup against active work.
    from workora_engine.core.exceptions import InfrastructureError

    try:
        LocalStorageBackend(root)
    except InfrastructureError as exc:
        assert "another application process" in str(exc)
    else:
        release.set()
        writer.join(5)
        raise AssertionError("second process acquired an active storage root")
    release.set()
    writer.join(5)
    assert not writer.is_alive()
    assert writer.exitcode == 0
    assert result.get(timeout=2) == "committed"
    final_target = root / "tmp" / job.value / execution.value / "stage" / "output"
    assert final_target.read_bytes() == b"complete"


def test_process_termination_leaves_recoverable_temp_state(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    root = tmp_path / "crash_root"
    job = JobId.generate()
    execution = ExecutionId.generate()
    entered = ctx.Event()
    release = ctx.Event()
    result = ctx.Queue()
    writer = ctx.Process(
        target=_paused_writer,
        args=(str(root), job.value, execution.value, entered, release, result),
    )
    writer.start()
    assert entered.wait(5)
    writer.terminate()
    writer.join(5)
    assert not writer.is_alive()
    temp_dir = root / "tmp" / job.value / execution.value / "stage"
    assert list(temp_dir.glob(".tmp_*"))

    # A restarted process can remove the abandoned temporary state using descriptor-relative
    # cleanup. This is recovery, not a cross-process lock guarantee.
    storage = LocalStorageBackend(root)
    storage.delete_temporary(job, execution)
    assert not (root / "tmp" / job.value / execution.value).exists()


def test_normal_process_exit_releases_root_lease(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    root = tmp_path / "normal_exit_root"
    root.mkdir()
    result = ctx.Queue()
    process = ctx.Process(target=_acquire_then_exit, args=(str(root), result))
    process.start()
    process.join(5)
    assert not process.is_alive() and process.exitcode == 0
    assert result.get(timeout=2) == "acquired"
    # The OS lock is released on normal process exit; the persistent lock file is harmless.
    LocalStorageBackend(root)


def test_same_job_id_in_separate_processes_remains_tenant_partitioned(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    root = tmp_path / "tenant_root"
    shared_job = JobId.generate().value
    result = ctx.Queue()
    processes = [
        ctx.Process(
            target=_tenant_writer,
            args=(str(root / tenant), tenant, shared_job, result),
        )
        for tenant in ("tenant_a", "tenant_b")
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(5)
    assert all(not process.is_alive() and process.exitcode == 0 for process in processes)
    responses = [result.get(timeout=2) for _ in processes]
    assert {tenant for tenant, _key in responses} == {"tenant_a", "tenant_b"}
    assert (root / "tenant_a" / "tenants" / "tenant_a" / "inputs" / shared_job).is_dir()
    assert (root / "tenant_b" / "tenants" / "tenant_b" / "inputs" / shared_job).is_dir()


def test_shared_root_process_writes_are_atomic_but_not_serialized(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    root = tmp_path / "shared_write_root"
    job = JobId.generate()
    execution = ExecutionId.generate()
    result = ctx.Queue()
    release = ctx.Event()
    attempts = [ctx.Event(), ctx.Event()]
    payloads = (b"process-a-complete", b"process-b-complete")
    processes = [
        ctx.Process(
            target=_same_key_writer,
            args=(str(root), job.value, execution.value, payload, attempts[index], release, result),
        )
        for index, payload in enumerate(payloads)
    ]
    for process in processes:
        process.start()
    assert all(attempt.wait(5) for attempt in attempts)
    statuses = [result.get(timeout=5) for _ in processes]
    release.set()
    for process in processes:
        process.join(5)
    assert all(not process.is_alive() and process.exitcode == 0 for process in processes)
    assert statuses.count("committed") == 1
    assert statuses.count("InfrastructureError") == 1
    final_bytes = LocalStorageBackend(root).retrieve_intermediate(
        f"tmp/{job.value}/{execution.value}/stage/shared"
    )
    assert final_bytes in payloads
