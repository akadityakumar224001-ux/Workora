"""Tenant-scoped LocalStorageBackend wrapper enforcing strict ownership (P1.5).

Every object is isolated under `tenants/<tenant_id>/...` AND every read, write,
replacement, deletion, listing, and reference operation checks ownership against
a verified `TenantExecutionContext`. Legacy unscoped keys (`inputs/...`, `tmp/...`,
`outputs/...`) and foreign tenant keys are strictly denied without leaking paths.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, InputError, SecurityError
from workora_engine.core.models import ExecutionId, FileId, JobId
from workora_engine.core.security import (
    resolve_safe_path,
    safe_unlink_under_root,
    storage_lifecycle_lock,
    validate_identifier,
)
from workora_engine.storage.interfaces import StorageBackend
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.process_guard import acquire_storage_root
from workora_engine.storage.tenant import (
    TENANT_NAMESPACE_ROOT,
    TenantExecutionContext,
    TenantJobOwnershipStore,
    assert_registry_context_match,
    is_key_owned_by_tenant,
    require_verified_tenant_context,
    tenant_storage_prefix,
)


class TenantScopedStorageBackend(StorageBackend):
    """Fail-closed tenant-isolated storage wrapper implementing `StorageBackend`."""

    def __init__(
        self,
        root_dir: Path,
        context: TenantExecutionContext,
        *,
        ownership_store: TenantJobOwnershipStore | None = None,
    ) -> None:
        self._context = require_verified_tenant_context(context)
        if root_dir.is_symlink():
            raise SecurityError(
                "Storage root directory must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        try:
            root_dir.mkdir(parents=True, exist_ok=False)
            created_root = True
        except FileExistsError:
            created_root = False
        if created_root:
            os.chmod(root_dir, 0o700)
        self._root = acquire_storage_root(root_dir)
        self._prefix = tenant_storage_prefix(self._context.tenant_id)
        self._tenant_root = resolve_safe_path(self._root, self._prefix.rstrip("/"))
        self._inner = LocalStorageBackend(self._tenant_root)
        self._ownership = ownership_store or TenantJobOwnershipStore(persist_dir=self._root)

    @property
    def context(self) -> TenantExecutionContext:
        return self._context

    @property
    def root_dir(self) -> Path:
        return self._root

    @property
    def tenant_root_dir(self) -> Path:
        return self._tenant_root

    def as_isolated_backend(self) -> LocalStorageBackend:
        """Return the inner `LocalStorageBackend` rooted strictly at this tenant namespace.

        Security contract (P1.8.2.5):
        - Physical boundary only: rooted strictly at `<root>/tenants/<tenant_id>`.
        - Intentionally drops `TenantExecutionContext` and automatic `TenantJobOwnershipStore`
          binding so legacy single-tenant deterministic engines can operate without exposing
          sibling tenant directories.
        - Must NOT be passed into tenant-aware services expecting verified context, and must
          NOT be treated as proof of tenant authorization.
        - Cannot be re-wrapped via `as_isolated_backend()`.
        - Rejects symlink substitution on `root_dir`, `tenants/`, or `tenant_root_dir`.
        """
        tenants_dir = self._root / TENANT_NAMESPACE_ROOT
        if self._root.is_symlink() or tenants_dir.is_symlink() or self._tenant_root.is_symlink():
            raise SecurityError(
                "Tenant storage boundary must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        return self._inner

    def _to_inner_key(self, tenant_key: str) -> str:
        # First reject path traversal / backslashes / absolute paths / NUL bytes.
        resolve_safe_path(self._root, tenant_key)
        # Then enforce strict ownership prefix (denies foreign tenants & legacy unscoped keys).
        if not is_key_owned_by_tenant(tenant_key, self._context.tenant_id):
            raise SecurityError(
                "Cross-tenant or unscoped storage access denied.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        prefix_len = len(self._prefix)
        return tenant_key[prefix_len:]

    def _to_tenant_key(self, inner_key: str) -> str:
        return f"{self._prefix}{inner_key}"

    def save_input(self, job_id: JobId, file_id: FileId, content: bytes) -> str:
        self._ownership.bind_job(self._context, job_id.value)
        inner_key = self._inner.save_input(job_id, file_id, content)
        return self._to_tenant_key(inner_key)

    def stage_input_stream(
        self,
        job_id: JobId,
        file_id: FileId,
        source_path: Path,
        *,
        max_bytes: int,
    ) -> tuple[str, str, int]:
        self._ownership.bind_job(self._context, job_id.value)
        inner_key, sha256_hex, size_bytes = self._inner.stage_input_stream(
            job_id, file_id, source_path, max_bytes=max_bytes
        )
        return self._to_tenant_key(inner_key), sha256_hex, size_bytes

    def stage_quarantine_stream(
        self,
        upload_id: str,
        stream: BinaryIO,
        *,
        max_file_bytes: int,
        max_quarantine_bytes: int,
        chunk_size: int = 65_536,
    ) -> tuple[str, str, int]:
        """Stream bytes into private tenant quarantine using a random, no-overwrite key."""
        validate_identifier(upload_id, label="upload_id")
        for name, value in (
            ("max_file_bytes", max_file_bytes),
            ("max_quarantine_bytes", max_quarantine_bytes),
            ("chunk_size", chunk_size),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer.")
        if max_quarantine_bytes < max_file_bytes:
            raise ValueError("max_quarantine_bytes cannot be smaller than max_file_bytes.")

        self.as_isolated_backend()
        relative_key = f"quarantine/{upload_id}.bin"
        target, tenant_key = resolve_tenant_write_target(
            self,
            relative_key,
            context=self._context,
            label="quarantine",
        )
        quarantine_dir = target.parent
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        if quarantine_dir.is_symlink():
            raise SecurityError(
                "Quarantine directory must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        os.chmod(quarantine_dir, 0o700)
        quota_lock_target = quarantine_dir / ".quota"
        temporary_path: Path | None = None
        digest = hashlib.sha256()
        total_bytes = 0

        try:
            with storage_lifecycle_lock(self._tenant_root, quota_lock_target):
                target, tenant_key = resolve_tenant_write_target(
                    self,
                    relative_key,
                    context=self._context,
                    label="quarantine",
                )
                if os.path.lexists(target):
                    raise InfrastructureError(
                        "Refusing to overwrite an existing quarantine object.",
                        code=ErrorCode.STORAGE_UNAVAILABLE,
                    )
                stored_bytes = 0
                for entry in os.scandir(quarantine_dir):
                    entry_stat = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(entry_stat.st_mode):
                        raise SecurityError(
                            "Quarantine contains a non-regular object.",
                            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                            customer_message="Access denied.",
                        )
                    stored_bytes += entry_stat.st_size
                if stored_bytes >= max_quarantine_bytes:
                    raise InfrastructureError(
                        "Tenant quarantine storage limit has been reached.",
                        code=ErrorCode.DISK_FULL,
                        customer_message="Secure intake storage is unavailable.",
                    )

                temporary_path = quarantine_dir / f".stage_{upload_id}.part"
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                flags |= getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(temporary_path, flags, 0o600)
                with os.fdopen(descriptor, "wb") as staged:
                    while True:
                        chunk = stream.read(chunk_size)
                        if not chunk:
                            break
                        if not isinstance(chunk, bytes):
                            raise InputError(
                                "Upload stream returned non-binary content.",
                                code=ErrorCode.UNREADABLE_FILE,
                                customer_message="The submitted file could not be read.",
                            )
                        total_bytes += len(chunk)
                        if total_bytes > max_file_bytes:
                            raise InputError(
                                "Upload exceeded its configured per-file limit.",
                                code=ErrorCode.FILE_TOO_LARGE,
                                customer_message="The file exceeds the configured size limit.",
                                details={"max_bytes": max_file_bytes, "size_bytes": total_bytes},
                            )
                        if stored_bytes + total_bytes > max_quarantine_bytes:
                            raise InfrastructureError(
                                "Tenant quarantine storage limit would be exceeded.",
                                code=ErrorCode.DISK_FULL,
                                customer_message="Secure intake storage is unavailable.",
                            )
                        digest.update(chunk)
                        staged.write(chunk)
                    if total_bytes == 0:
                        raise InputError(
                            "Upload stream is empty.",
                            code=ErrorCode.EMPTY_FILE,
                            customer_message="The submitted file is empty.",
                        )
                    staged.flush()
                    os.fsync(staged.fileno())
                os.chmod(temporary_path, 0o400)
                try:
                    os.link(temporary_path, target, follow_symlinks=False)
                except FileExistsError as exc:
                    raise InfrastructureError(
                        "Refusing to overwrite an existing quarantine object.",
                        code=ErrorCode.STORAGE_UNAVAILABLE,
                    ) from exc
                temporary_path.unlink()
                temporary_path = None
                directory_fd = os.open(
                    quarantine_dir,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                )
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except OSError as exc:
            error_code = (
                ErrorCode.DISK_FULL
                if exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
                else ErrorCode.STORAGE_UNAVAILABLE
            )
            raise InfrastructureError(
                f"Failed to stage quarantine content: {type(exc).__name__}",
                code=error_code,
                customer_message="Secure intake storage is unavailable.",
                details={"os_errno": exc.errno},
            ) from exc
        finally:
            if temporary_path is not None and os.path.lexists(temporary_path):
                _removed, errors = safe_unlink_under_root(self._tenant_root, temporary_path)
                if errors:
                    raise InfrastructureError(
                        "Partial quarantine staging cleanup did not complete safely.",
                        code=ErrorCode.STORAGE_UNAVAILABLE,
                    )
        return tenant_key, digest.hexdigest(), total_bytes

    @contextmanager
    def quarantine_lifecycle_lock(self, upload_id: str) -> Iterator[None]:
        """Serialize quarantine writes, scans, and exact-object cleanup for this tenant."""
        validate_identifier(upload_id, label="upload_id")
        self.as_isolated_backend()
        quarantine_dir = self._tenant_root / "quarantine"
        if quarantine_dir.is_symlink():
            raise SecurityError(
                "Quarantine directory must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(quarantine_dir, 0o700)
        with storage_lifecycle_lock(self._tenant_root, quarantine_dir / ".quota"):
            yield

    def quarantine_path(self, upload_id: str) -> Path:
        """Resolve one exact quarantine object for existing bounded format validators."""
        validate_identifier(upload_id, label="upload_id")
        self.as_isolated_backend()
        relative_key = f"quarantine/{upload_id}.bin"
        lexical_path = self._tenant_root / relative_key
        if lexical_path.is_symlink():
            raise SecurityError(
                "Quarantine object must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        target, _tenant_key = resolve_tenant_write_target(
            self,
            relative_key,
            context=self._context,
            label="quarantine",
        )
        try:
            mode = os.lstat(lexical_path).st_mode
        except OSError as exc:
            raise InfrastructureError(
                "Quarantine object is unavailable.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
            ) from exc
        if not stat.S_ISREG(mode):
            raise SecurityError(
                "Quarantine object is not a regular file.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        return target

    def open_quarantine_stream(self, upload_id: str) -> BinaryIO:
        """Open a quarantine object read-only without following its final path component."""
        validate_identifier(upload_id, label="upload_id")
        self.as_isolated_backend()
        relative_key = f"quarantine/{upload_id}.bin"
        lexical_path = self._tenant_root / relative_key
        if lexical_path.is_symlink():
            raise SecurityError(
                "Quarantine object must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        resolve_tenant_write_target(
            self,
            relative_key,
            context=self._context,
            label="quarantine",
        )
        descriptor = os.open(
            lexical_path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        )
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise SecurityError(
                "Quarantine object is not a regular file.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        return os.fdopen(descriptor, "rb")

    def delete_quarantine_object(self, upload_id: str) -> bool:
        """Delete one exact, tenant-owned quarantine object; never enumerate or glob."""
        validate_identifier(upload_id, label="upload_id")
        self.as_isolated_backend()
        relative_key = f"quarantine/{upload_id}.bin"
        lexical_path = self._tenant_root / relative_key
        if lexical_path.is_symlink():
            raise SecurityError(
                "Quarantine object must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        resolve_tenant_write_target(
            self,
            relative_key,
            context=self._context,
            label="quarantine",
        )
        with self.quarantine_lifecycle_lock(upload_id):
            removed, errors = safe_unlink_under_root(self._tenant_root, lexical_path)
            if errors:
                raise InfrastructureError(
                    "Quarantine cleanup did not complete safely.",
                    code=ErrorCode.STORAGE_UNAVAILABLE,
                )
            return removed

    def retrieve_input(self, storage_key: str) -> bytes:
        inner_key = self._to_inner_key(storage_key)
        return self._inner.retrieve_input(inner_key)

    def save_intermediate(
        self,
        job_id: JobId,
        execution_id: ExecutionId,
        stage: str,
        name: str,
        content: bytes,
    ) -> str:
        self._ownership.bind_job(self._context, job_id.value)
        inner_key = self._inner.save_intermediate(job_id, execution_id, stage, name, content)
        return self._to_tenant_key(inner_key)

    def retrieve_intermediate(self, storage_key: str) -> bytes:
        inner_key = self._to_inner_key(storage_key)
        return self._inner.retrieve_intermediate(inner_key)

    def publish_output(
        self,
        job_id: JobId,
        execution_id: ExecutionId,
        name: str,
        content: bytes,
    ) -> str:
        self._ownership.bind_job(self._context, job_id.value)
        inner_key = self._inner.publish_output(job_id, execution_id, name, content)
        return self._to_tenant_key(inner_key)

    def retrieve_output(self, storage_key: str) -> bytes:
        inner_key = self._to_inner_key(storage_key)
        return self._inner._read_bytes(inner_key)

    def replace_object(self, storage_key: str, content: bytes) -> str:
        """Atomically overwrite an existing object strictly owned by this tenant."""
        inner_key = self._to_inner_key(storage_key)
        if not self._inner.exists(inner_key):
            raise InfrastructureError(
                "Requested storage object does not exist.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
                customer_message="Access denied.",
            )
        self._inner._write_atomic(inner_key, content)
        return storage_key

    def delete_object(self, storage_key: str) -> bool:
        """Delete a single object strictly owned by this tenant."""
        inner_key = self._to_inner_key(storage_key)
        target = resolve_safe_path(self._tenant_root, inner_key)
        removed, errors = safe_unlink_under_root(self._tenant_root, target)
        if errors:
            raise SecurityError(
                "Tenant storage object could not be safely deleted.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        return removed

    def delete_temporary(self, job_id: JobId, execution_id: ExecutionId) -> int:
        validate_identifier(job_id.value, label="job_id")
        validate_identifier(execution_id.value, label="execution_id")
        # Deletes strictly inside tenants/<tenant_id>/tmp/<job_id>/<execution_id>/.
        return self._inner.delete_temporary(job_id, execution_id)

    def generate_reference(self, storage_key: str, *, ttl_seconds: int = 900) -> str:
        inner_key = self._to_inner_key(storage_key)
        if ttl_seconds <= 0:
            raise InfrastructureError(
                "Reference TTL must be positive.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
            )
        return f"local://{self._to_tenant_key(inner_key)}"

    def exists(self, storage_key: str) -> bool:
        inner_key = self._to_inner_key(storage_key)
        return self._inner.exists(inner_key)

    def resolve_internal_path(self, storage_key: str) -> Path:
        """Resolve a verified tenant-owned storage key to its local filesystem path."""
        inner_key = self._to_inner_key(storage_key)
        return self._inner.resolve_internal_path(inner_key)


def resolve_tenant_write_target(
    storage: LocalStorageBackend | TenantScopedStorageBackend,
    rel_key: str,
    *,
    context: TenantExecutionContext | None = None,
    label: str = "storage",
) -> tuple[Path, str]:
    """Resolve `rel_key` strictly inside a verified `TenantScopedStorageBackend` root.

    Returns `(resolved_target_path, tenant_prefixed_storage_key)`. Rejects generic
    `LocalStorageBackend`, mismatched contexts, traversal segments, and symlinks on
    `root_dir`, `tenant_root_dir`, or the top-level target folder.
    """
    if not isinstance(storage, TenantScopedStorageBackend):
        raise SecurityError(
            f"TenantScopedStorageBackend is strictly required by {label}.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    assert_registry_context_match(storage.context, context, label=label)
    if storage.root_dir.is_symlink() or storage.tenant_root_dir.is_symlink():
        raise SecurityError(
            "Storage root must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    top_dir = rel_key.split("/", 1)[0]
    if top_dir and (storage.tenant_root_dir / top_dir).is_symlink():
        raise SecurityError(
            f"Output directory must not be a symlink in {label}.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    target = resolve_safe_path(storage.tenant_root_dir, rel_key)
    return target, f"tenants/{storage.context.tenant_id}/{rel_key}"


def require_isolated_local_storage(
    storage: LocalStorageBackend | TenantScopedStorageBackend,
    *,
    label: str = "storage",
) -> Path:
    """Return verified standalone/isolated root for raw `root_dir`-based engines (P1.8.2.4).

    Rejects:
    - `TenantScopedStorageBackend` passed directly (whose `.root_dir` is the shared parent root),
    - non-`LocalStorageBackend` objects,
    - symlinked storage roots, and
    - generic `LocalStorageBackend` roots containing a multi-tenant `tenants/` partition.
    """
    if isinstance(storage, TenantScopedStorageBackend):
        raise SecurityError(
            f"Standalone or isolated local backend required by {label}; "
            "do not pass TenantScopedStorageBackend directly.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    if not isinstance(storage, LocalStorageBackend):
        raise SecurityError(
            f"LocalStorageBackend is required by {label}.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    root = storage.root_dir
    if root.is_symlink():
        raise SecurityError(
            f"Storage root must not be a symlink in {label}.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    if (root / TENANT_NAMESPACE_ROOT).exists():
        raise SecurityError(
            f"Shared multi-tenant storage root rejected by {label}; "
            "use an isolated tenant backend.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    return root
