"""Trusted tenant execution context & ownership helpers (WORKORA P1.5)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.security import resolve_safe_path, validate_identifier

TENANT_NAMESPACE_ROOT: Final[str] = "tenants"
_hydration_logger = get_logger("storage.hydration")


@dataclass(frozen=True, slots=True)
class HydrationStatus:
    """Safe, non-sensitive hydration outcome counters (zero paths, raw data, or foreign IDs)."""

    loaded_count: int = 0
    skipped_malformed_count: int = 0
    quarantined_mismatched_count: int = 0
    persistence_error_count: int = 0

    @property
    def healthy(self) -> bool:
        return (
            self.skipped_malformed_count == 0
            and self.quarantined_mismatched_count == 0
            and self.persistence_error_count == 0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "loaded_count": self.loaded_count,
            "skipped_malformed_count": self.skipped_malformed_count,
            "quarantined_mismatched_count": self.quarantined_mismatched_count,
            "persistence_error_count": self.persistence_error_count,
            "healthy": self.healthy,
        }


def log_degraded_hydration(registry_name: str, status: HydrationStatus) -> None:
    """Emit safe structured count-only warning when hydration skips or quarantines records."""
    if status.healthy:
        return
    ctx = LogContext(component=registry_name, stage="hydration")
    _hydration_logger.warning(
        "Registry hydration completed with skipped or quarantined records",
        extra=ctx.to_extra(**status.to_dict()),
    )


def _validate_tenant_id(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise SecurityError(
            "Tenant identity is required and must be non-empty.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    if tenant_id != tenant_id.strip():
        raise SecurityError(
            "Tenant identity must not contain leading or trailing whitespace.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    return validate_identifier(tenant_id, label="tenant_id")


@dataclass(frozen=True, slots=True)
class TenantExecutionContext:
    """Server-verified tenant execution identity required for scoped storage & artifacts.

    Never construct this with `verified_by_auth_layer=True` from raw untrusted file
    contents, filenames, or caller-controlled job payloads.
    """

    tenant_id: str
    org_id: str | None = None
    actor_id: str = "system"
    verified_by_auth_layer: bool = False

    def __post_init__(self) -> None:
        if not self.verified_by_auth_layer:
            raise SecurityError(
                "Tenant context must be verified by the trusted execution boundary.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        _validate_tenant_id(self.tenant_id)
        if self.org_id is not None:
            if not self.org_id.strip():
                raise SecurityError(
                    "Organisation identity must not be blank when provided.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            validate_identifier(self.org_id, label="org_id")
        if not isinstance(self.actor_id, str) or not self.actor_id.strip():
            raise SecurityError(
                "Actor identity must be non-empty.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )


def require_verified_tenant_context(
    context: TenantExecutionContext | None,
) -> TenantExecutionContext:
    """Fail closed when a tenant-scoped operation omits a verified context."""
    if not isinstance(context, TenantExecutionContext) or not context.verified_by_auth_layer:
        raise SecurityError(
            "Verified TenantExecutionContext is required.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    _validate_tenant_id(context.tenant_id)
    return context


def tenant_storage_prefix(tenant_id: str) -> str:
    """Return canonical tenant storage prefix `tenants/<tenant_id>/`."""
    safe = _validate_tenant_id(tenant_id)
    return f"{TENANT_NAMESPACE_ROOT}/{safe}/"


def resolve_tenant_registry_root(
    persist_dir: Path | None,
    context: TenantExecutionContext,
    *,
    subdir: str = "",
    label: str = "registry",
) -> tuple[TenantExecutionContext, Path | None]:
    """Validate verified context & return tenant-partitioned persistence root (P1.8.1).

    Always isolates under `<persist_dir>/tenants/<tenant_id>[/<subdir>]` with `0o700`
    permissions, rejecting symlinks and path injection. Legacy unscoped files outside
    `tenants/<tenant_id>/` are never loaded or assigned to a default tenant.
    """
    ctx = require_verified_tenant_context(context)
    if persist_dir is None:
        return ctx, None
    if persist_dir.is_symlink():
        raise SecurityError(
            f"{label} persist_dir must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    persist_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(persist_dir, 0o700)
    base = persist_dir.resolve()
    tenants_root = base / TENANT_NAMESPACE_ROOT
    tenants_root.mkdir(parents=True, exist_ok=True)
    os.chmod(tenants_root, 0o700)
    tenant_dir = resolve_safe_path(base, f"{TENANT_NAMESPACE_ROOT}/{ctx.tenant_id}")
    tenant_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(tenant_dir, 0o700)
    target = resolve_safe_path(tenant_dir, subdir) if subdir else tenant_dir
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o700)
    return ctx, target.resolve()


def assert_registry_context_match(
    bound: TenantExecutionContext,
    supplied: TenantExecutionContext | None,
    *,
    label: str = "registry",
) -> TenantExecutionContext:
    """Verify an optional method-level context matches the registry's bound context."""
    if supplied is None:
        return bound
    ctx = require_verified_tenant_context(supplied)
    if ctx.tenant_id != bound.tenant_id:
        raise SecurityError(
            f"Cross-tenant context rejected by {label}.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    if bound.org_id is not None and ctx.org_id is not None and ctx.org_id != bound.org_id:
        raise SecurityError(
            f"Conflicting organisation context rejected by {label}.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    return ctx


def is_key_owned_by_tenant(storage_key: str, tenant_id: str) -> bool:
    """Return True strictly when `storage_key` lies inside `tenants/<tenant_id>/`."""
    if not storage_key or "\x00" in storage_key or "\\" in storage_key:
        return False
    if storage_key.startswith("/"):
        return False
    parts = storage_key.split("/")
    if ".." in parts or "." in parts:
        return False
    prefix = tenant_storage_prefix(tenant_id)
    return storage_key.startswith(prefix)


class TenantJobOwnershipStore:
    """Thread-safe atomic ownership ledger mapping `(tenant_id, job_id)` records.

    Fails closed when persisted storage is corrupted (preserves corrupt file untouched).
    """

    def __init__(self, persist_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        # Maps canonical "{tenant_id}:{job_id}" -> org_id (or "")
        self._bindings: dict[str, str] = {}
        self._storage_healthy = True
        self._file_path: Path | None = None
        if persist_dir is not None:
            if persist_dir.exists() and persist_dir.is_symlink():
                raise SecurityError(
                    "Ownership store directory must not be a symlink.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
            reg_dir = persist_dir / "registry"
            reg_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(reg_dir, 0o700)
            self._file_path = resolve_safe_path(reg_dir.resolve(), "tenant_job_ownership.json")
            self._hydrate()

    @property
    def storage_healthy(self) -> bool:
        return self._storage_healthy

    def _hydrate(self) -> None:
        if self._file_path is None or not self._file_path.exists():
            return
        if self._file_path.is_symlink():
            self._storage_healthy = False
            return
        try:
            raw = json.loads(self._file_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                self._storage_healthy = False
                return
            self._bindings = {str(k): str(v) for k, v in raw.items()}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
            self._storage_healthy = False

    def _write_atomic(self) -> None:
        if self._file_path is None:
            return
        payload = json.dumps(self._bindings, sort_keys=True, indent=2).encode("utf-8")
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self._file_path.parent, prefix=".tjob_", delete=False
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self._file_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def bind_job(self, context: TenantExecutionContext, job_id: str) -> None:
        """Bind `(context.tenant_id, job_id)` and verify consistent `org_id` if present."""
        ctx = require_verified_tenant_context(context)
        safe_job = validate_identifier(job_id, label="job_id")
        bind_key = f"{ctx.tenant_id}:{safe_job}"
        org_val = ctx.org_id or ""
        with self._lock:
            if not self._storage_healthy:
                raise SecurityError(
                    "Job ownership ledger is unavailable; failing closed.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            # Re-read latest on-disk bindings so separate backend instances sharing
            # the same root directory never overwrite each other's ownership entries.
            if self._file_path is not None and self._file_path.exists():
                self._hydrate()
                if not self._storage_healthy:
                    raise SecurityError(
                        "Job ownership ledger is unavailable; failing closed.",
                        code=ErrorCode.ACCESS_VIOLATION,
                        customer_message="Access denied.",
                    )
            existing = self._bindings.get(bind_key)
            if existing is not None:
                if existing and org_val and existing != org_val:
                    raise SecurityError(
                        "Conflicting organisation ownership for job.",
                        code=ErrorCode.ACCESS_VIOLATION,
                        customer_message="Access denied.",
                    )
                return
            self._bindings[bind_key] = org_val
            self._write_atomic()

    def assert_job_bound(self, context: TenantExecutionContext, job_id: str) -> None:
        """Verify job is bound to `context.tenant_id` with consistent organisation."""
        ctx = require_verified_tenant_context(context)
        safe_job = validate_identifier(job_id, label="job_id")
        bind_key = f"{ctx.tenant_id}:{safe_job}"
        with self._lock:
            if not self._storage_healthy:
                raise SecurityError(
                    "Job ownership ledger is unavailable; failing closed.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            if bind_key not in self._bindings:
                raise SecurityError(
                    "Job ownership could not be verified.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            bound_org = self._bindings[bind_key]
            if bound_org and ctx.org_id and bound_org != ctx.org_id:
                raise SecurityError(
                    "Conflicting organisation ownership for job.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
