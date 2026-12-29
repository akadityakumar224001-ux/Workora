"""Thread-safe tenant-enforced central artifact and package registry (Milestone E9 + P1.7).

Every `ArtifactRegistry` instance requires a server-verified `TenantExecutionContext`
at construction time. There is no default tenant and no unscoped production mode.
Active records are keyed by `(tenant_id, id)` and persisted under
`artifacts/<tenant_id>/<artifact_id>.json` and `packages/<tenant_id>/<package_id>.json`.
Legacy unscoped JSON records lacking `tenant_id` are loaded strictly into an isolated
quarantine set for operator migration review and are never exposed to any tenant query.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.models import utc_now
from workora_engine.core.security import (
    resolve_safe_path,
    safe_unlink_under_root,
    storage_lifecycle_lock,
    validate_identifier,
)
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    DeliveryReason,
    PackageRecord,
    PublicationStatus,
)
from workora_engine.storage.tenant import (
    TENANT_NAMESPACE_ROOT,
    TenantExecutionContext,
    is_key_owned_by_tenant,
    require_verified_tenant_context,
)


def _validate_logical_key(key: str) -> str:
    if not key or "\x00" in key or "\\" in key or key.startswith("/"):
        raise SecurityError(
            "Invalid storage key in registry.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    parts = key.split("/")
    if ".." in parts or "." in parts:
        raise SecurityError(
            "Path traversal segment rejected in registry storage key.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    return key


def _assert_storage_key_compatible(key: str, tenant_id: str) -> None:
    """Validate logical key safety and tenant prefix when key is namespace-prefixed."""
    _validate_logical_key(key)
    if key.startswith(f"{TENANT_NAMESPACE_ROOT}/"):
        if not is_key_owned_by_tenant(key, tenant_id):
            raise SecurityError(
                "Storage key does not belong to the verified tenant namespace.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )


def _deserialize_artifact(raw: dict[str, Any]) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=str(raw["artifact_id"]),
        execution_id=str(raw["execution_id"]),
        job_id=str(raw["job_id"]),
        artifact_name=str(raw["artifact_name"]),
        logical_name=str(raw["logical_name"]),
        artifact_type=ArtifactType(str(raw["artifact_type"])),
        original_filename=str(raw["original_filename"]),
        storage_key=str(raw["storage_key"]),
        file_format=str(raw["file_format"]),
        mime_type=str(raw["mime_type"]),
        size_bytes=int(raw["size_bytes"]),
        sha256=str(raw["sha256"]),
        created_at=datetime.fromisoformat(str(raw["created_at"])),
        artifact_version=str(raw["artifact_version"]),
        source_stage=str(raw["source_stage"]),
        lineage_ref=str(raw["lineage_ref"]),
        validation_status=ArtifactValidationStatus(str(raw["validation_status"])),
        publication_status=PublicationStatus(str(raw["publication_status"])),
        retention_until=(
            datetime.fromisoformat(str(raw["retention_until"]))
            if raw.get("retention_until") is not None
            else None
        ),
        parent_artifact_id=raw.get("parent_artifact_id"),
        replaced_by_artifact_id=raw.get("replaced_by_artifact_id"),
        version_reason=str(raw.get("version_reason", DeliveryReason.ORIGINAL_EXECUTION.value)),
        record_count=int(raw["record_count"]) if raw.get("record_count") is not None else None,
        tenant_id=str(raw["tenant_id"]) if raw.get("tenant_id") is not None else None,
    )


def _deserialize_package(raw: dict[str, Any]) -> PackageRecord:
    return PackageRecord(
        package_id=str(raw["package_id"]),
        package_version=str(raw["package_version"]),
        version_number=int(raw["version_number"]),
        job_id=str(raw["job_id"]),
        execution_id=str(raw["execution_id"]),
        delivery_reason=DeliveryReason(str(raw["delivery_reason"])),
        version_reason=str(raw["version_reason"]),
        parent_package_id=raw.get("parent_package_id"),
        replaced_by_package_id=raw.get("replaced_by_package_id"),
        directory_key=raw.get("directory_key"),
        zip_key=raw.get("zip_key"),
        manifest_key=str(raw["manifest_key"]),
        readme_key=str(raw["readme_key"]),
        content_tree_sha256=str(raw["content_tree_sha256"]),
        zip_sha256=raw.get("zip_sha256"),
        manifest_sha256=str(raw["manifest_sha256"]),
        total_size_bytes=int(raw["total_size_bytes"]),
        artifact_ids=tuple(str(x) for x in raw.get("artifact_ids", ())),
        publication_status=PublicationStatus(str(raw["publication_status"])),
        created_at=datetime.fromisoformat(str(raw["created_at"])),
        retention_until=(
            datetime.fromisoformat(str(raw["retention_until"]))
            if raw.get("retention_until") is not None
            else None
        ),
        tenant_id=str(raw["tenant_id"]) if raw.get("tenant_id") is not None else None,
    )


class ArtifactRegistry:
    """Central thread-safe registry enforcing mandatory verified tenant context (P1.7)."""

    def __init__(
        self,
        persist_dir: Path | None = None,
        *,
        context: TenantExecutionContext,
    ) -> None:
        self._bound_context = require_verified_tenant_context(context)
        self._lock = threading.RLock()
        self._artifacts: dict[tuple[str, str], ArtifactRecord] = {}
        self._packages: dict[tuple[str, str], PackageRecord] = {}
        self._legacy_artifacts: set[str] = set()
        self._legacy_packages: set[str] = set()
        self._audit: list[dict[str, Any]] = []
        self._audit_healthy = True
        self._persist_root: Path | None = None
        if persist_dir is not None:
            if persist_dir.exists() and persist_dir.is_symlink():
                raise SecurityError(
                    "Artifact registry directory must not be a symlink.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
            persist_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(persist_dir, 0o700)
            self._persist_root = persist_dir.resolve()
            self._load_from_disk()

    @classmethod
    def open_tenant_scoped(
        cls,
        persist_dir: Path | None,
        *,
        context: TenantExecutionContext,
    ) -> ArtifactRegistry:
        """Open a tenant-scoped ArtifactRegistry with mandatory verified context."""
        return cls(persist_dir=persist_dir, context=context)

    @property
    def context(self) -> TenantExecutionContext:
        return self._bound_context

    @property
    def tenant_id(self) -> str:
        return self._bound_context.tenant_id

    @property
    def is_persistent(self) -> bool:
        """Whether registry records are backed by durable local storage."""
        return self._persist_root is not None

    def _effective_context(
        self,
        context: TenantExecutionContext | None,
    ) -> TenantExecutionContext:
        if context is None:
            return self._bound_context
        ctx = require_verified_tenant_context(context)
        if ctx.tenant_id != self._bound_context.tenant_id:
            raise SecurityError(
                "Cross-tenant context rejected by tenant-bound ArtifactRegistry.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        if (
            self._bound_context.org_id is not None
            and ctx.org_id is not None
            and ctx.org_id != self._bound_context.org_id
        ):
            raise SecurityError(
                "Conflicting organisation context rejected by ArtifactRegistry.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        return ctx

    def _assert_owned(
        self,
        owner_tenant_id: str | None,
        ctx: TenantExecutionContext,
    ) -> None:
        if owner_tenant_id is None or owner_tenant_id != ctx.tenant_id:
            raise SecurityError(
                "Cross-tenant or unscoped artifact access denied.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )

    def _atomic_write(self, rel_path: str, payload: Any) -> None:
        if self._persist_root is None:
            return
        target = resolve_safe_path(self._persist_root, rel_path)
        with storage_lifecycle_lock(self._persist_root, target):
            target.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(target.parent, 0o700)
            encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode(
                "utf-8"
            )
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=target.parent, prefix=".reg_", delete=False
                ) as tmp:
                    tmp_path = Path(tmp.name)
                    tmp.write(encoded)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, target)
                tmp_path = None
                if os.name != "nt":
                    for directory in (target.parent.parent, target.parent):
                        dir_fd = os.open(
                            directory,
                            os.O_RDONLY
                            | getattr(os, "O_DIRECTORY", 0)
                            | getattr(os, "O_NOFOLLOW", 0),
                        )
                        try:
                            os.fsync(dir_fd)
                        finally:
                            os.close(dir_fd)
            except OSError as exc:
                if tmp_path is not None and tmp_path.exists():
                    safe_unlink_under_root(self._persist_root, tmp_path)
                raise InfrastructureError(
                    f"Failed to persist registry record: {type(exc).__name__}",
                    code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
                ) from exc

    def _artifact_rel_path(self, tenant_id: str, artifact_id: str) -> str:
        safe_t = validate_identifier(tenant_id, label="tenant_id")
        safe_a = validate_identifier(artifact_id, label="artifact_id")
        return f"artifacts/{safe_t}/{safe_a}.json"

    def _package_rel_path(self, tenant_id: str, package_id: str) -> str:
        safe_t = validate_identifier(tenant_id, label="tenant_id")
        safe_p = validate_identifier(package_id, label="package_id")
        return f"packages/{safe_t}/{safe_p}.json"

    def _audit_rel_path(self, tenant_id: str) -> str:
        safe_t = validate_identifier(tenant_id, label="tenant_id")
        return f"audit/{safe_t}/delivery_audit.json"

    def _load_from_disk(self) -> None:
        if self._persist_root is None:
            return
        my_tenant = self._bound_context.tenant_id

        # 1. Load legacy unscoped root files strictly into quarantine ID sets.
        art_dir = self._persist_root / "artifacts"
        if art_dir.exists():
            for path in sorted(art_dir.glob("*.json")):
                if path.is_symlink():
                    continue
                try:
                    rec = _deserialize_artifact(json.loads(path.read_text(encoding="utf-8")))
                    if rec.tenant_id is None:
                        self._legacy_artifacts.add(rec.artifact_id)
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            # 2. Load ONLY this tenant's partitioned records.
            tenant_art_dir = art_dir / my_tenant
            if tenant_art_dir.exists() and not tenant_art_dir.is_symlink():
                for path in sorted(tenant_art_dir.glob("*.json")):
                    if path.is_symlink():
                        continue
                    try:
                        rec = _deserialize_artifact(json.loads(path.read_text(encoding="utf-8")))
                        if rec.tenant_id is None:
                            self._legacy_artifacts.add(rec.artifact_id)
                        elif rec.tenant_id == my_tenant:
                            self._artifacts[(my_tenant, rec.artifact_id)] = rec
                    except (OSError, ValueError, KeyError, TypeError):
                        continue

        pkg_dir = self._persist_root / "packages"
        if pkg_dir.exists():
            for path in sorted(pkg_dir.glob("*.json")):
                if path.is_symlink():
                    continue
                try:
                    pkg = _deserialize_package(json.loads(path.read_text(encoding="utf-8")))
                    if pkg.tenant_id is None:
                        self._legacy_packages.add(pkg.package_id)
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            tenant_pkg_dir = pkg_dir / my_tenant
            if tenant_pkg_dir.exists() and not tenant_pkg_dir.is_symlink():
                for path in sorted(tenant_pkg_dir.glob("*.json")):
                    if path.is_symlink():
                        continue
                    try:
                        pkg = _deserialize_package(json.loads(path.read_text(encoding="utf-8")))
                        if pkg.tenant_id is None:
                            self._legacy_packages.add(pkg.package_id)
                        elif pkg.tenant_id == my_tenant:
                            self._packages[(my_tenant, pkg.package_id)] = pkg
                    except (OSError, ValueError, KeyError, TypeError):
                        continue

        audit_file = self._persist_root / self._audit_rel_path(my_tenant)
        if audit_file.exists() and not audit_file.is_symlink():
            try:
                raw_a = json.loads(audit_file.read_text(encoding="utf-8"))
                if isinstance(raw_a, list):
                    self._audit = raw_a
                else:
                    self._audit_healthy = False
            except (OSError, ValueError, UnicodeDecodeError):
                self._audit_healthy = False
        elif audit_file.is_symlink():
            self._audit_healthy = False

    def quarantined_legacy_artifact_ids(self) -> tuple[str, ...]:
        """Return IDs of legacy unscoped artifacts (for operator migration review only)."""
        with self._lock:
            return tuple(sorted(self._legacy_artifacts))

    def quarantined_legacy_package_ids(self) -> tuple[str, ...]:
        """Return IDs of legacy unscoped packages (for operator migration review only)."""
        with self._lock:
            return tuple(sorted(self._legacy_packages))

    def record_audit(
        self,
        event_type: str,
        target_id: str,
        detail: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> None:
        entry = {
            "event_type": event_type,
            "target_id": target_id,
            "tenant_id": self._bound_context.tenant_id,
            "detail": detail,
            "timestamp": utc_now().isoformat(),
        }
        if idempotency_key is not None:
            entry["idempotency_key"] = idempotency_key
        with self._lock:
            if not self._audit_healthy:
                raise InfrastructureError(
                    "Delivery audit registry is unreadable; metadata recovery is blocked.",
                    code=ErrorCode.STORAGE_UNAVAILABLE,
                )
            already_recorded = idempotency_key is not None and any(
                item.get("idempotency_key") == idempotency_key for item in self._audit
            )
            candidate = self._audit if already_recorded else [*self._audit, entry]
            if self._persist_root is not None:
                audit_path = resolve_safe_path(
                    self._persist_root,
                    self._audit_rel_path(self._bound_context.tenant_id),
                )
                if audit_path.is_symlink():
                    self._audit_healthy = False
                    raise InfrastructureError(
                        "Delivery audit registry is a symlink; metadata recovery is blocked.",
                        code=ErrorCode.STORAGE_UNAVAILABLE,
                    )
                if audit_path.exists():
                    try:
                        durable = json.loads(audit_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError, UnicodeDecodeError) as exc:
                        self._audit_healthy = False
                        raise InfrastructureError(
                            "Delivery audit registry is unreadable; metadata recovery is blocked.",
                            code=ErrorCode.STORAGE_UNAVAILABLE,
                        ) from exc
                    if not isinstance(durable, list):
                        self._audit_healthy = False
                        raise InfrastructureError(
                            "Delivery audit registry is malformed; metadata recovery is blocked.",
                            code=ErrorCode.STORAGE_UNAVAILABLE,
                        )
                    if durable == candidate:
                        self._audit = candidate
                        return
                    if durable != self._audit:
                        self._audit_healthy = False
                        raise InfrastructureError(
                            "Delivery audit registry conflicts with in-memory metadata.",
                            code=ErrorCode.STORAGE_UNAVAILABLE,
                        )
                elif self._audit:
                    self._atomic_write(
                        self._audit_rel_path(self._bound_context.tenant_id), self._audit
                    )
                if already_recorded:
                    return
            self._atomic_write(self._audit_rel_path(self._bound_context.tenant_id), candidate)
            self._audit = candidate

    def get_audit_log(
        self,
        *,
        context: TenantExecutionContext | None = None,
    ) -> tuple[dict[str, Any], ...]:
        self._effective_context(context)
        with self._lock:
            return tuple(dict(e) for e in self._audit)

    def register_artifact(
        self,
        record: ArtifactRecord,
        *,
        context: TenantExecutionContext | None = None,
    ) -> None:
        ctx = self._effective_context(context)
        self._assert_owned(record.tenant_id, ctx)
        _assert_storage_key_compatible(record.storage_key, ctx.tenant_id)
        if not record.artifact_id.strip():
            raise ProcessingError(
                "artifact_id must not be empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if len(record.sha256) != 64:
            raise ProcessingError(
                "Artifact SHA-256 checksum must be 64 lowercase hex characters.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        key = (ctx.tenant_id, record.artifact_id)
        with self._lock:
            if key in self._artifacts:
                raise ProcessingError(
                    f"Duplicate artifact_id registration rejected: '{record.artifact_id}'.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            self._atomic_write(
                self._artifact_rel_path(ctx.tenant_id, record.artifact_id),
                record.to_dict(),
            )
            self._artifacts[key] = record
        self.record_audit(
            "ARTIFACT_REGISTERED",
            record.artifact_id,
            {
                "execution_id": record.execution_id,
                "artifact_type": record.artifact_type.value,
                "version": record.artifact_version,
            },
            idempotency_key=f"artifact-registered:{ctx.tenant_id}:{record.artifact_id}",
        )

    def ensure_artifact(self, record: ArtifactRecord) -> ArtifactRecord:
        """Idempotently ensure one exact artifact record and its registration audit event."""
        ctx = self._effective_context(None)
        self._assert_owned(record.tenant_id, ctx)
        _assert_storage_key_compatible(record.storage_key, ctx.tenant_id)
        key = (ctx.tenant_id, record.artifact_id)
        with self._lock:
            existing = self._artifacts.get(key)
            if existing is not None and existing.to_dict() != record.to_dict():
                raise ProcessingError(
                    "Delivery recovery found conflicting artifact metadata.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            if self._persist_root is not None:
                target = resolve_safe_path(
                    self._persist_root,
                    self._artifact_rel_path(ctx.tenant_id, record.artifact_id),
                )
                if target.is_symlink():
                    raise ProcessingError(
                        "Delivery recovery found a symlinked artifact record collision.",
                        code=ErrorCode.DUPLICATE_EXECUTION,
                    )
                if target.exists():
                    try:
                        disk_record = _deserialize_artifact(
                            json.loads(target.read_text(encoding="utf-8"))
                        )
                    except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
                        raise ProcessingError(
                            "Delivery recovery found an unreadable artifact record collision.",
                            code=ErrorCode.DUPLICATE_EXECUTION,
                        ) from exc
                    if disk_record.to_dict() != record.to_dict():
                        raise ProcessingError(
                            "Delivery recovery found conflicting artifact metadata.",
                            code=ErrorCode.DUPLICATE_EXECUTION,
                        )
                    existing = disk_record
                    self._artifacts[key] = disk_record
                elif existing is not None:
                    self._atomic_write(
                        self._artifact_rel_path(ctx.tenant_id, record.artifact_id),
                        record.to_dict(),
                    )
        if existing is None:
            self.register_artifact(record, context=ctx)
        else:
            self.record_audit(
                "ARTIFACT_REGISTERED",
                record.artifact_id,
                {
                    "execution_id": record.execution_id,
                    "artifact_type": record.artifact_type.value,
                    "version": record.artifact_version,
                },
                idempotency_key=f"artifact-registered:{ctx.tenant_id}:{record.artifact_id}",
            )
        return record

    def mark_artifact_replaced(
        self,
        old_artifact_id: str,
        new_artifact_id: str,
        *,
        context: TenantExecutionContext | None = None,
    ) -> ArtifactRecord:
        ctx = self._effective_context(context)
        key = (ctx.tenant_id, old_artifact_id)
        with self._lock:
            old = self._artifacts.get(key)
            if old is None:
                raise SecurityError(
                    "Artifact access denied.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            updated = replace(
                old,
                publication_status=PublicationStatus.SUPERSEDED,
                replaced_by_artifact_id=new_artifact_id,
            )
            self._atomic_write(
                self._artifact_rel_path(ctx.tenant_id, old_artifact_id),
                updated.to_dict(),
            )
            self._artifacts[key] = updated
        self.record_audit(
            "ARTIFACT_SUPERSEDED",
            old_artifact_id,
            {"replaced_by": new_artifact_id},
            idempotency_key=(
                f"artifact-superseded:{ctx.tenant_id}:{old_artifact_id}:{new_artifact_id}"
            ),
        )
        return updated

    def mark_artifact_deleted(
        self,
        artifact_id: str,
        reason: str,
        *,
        context: TenantExecutionContext | None = None,
    ) -> ArtifactRecord:
        ctx = self._effective_context(context)
        key = (ctx.tenant_id, artifact_id)
        with self._lock:
            rec = self._artifacts.get(key)
            if rec is None:
                raise SecurityError(
                    "Artifact access denied.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            updated = replace(rec, publication_status=PublicationStatus.DELETED)
            self._atomic_write(
                self._artifact_rel_path(ctx.tenant_id, artifact_id),
                updated.to_dict(),
            )
            self._artifacts[key] = updated
        self.record_audit("ARTIFACT_DELETED", artifact_id, {"reason": reason})
        return updated

    def register_package(
        self,
        package: PackageRecord,
        *,
        context: TenantExecutionContext | None = None,
    ) -> None:
        ctx = self._effective_context(context)
        self._assert_owned(package.tenant_id, ctx)
        if package.directory_key is not None:
            _assert_storage_key_compatible(package.directory_key, ctx.tenant_id)
        if package.zip_key is not None:
            _assert_storage_key_compatible(package.zip_key, ctx.tenant_id)
        _assert_storage_key_compatible(package.manifest_key, ctx.tenant_id)
        key = (ctx.tenant_id, package.package_id)
        with self._lock:
            if key in self._packages:
                raise ProcessingError(
                    f"Published package version is immutable: '{package.package_id}'.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            self._atomic_write(
                self._package_rel_path(ctx.tenant_id, package.package_id),
                package.to_dict(),
            )
            self._packages[key] = package
            if package.parent_package_id is not None:
                parent_key = (ctx.tenant_id, package.parent_package_id)
                parent = self._packages.get(parent_key)
                if parent is not None:
                    sup = replace(
                        parent,
                        publication_status=PublicationStatus.SUPERSEDED,
                        replaced_by_package_id=package.package_id,
                    )
                    self._atomic_write(
                        self._package_rel_path(ctx.tenant_id, parent.package_id),
                        sup.to_dict(),
                    )
                    self._packages[parent_key] = sup
        self.record_audit(
            "PACKAGE_PUBLISHED",
            package.package_id,
            {
                "job_id": package.job_id,
                "execution_id": package.execution_id,
                "version": package.package_version,
                "reason": package.delivery_reason.value,
                "parent_package_id": package.parent_package_id,
            },
            idempotency_key=f"package-published:{ctx.tenant_id}:{package.package_id}",
        )

    def ensure_package(self, package: PackageRecord) -> PackageRecord:
        """Idempotently ensure exact package metadata and parent supersession state."""
        ctx = self._effective_context(None)
        self._assert_owned(package.tenant_id, ctx)
        if package.directory_key is not None:
            _assert_storage_key_compatible(package.directory_key, ctx.tenant_id)
        if package.zip_key is not None:
            _assert_storage_key_compatible(package.zip_key, ctx.tenant_id)
        _assert_storage_key_compatible(package.manifest_key, ctx.tenant_id)
        key = (ctx.tenant_id, package.package_id)
        with self._lock:
            existing = self._packages.get(key)
            if existing is not None and existing.to_dict() != package.to_dict():
                raise ProcessingError(
                    "Delivery recovery found conflicting package metadata.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            if self._persist_root is not None:
                target = resolve_safe_path(
                    self._persist_root,
                    self._package_rel_path(ctx.tenant_id, package.package_id),
                )
                if target.is_symlink():
                    raise ProcessingError(
                        "Delivery recovery found a symlinked package record collision.",
                        code=ErrorCode.DUPLICATE_EXECUTION,
                    )
                if target.exists():
                    try:
                        disk_package = _deserialize_package(
                            json.loads(target.read_text(encoding="utf-8"))
                        )
                    except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
                        raise ProcessingError(
                            "Delivery recovery found an unreadable package record collision.",
                            code=ErrorCode.DUPLICATE_EXECUTION,
                        ) from exc
                    if disk_package.to_dict() != package.to_dict():
                        raise ProcessingError(
                            "Delivery recovery found conflicting package metadata.",
                            code=ErrorCode.DUPLICATE_EXECUTION,
                        )
                    existing = disk_package
                    self._packages[key] = disk_package
                elif existing is not None:
                    self._atomic_write(
                        self._package_rel_path(ctx.tenant_id, package.package_id),
                        package.to_dict(),
                    )
        if existing is None:
            self.register_package(package, context=ctx)
        else:
            if package.parent_package_id is not None:
                parent_key = (ctx.tenant_id, package.parent_package_id)
                with self._lock:
                    parent = self._packages.get(parent_key)
                    if parent is not None and (
                        parent.publication_status is not PublicationStatus.SUPERSEDED
                        or parent.replaced_by_package_id != package.package_id
                    ):
                        updated = replace(
                            parent,
                            publication_status=PublicationStatus.SUPERSEDED,
                            replaced_by_package_id=package.package_id,
                        )
                        self._atomic_write(
                            self._package_rel_path(ctx.tenant_id, parent.package_id),
                            updated.to_dict(),
                        )
                        self._packages[parent_key] = updated
            self.record_audit(
                "PACKAGE_PUBLISHED",
                package.package_id,
                {
                    "job_id": package.job_id,
                    "execution_id": package.execution_id,
                    "version": package.package_version,
                    "reason": package.delivery_reason.value,
                    "parent_package_id": package.parent_package_id,
                },
                idempotency_key=f"package-published:{ctx.tenant_id}:{package.package_id}",
            )
        return package

    def mark_package_deleted(
        self,
        package_id: str,
        reason: str,
        *,
        context: TenantExecutionContext | None = None,
    ) -> PackageRecord:
        ctx = self._effective_context(context)
        key = (ctx.tenant_id, package_id)
        with self._lock:
            pkg = self._packages.get(key)
            if pkg is None:
                raise SecurityError(
                    "Package access denied.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            updated = replace(pkg, publication_status=PublicationStatus.DELETED)
            self._atomic_write(
                self._package_rel_path(ctx.tenant_id, package_id),
                updated.to_dict(),
            )
            self._packages[key] = updated
        self.record_audit("PACKAGE_DELETED", package_id, {"reason": reason})
        return updated

    def get_artifact(
        self,
        artifact_id: str,
        *,
        context: TenantExecutionContext | None = None,
    ) -> ArtifactRecord | None:
        ctx = self._effective_context(context)
        with self._lock:
            if artifact_id in self._legacy_artifacts:
                raise SecurityError(
                    "Legacy unscoped artifact access denied.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            return self._artifacts.get((ctx.tenant_id, artifact_id))

    def prepare_download(
        self,
        artifact_id: str,
        *,
        context: TenantExecutionContext | None = None,
    ) -> dict[str, Any]:
        """Authorise tenant ownership & return customer-safe download metadata (no raw paths)."""
        ctx = self._effective_context(context)
        rec = self.get_artifact(artifact_id, context=ctx)
        if rec is None or rec.publication_status is PublicationStatus.DELETED:
            raise SecurityError(
                "Artifact access denied.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        return rec.to_customer_safe_dict()

    def get_package(
        self,
        package_id: str,
        *,
        context: TenantExecutionContext | None = None,
    ) -> PackageRecord | None:
        ctx = self._effective_context(context)
        with self._lock:
            if package_id in self._legacy_packages:
                raise SecurityError(
                    "Legacy unscoped package access denied.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            return self._packages.get((ctx.tenant_id, package_id))

    def list_artifacts(
        self,
        *,
        job_id: str | None = None,
        execution_id: str | None = None,
        artifact_type: ArtifactType | None = None,
        context: TenantExecutionContext | None = None,
    ) -> tuple[ArtifactRecord, ...]:
        ctx = self._effective_context(context)
        with self._lock:
            items = [
                a
                for (tid, _aid), a in self._artifacts.items()
                if tid == ctx.tenant_id
                and (job_id is None or a.job_id == job_id)
                and (execution_id is None or a.execution_id == execution_id)
                and (artifact_type is None or a.artifact_type is artifact_type)
            ]
            items.sort(key=lambda a: (a.created_at, a.artifact_id))
            return tuple(items)

    def list_packages(
        self,
        *,
        job_id: str | None = None,
        execution_id: str | None = None,
        package_version: str | None = None,
        context: TenantExecutionContext | None = None,
    ) -> tuple[PackageRecord, ...]:
        ctx = self._effective_context(context)
        with self._lock:
            items = [
                p
                for (tid, _pid), p in self._packages.items()
                if tid == ctx.tenant_id
                and (job_id is None or p.job_id == job_id)
                and (execution_id is None or p.execution_id == execution_id)
                and (package_version is None or p.package_version == package_version)
            ]
            items.sort(key=lambda p: (p.version_number, p.created_at, p.package_id))
            return tuple(items)

    def next_version_number(
        self,
        job_id: str,
        *,
        context: TenantExecutionContext | None = None,
    ) -> int:
        pkgs = self.list_packages(job_id=job_id, context=context)
        if not pkgs:
            return 1
        return max(p.version_number for p in pkgs) + 1
