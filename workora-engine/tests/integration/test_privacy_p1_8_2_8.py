"""Same-process storage-root ownership and path-alias guard checks."""

from __future__ import annotations

import threading
import multiprocessing
import os
from pathlib import Path

import pytest

from workora_engine.core.models import FileId, JobId
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.process_guard import acquire_storage_root


def _fork_attempt_root(root_text: str, result: object) -> None:
    try:
        LocalStorageBackend(Path(root_text))
        result.put("acquired")  # type: ignore[attr-defined]
    except BaseException as exc:
        result.put(type(exc).__name__)  # type: ignore[attr-defined]


def test_same_process_reuses_canonical_root_lease_and_threads(tmp_path: Path) -> None:
    root = tmp_path / "private"
    first = LocalStorageBackend(root)
    alias_parent = tmp_path / "alias_parent"
    alias_parent.symlink_to(tmp_path, target_is_directory=True)
    aliased = alias_parent / "private"

    second = LocalStorageBackend(aliased)
    assert first.root_dir == second.root_dir == root.resolve()
    assert acquire_storage_root(root) == root.resolve()

    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def write(index: int) -> None:
        try:
            barrier.wait()
            first.save_input(
                JobId.generate(),
                FileId.generate(),
                b"thread-safe",
            )
        except BaseException as exc:
            errors.append(exc)

    workers = [threading.Thread(target=write, args=(index,)) for index in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(3)
    assert all(not worker.is_alive() for worker in workers)
    assert errors == []


def test_forked_child_does_not_inherit_parent_ownership(tmp_path: Path) -> None:
    if not hasattr(os, "fork"):
        return
    root = tmp_path / "fork_root"
    LocalStorageBackend(root)
    ctx = multiprocessing.get_context("fork")
    result = ctx.Queue()
    child = ctx.Process(target=_fork_attempt_root, args=(str(root), result))
    child.start()
    child.join(5)
    assert not child.is_alive() and child.exitcode == 0
    assert result.get(timeout=2) == "InfrastructureError"


def test_root_inode_lock_survives_lock_file_symlink_and_replacement(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("Directory-inode lock protection is POSIX-specific.")

    root = tmp_path / "private"
    root.mkdir()
    target = tmp_path / "outside-lock-target"
    target.write_bytes(b"untouched")
    lock_path = root / ".workora-process.lock"
    lock_path.symlink_to(target)

    LocalStorageBackend(root)
    assert target.read_bytes() == b"untouched"
    lock_path.unlink()
    lock_path.write_bytes(b"replacement marker")

    ctx = multiprocessing.get_context("spawn")
    result = ctx.Queue()
    contender = ctx.Process(target=_fork_attempt_root, args=(str(root), result))
    contender.start()
    contender.join(5)
    assert not contender.is_alive() and contender.exitcode == 0
    assert result.get(timeout=2) == "InfrastructureError"
