"""Unit tests for LocalStorageBackend atomic writes, permissions, and cleanup."""

import stat
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, InputError, SecurityError
from workora_engine.core.models import ExecutionId, FileId, JobId
from workora_engine.storage import LocalStorageBackend


def test_local_storage_atomic_write_permissions_and_cleanup(tmp_path: Path) -> None:
    root = tmp_path / "store"
    backend = LocalStorageBackend(root)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700

    job_id = JobId.generate()
    exec_id = ExecutionId.generate()
    file_id = FileId.generate()

    in_key = backend.save_input(job_id, file_id, b"hello,world\n")
    in_path = backend.resolve_internal_path(in_key)
    assert stat.S_IMODE(in_path.stat().st_mode) == 0o600
    assert backend.retrieve_input(in_key) == b"hello,world\n"
    assert backend.generate_reference(in_key) == f"local://{in_key}"

    tmp_key = backend.save_intermediate(job_id, exec_id, "stage1", "chunk.csv", b"a,b\n")
    assert backend.retrieve_intermediate(tmp_key) == b"a,b\n"
    assert backend.delete_temporary(job_id, exec_id) == 1
    assert backend.exists(tmp_key) is False

    out_key = backend.publish_output(job_id, exec_id, "result.csv", b"final\n")
    assert backend.exists(out_key) is True
    assert backend.delete_object(out_key) is True
    assert backend.exists(out_key) is False


def test_local_storage_stage_stream_enforces_limit_and_cleans_temp(tmp_path: Path) -> None:
    backend = LocalStorageBackend(tmp_path / "store")
    src = tmp_path / "big.csv"
    src.write_bytes(b"x" * 2048)

    job_id = JobId.generate()
    file_id = FileId.generate()
    with pytest.raises(InputError) as exc_info:
        backend.stage_input_stream(job_id, file_id, src, max_bytes=1024, chunk_size=256)
    assert exc_info.value.code is ErrorCode.FILE_TOO_LARGE

    # No partial temp files or final objects should remain.
    assert list((tmp_path / "store").rglob(".stage_*")) == []
    assert list((tmp_path / "store").rglob("*.bin")) == []


def test_local_storage_rejects_symlink_root_and_traversal_keys(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link_root"
    link.symlink_to(real)
    with pytest.raises(SecurityError):
        LocalStorageBackend(link)

    backend = LocalStorageBackend(real)
    with pytest.raises(SecurityError):
        backend.retrieve_input("../escape")
    with pytest.raises(InfrastructureError):
        backend.retrieve_input("inputs/missing.bin")
