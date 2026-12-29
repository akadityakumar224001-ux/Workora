"""Local filesystem implementation of StorageBackend with atomic writes."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Final

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    SecurityError,
)
from workora_engine.core.models import ExecutionId, FileId, JobId
from workora_engine.core.security import (
    resolve_safe_path,
    safe_rmtree_under_root,
    safe_unlink_under_root,
    storage_lifecycle_lock,
    validate_identifier,
)
from workora_engine.storage.interfaces import StorageBackend
from workora_engine.storage.process_guard import acquire_storage_root

_DEFAULT_CHUNK_BYTES: Final[int] = 65_536


class LocalStorageBackend(StorageBackend):
    """Isolated local filesystem storage backend using atomic writes (0o700 dirs, 0o600 files).

    Keys are opaque logical POSIX paths relative to `root_dir`. Callers must never
    pass raw untrusted filenames as storage keys.
    """

    def __init__(self, root_dir: Path) -> None:
        if root_dir.exists() and root_dir.is_symlink():
            raise SecurityError(
                "Storage root directory must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            )
        try:
            root_dir.mkdir(parents=True, exist_ok=False)
            created_root = True
        except FileExistsError:
            created_root = False
        if created_root:
            os.chmod(root_dir, 0o700)
        self._root = acquire_storage_root(root_dir)

    @property
    def root_dir(self) -> Path:
        return self._root

    def _safe_target(self, storage_key: str) -> Path:
        return resolve_safe_path(self._root, storage_key)

    def _write_atomic(self, storage_key: str, content: bytes) -> str:
        target = self._safe_target(storage_key)
        with storage_lifecycle_lock(self._root, target):
            target.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(target.parent, 0o700)
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=target.parent,
                    prefix=".tmp_",
                    delete=False,
                ) as tmp_file:
                    tmp_path = Path(tmp_file.name)
                    tmp_file.write(content)
                    tmp_file.flush()
                    os.fsync(tmp_file.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, target)
                tmp_path = None
            except OSError as exc:
                if tmp_path is not None and tmp_path.exists():
                    safe_unlink_under_root(self._root, tmp_path)
                raise InfrastructureError(
                    f"Failed to write local storage object: {type(exc).__name__}",
                    code=ErrorCode.STORAGE_UNAVAILABLE,
                    details={"os_errno": exc.errno},
                ) from exc
        return storage_key

    def _read_bytes(self, storage_key: str) -> bytes:
        target = self._safe_target(storage_key)
        if not target.exists() or not target.is_file():
            raise InfrastructureError(
                "Requested storage object does not exist.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
            )
        try:
            return target.read_bytes()
        except OSError as exc:
            raise InfrastructureError(
                f"Failed to read local storage object: {type(exc).__name__}",
                code=ErrorCode.STORAGE_UNAVAILABLE,
                details={"os_errno": exc.errno},
            ) from exc

    def save_input(self, job_id: JobId, file_id: FileId, content: bytes) -> str:
        key = f"inputs/{job_id.value}/{file_id.value}.bin"
        return self._write_atomic(key, content)

    def stage_input_stream(
        self,
        job_id: JobId,
        file_id: FileId,
        source_path: Path,
        *,
        max_bytes: int,
        chunk_size: int = _DEFAULT_CHUNK_BYTES,
    ) -> tuple[str, str, int]:
        """Stream-copy an untrusted file into isolated storage while hashing and capping bytes.

        Returns `(storage_key, sha256_hex, size_bytes)`. On any limit overflow or error,
        the temporary file is unlinked before raising.
        """
        key = f"inputs/{job_id.value}/{file_id.value}.bin"
        target = self._safe_target(key)
        with storage_lifecycle_lock(self._root, target):
            return self._stage_input_stream_locked(
                key,
                target,
                source_path,
                max_bytes=max_bytes,
                chunk_size=chunk_size,
            )

    def _stage_input_stream_locked(
        self,
        key: str,
        target: Path,
        source_path: Path,
        *,
        max_bytes: int,
        chunk_size: int,
    ) -> tuple[str, str, int]:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)

        digest = hashlib.sha256()
        total_bytes = 0
        tmp_path: Path | None = None
        try:
            with source_path.open("rb") as src, tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target.parent,
                prefix=".stage_",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                while True:
                    chunk = src.read(chunk_size)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise InputError(
                            f"File exceeded configured maximum size of {max_bytes} bytes "
                            "during streaming ingestion.",
                            code=ErrorCode.FILE_TOO_LARGE,
                            customer_message="The file exceeds the maximum permitted file size.",
                            details={"max_bytes": max_bytes},
                        )
                    digest.update(chunk)
                    tmp_file.write(chunk)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        except PermissionError as exc:
            if tmp_path is not None and tmp_path.exists():
                safe_unlink_under_root(self._root, tmp_path)
            raise InfrastructureError(
                f"Permission denied while reading input file: {type(exc).__name__}",
                code=ErrorCode.PERMISSION_DENIED,
            ) from exc
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                safe_unlink_under_root(self._root, tmp_path)
            raise InfrastructureError(
                f"Failed to stage input stream: {type(exc).__name__}",
                code=ErrorCode.STORAGE_UNAVAILABLE,
                details={"os_errno": exc.errno},
            ) from exc
        except Exception:
            if tmp_path is not None and tmp_path.exists():
                safe_unlink_under_root(self._root, tmp_path)
            raise

        return key, digest.hexdigest(), total_bytes

    def resolve_internal_path(self, storage_key: str) -> Path:
        """Return the resolved local path strictly inside `root_dir` for streaming readers."""
        target = self._safe_target(storage_key)
        if not target.exists() or not target.is_file():
            raise InfrastructureError(
                "Requested storage object does not exist.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
            )
        return target

    def delete_object(self, storage_key: str) -> bool:
        """Delete a single object inside `root_dir`; return True if removed."""
        target = self._safe_target(storage_key)
        removed, errors = safe_unlink_under_root(self.root_dir, target)
        if errors:
            raise SecurityError(
                "Storage object could not be safely deleted.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        return removed

    def retrieve_input(self, storage_key: str) -> bytes:
        return self._read_bytes(storage_key)

    def save_intermediate(
        self,
        job_id: JobId,
        execution_id: ExecutionId,
        stage: str,
        name: str,
        content: bytes,
    ) -> str:
        safe_stage = validate_identifier(stage, label="stage")
        safe_name = validate_identifier(name.replace(".", "_"), label="name")
        key = f"tmp/{job_id.value}/{execution_id.value}/{safe_stage}/{safe_name}"
        return self._write_atomic(key, content)

    def retrieve_intermediate(self, storage_key: str) -> bytes:
        return self._read_bytes(storage_key)

    def publish_output(
        self,
        job_id: JobId,
        execution_id: ExecutionId,
        name: str,
        content: bytes,
    ) -> str:
        safe_name = validate_identifier(name.replace(".", "_"), label="name")
        key = f"outputs/{job_id.value}/{execution_id.value}/{safe_name}"
        return self._write_atomic(key, content)

    def delete_temporary(self, job_id: JobId, execution_id: ExecutionId) -> int:
        temp_dir = self._safe_target(f"tmp/{job_id.value}/{execution_id.value}")
        removed, errors = safe_rmtree_under_root(self._root, temp_dir)
        if errors:
            raise InfrastructureError(
                "Temporary storage cleanup did not complete safely.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
            )
        return removed

    def generate_reference(self, storage_key: str, *, ttl_seconds: int = 900) -> str:
        """Return an opaque local reference (not a signed cloud URL)."""
        self._safe_target(storage_key)
        if ttl_seconds <= 0:
            raise InfrastructureError(
                "Reference TTL must be positive.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
            )
        return f"local://{storage_key}"

    def exists(self, storage_key: str) -> bool:
        target = self._safe_target(storage_key)
        return target.exists() and target.is_file()
