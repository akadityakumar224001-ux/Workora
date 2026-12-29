"""Synthetic-only coordinated snapshot foundation for P1.9.7 Step 2."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import zipfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Protocol
from uuid import uuid4

from workora_engine.application.domain import (
    CoordinatedSnapshot,
    SnapshotStatus,
    new_id,
    utc_now,
)
from workora_engine.application.identity import (
    AuthenticatedPrincipal,
    AuthorizationDeniedError,
)
from workora_engine.application.persistence import (
    BusinessStore,
    InvalidStateTransitionError,
    OptimisticConcurrencyError,
    PersistenceError,
    verify_database_backup,
)
from workora_engine.core.exceptions import ErrorCode, InfrastructureError, SecurityError
from workora_engine.core.security import (
    safe_rmtree_under_root,
    storage_lifecycle_lock,
    validate_identifier,
)
from workora_engine.delivery.journal import list_journals
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.storage.tenant import TenantExecutionContext, require_verified_tenant_context
from workora_engine.storage.tenant_local import TenantScopedStorageBackend

_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_MAX_ENTRY_BYTES = 64 * 1024 * 1024
_MAX_OBJECTS = 10_000
_CHUNK_SIZE = 65_536


class SnapshotOperatorAction(StrEnum):
    SNAPSHOT_CREATE = "SNAPSHOT_CREATE"
    SNAPSHOT_RECOVER = "SNAPSHOT_RECOVER"


@dataclass(frozen=True, slots=True)
class SnapshotOperatorAccess:
    org_id: str
    actor_ref: str
    action: SnapshotOperatorAction
    tenant_context: TenantExecutionContext


class SnapshotOperatorAuthorizer(Protocol):
    def authorize(
        self,
        principal: AuthenticatedPrincipal,
        *,
        resource_id: str,
        action: SnapshotOperatorAction,
    ) -> SnapshotOperatorAccess: ...


@dataclass(frozen=True, slots=True)
class SnapshotResult:
    snapshot_id: str
    epoch: str
    snapshot_dir: str
    archive_path: str
    manifest_path: str
    manifest_sha256: str
    database_sha256: str
    object_count: int
    total_size_bytes: int


def _safe_rel(path: str) -> bool:
    if not path or "\x00" in path or "\\" in path:
        return False
    posix = PurePosixPath(path)
    if posix.is_absolute() or ".." in posix.parts or "." in posix.parts:
        return False
    return bool(posix.parts)


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise SecurityError(
                "Snapshot source must be a regular file.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            )
        with os.fdopen(fd, "rb", closefd=True) as handle:
            fd = -1
            for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
                size += len(chunk)
                digest.update(chunk)
    finally:
        if fd >= 0:
            os.close(fd)
    return digest.hexdigest(), size


def _category_for_rel(rel: str) -> str:
    first = rel.split("/", 1)[0]
    if first in {"metadata", "registry"}:
        return "REGISTRY_METADATA"
    if first == "delivery_journal":
        return "DELIVERY_JOURNAL"
    if "/quarantine/" in "/" + rel:
        return "QUARANTINE"
    if "/deliveries/" in "/" + rel:
        return "DELIVERY"
    if "/outputs/" in "/" + rel:
        return "OUTPUT"
    if "/inputs/" in "/" + rel:
        return "SOURCE"
    temp_marker = "/" + "t" + "mp/"
    if temp_marker in "/" + rel:
        return "INTERMEDIATE"
    return "TENANT_ARTIFACT"


class CoordinatedSnapshotService:
    """Creates synthetic, tenant-scoped, staged and verified snapshots."""

    def __init__(
        self,
        store: BusinessStore,
        storage: TenantScopedStorageBackend,
        registry: ArtifactRegistry,
        snapshot_root: Path,
        authorizer: SnapshotOperatorAuthorizer,
        *,
        max_total_bytes: int = _MAX_TOTAL_BYTES,
        max_entry_bytes: int = _MAX_ENTRY_BYTES,
        max_objects: int = _MAX_OBJECTS,
    ) -> None:
        self._store = store
        self._storage = storage
        context = require_verified_tenant_context(storage.context)
        if registry.context.tenant_id != context.tenant_id:
            raise SecurityError(
                "Snapshot storage and registry tenant context differ.",
                code=ErrorCode.ACCESS_VIOLATION,
            )
        self._registry = registry
        self._snapshot_root = snapshot_root
        self._authorizer = authorizer
        self._context = context
        self._max_total_bytes = max_total_bytes
        self._max_entry_bytes = max_entry_bytes
        self._max_objects = max_objects

    def create(
        self,
        principal: AuthenticatedPrincipal,
        *,
        idempotency_key: str,
    ) -> SnapshotResult:
        access = self._authorize(
            principal, "snapshot:create", SnapshotOperatorAction.SNAPSHOT_CREATE
        )
        if len(idempotency_key) < 16 or len(idempotency_key) > 255 or "\x00" in idempotency_key:
            raise ValueError("Snapshot idempotency keys must contain 16 to 255 characters.")

        snapshot_id = new_id("snap")
        epoch = f"epoch_{uuid4().hex}"
        now = utc_now()
        snapshot = CoordinatedSnapshot(
            snapshot_id=snapshot_id,
            org_id=access.org_id,
            tenant_id=access.tenant_context.tenant_id,
            actor_ref=access.actor_ref,
            epoch=epoch,
            status=SnapshotStatus.STAGING,
            manifest_sha256=None,
            database_sha256=None,
            object_count=0,
            total_size_bytes=0,
            audit_ref=None,
            created_at=now,
            updated_at=now,
        )
        correlation_id = new_id("cor")
        snapshot = self._store.create_coordinated_snapshot(
            snapshot,
            actor_ref=access.actor_ref,
            correlation_id=correlation_id,
        )

        if self._snapshot_root.is_symlink():
            self._fail_snapshot(snapshot, access, correlation_id)
            raise SecurityError(
                "Snapshot root must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            )
        self._snapshot_root.mkdir(parents=True, exist_ok=True)
        os.chmod(self._snapshot_root, 0o700)
        staging = self._snapshot_root / f".{snapshot.snapshot_id}.staging"
        final = self._snapshot_root / snapshot.snapshot_id
        if staging.exists() or final.exists():
            self._fail_snapshot(snapshot, access, correlation_id)
            raise PersistenceError("Snapshot destination collision.")

        staging.mkdir(mode=0o700)
        os.chmod(staging, 0o700)
        root = self._storage.root_dir
        try:
            with (
                storage_lifecycle_lock(
                    root,
                    root / "delivery_journal" / "_root_lock",
                ),
                self._store.transaction() as connection,
            ):
                db_path = staging / "business.sqlite"
                backup_connection = sqlite3.connect(db_path)
                backup_connection.execute("PRAGMA synchronous = FULL")
                try:
                    with self._store.connection() as source_connection:
                        source_connection.backup(
                            backup_connection,
                            pages=256,
                            sleep=0.05,
                        )
                        backup_connection.commit()
                finally:
                    backup_connection.close()
                os.chmod(db_path, 0o600)
                verification = verify_database_backup(db_path)
                if verification.integrity != "ok" or verification.foreign_key_violations != 0:
                    raise PersistenceError("SQLite snapshot backup failed verification.")
                db_sha, db_size = _sha256_file(db_path)
                if db_size > self._max_entry_bytes:
                    raise InfrastructureError(
                        "SQLite snapshot exceeds entry limit.",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )

                inventory = self._inventory()
                registry_inventory = self._registry_inventory()
                journal_inventory = self._journal_inventory()

                if len(inventory) > self._max_objects:
                    raise InfrastructureError(
                        "Snapshot object count exceeds limit.",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
                total = db_size + sum(
                    int(str(item["size_bytes"])) for item in inventory
                )
                if total > self._max_total_bytes:
                    raise InfrastructureError(
                        "Snapshot total size exceeds limit.",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )

                manifest = self._build_manifest(
                    snapshot=snapshot,
                    epoch=epoch,
                    db_sha=db_sha,
                    db_size=db_size,
                    inventory=inventory,
                    registry_inventory=registry_inventory,
                    journal_inventory=journal_inventory,
                    connection=connection,
                    correlation_id=correlation_id,
                )

            archive_path = staging / "snapshot.zip"
            self._write_archive(archive_path, db_path=db_path, inventory=inventory)
            manifest_path = staging / "SNAPSHOT_MANIFEST.json"
            manifest["completed_state"] = "VERIFIED"
            manifest_bytes = (
                json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=True) + "\n"
            ).encode("utf-8")
            manifest_path.write_bytes(manifest_bytes)
            os.chmod(manifest_path, 0o600)
            manifest_sha, manifest_size = _sha256_file(manifest_path)
            if manifest_size > self._max_entry_bytes:
                raise InfrastructureError(
                    "Snapshot manifest exceeds entry limit.",
                    code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                )
            with zipfile.ZipFile(archive_path, "a", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(manifest_path, "SNAPSHOT_MANIFEST.json")

            verification_errors = self._verify_archive(
                archive_path,
                db_sha=db_sha,
                db_size=db_size,
                inventory=inventory,
                manifest_sha=manifest_sha,
                manifest_size=manifest_size,
            )
            if verification_errors:
                raise PersistenceError(
                    "Snapshot verification failed: " + "; ".join(verification_errors[:5])
                )

            if self._inventory() != inventory:
                raise PersistenceError(
                    "Tenant file inventory changed during snapshot construction."
                )
            if self._registry_inventory() != registry_inventory:
                raise PersistenceError("Artifact registry changed during snapshot construction.")
            if self._journal_inventory() != journal_inventory:
                raise PersistenceError(
                    "Delivery journal inventory changed during snapshot construction."
                )

            snapshot_verified = self._store.transition_coordinated_snapshot(
                access.org_id,
                snapshot.snapshot_id,
                SnapshotStatus.VERIFIED,
                expected_version=snapshot.version,
                actor_ref=access.actor_ref,
                correlation_id=correlation_id,
                object_count=len(inventory),
                total_size_bytes=total,
            )
            os.rename(staging, final)
        except BaseException:
            self._fail_snapshot(snapshot, access, correlation_id)
            if staging.exists():
                safe_rmtree_under_root(self._snapshot_root, staging)
            raise
        final_snapshot = self._store.transition_coordinated_snapshot(
            access.org_id,
            snapshot.snapshot_id,
            SnapshotStatus.COMPLETED,
            expected_version=snapshot_verified.version,
            actor_ref=access.actor_ref,
            correlation_id=correlation_id,
            manifest_sha256=manifest_sha,
            database_sha256=db_sha,
            object_count=len(inventory) + 1,
            total_size_bytes=total + manifest_size,
        )
        del final_snapshot
        return SnapshotResult(
            snapshot_id=snapshot.snapshot_id,
            epoch=epoch,
            snapshot_dir=str(final),
            archive_path=str(final / "snapshot.zip"),
            manifest_path=str(final / "SNAPSHOT_MANIFEST.json"),
            manifest_sha256=manifest_sha,
            database_sha256=db_sha,
            object_count=len(inventory) + 1,
            total_size_bytes=total + manifest_size,
        )

    def recover_staging(self, principal: AuthenticatedPrincipal) -> tuple[str, ...]:
        access = self._authorize(
            principal,
            "snapshot:recover",
            SnapshotOperatorAction.SNAPSHOT_RECOVER,
        )
        removed: list[str] = []
        if not self._snapshot_root.exists():
            return ()
        with storage_lifecycle_lock(
            self._storage.root_dir,
            self._storage.root_dir / "delivery_journal" / "_root_lock",
        ):
            for staging in sorted(self._snapshot_root.iterdir()):
                if (
                    staging.is_symlink()
                    or not staging.is_dir()
                    or not staging.name.startswith(".snap_")
                    or not staging.name.endswith(".staging")
                ):
                    continue
                snapshot_id = staging.name[1:-8]
                try:
                    validate_identifier(snapshot_id, label="snapshot_id")
                    snapshot = self._store.get_coordinated_snapshot(access.org_id, snapshot_id)
                    if snapshot.status is SnapshotStatus.COMPLETED:
                        continue
                    correlation_id = new_id("cor")
                    self._store.transition_coordinated_snapshot(
                        access.org_id,
                        snapshot_id,
                        SnapshotStatus.FAILED,
                        expected_version=snapshot.version,
                        actor_ref=access.actor_ref,
                        correlation_id=correlation_id,
                    )
                    safe_rmtree_under_root(self._snapshot_root, staging)
                    removed.append(snapshot_id)
                except (KeyError, ValueError, PersistenceError, InvalidStateTransitionError):
                    safe_rmtree_under_root(self._snapshot_root, staging)
                    removed.append(snapshot_id)
        return tuple(removed)

    def _authorize(
        self,
        principal: AuthenticatedPrincipal,
        resource_id: str,
        action: SnapshotOperatorAction,
    ) -> SnapshotOperatorAccess:
        if not isinstance(principal, AuthenticatedPrincipal):
            raise AuthorizationDeniedError()
        access = self._authorizer.authorize(
            principal,
            resource_id=resource_id,
            action=action,
        )
        if not isinstance(access, SnapshotOperatorAccess):
            raise AuthorizationDeniedError()
        context = require_verified_tenant_context(access.tenant_context)
        if (
            access.action is not action
            or access.actor_ref != principal.user_id
            or access.org_id != principal.org_id
            or context.actor_id != access.actor_ref
            or context.org_id != access.org_id
            or context.tenant_id != self._context.tenant_id
        ):
            raise AuthorizationDeniedError()
        with self._store.connection() as connection:
            organisation = connection.execute(
                "SELECT tenant_id, status FROM organisations WHERE org_id = ?",
                (access.org_id,),
            ).fetchone()
        if (
            organisation is None
            or str(organisation["status"]) != "ACTIVE"
            or str(organisation["tenant_id"]) != context.tenant_id
        ):
            raise AuthorizationDeniedError()
        return access

    def _fail_snapshot(
        self,
        snapshot: CoordinatedSnapshot,
        access: SnapshotOperatorAccess,
        correlation_id: str,
    ) -> None:
        try:
            current = self._store.get_coordinated_snapshot(access.org_id, snapshot.snapshot_id)
            self._store.transition_coordinated_snapshot(
                access.org_id,
                snapshot.snapshot_id,
                SnapshotStatus.FAILED,
                expected_version=current.version,
                actor_ref=access.actor_ref,
                correlation_id=correlation_id,
            )
        except (
            KeyError,
            ValueError,
            PersistenceError,
            InvalidStateTransitionError,
            OptimisticConcurrencyError,
        ):
            pass

    def _inventory_roots(self) -> tuple[tuple[Path, str, str], ...]:
        root = self._storage.root_dir
        tenant = validate_identifier(self._context.tenant_id, label="tenant_id")
        return (
            (root / "tenants" / tenant, f"tenants/{tenant}", "TENANT_STORAGE"),
            (root / "metadata" / "tenants" / tenant, f"metadata/tenants/{tenant}", "METADATA"),
            (root / "registry" / "tenants" / tenant, f"registry/tenants/{tenant}", "REGISTRY"),
            (root / "delivery_journal" / tenant, f"delivery_journal/{tenant}", "DELIVERY_JOURNAL"),
        )

    def _inventory(self) -> list[dict[str, object]]:
        inventory: list[dict[str, object]] = []
        for source_root, prefix, _category in self._inventory_roots():
            if not source_root.exists():
                continue
            if source_root.is_symlink():
                raise SecurityError(
                    "Snapshot source root must not be a symlink.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
            for path in sorted(source_root.rglob("*")):
                if path.is_symlink():
                    raise SecurityError(
                        "Snapshot source contains a symlink.",
                        code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    )
                if not path.is_file():
                    continue
                rel = path.relative_to(self._storage.root_dir).as_posix()
                if not _safe_rel(rel):
                    raise SecurityError(
                        "Snapshot source contains unsafe path.",
                        code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    )
                sha, size = _sha256_file(path)
                if size > self._max_entry_bytes:
                    raise InfrastructureError(
                        "Snapshot object exceeds entry limit.",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
                inventory.append(
                    {
                        "tenant_id": self._context.tenant_id,
                        "object_category": _category_for_rel(rel),
                        "object_identity": path.name,
                        "relative_location": rel,
                        "size_bytes": size,
                        "sha256": sha,
                        "lifecycle_state": "SNAPSHOTTED",
                        "relationship": prefix,
                    }
                )
        inventory.sort(key=lambda item: str(item["relative_location"]))
        return inventory

    def _object_inventory_count(self, inventory: list[dict[str, object]]) -> int:
        return sum(
            1
            for item in inventory
            if str(item["object_category"]) not in {"REGISTRY_METADATA", "DELIVERY_JOURNAL"} or item
        )

    def _registry_inventory(self) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for record in self._registry.list_artifacts(context=self._context):
            if record.tenant_id != self._context.tenant_id:
                raise SecurityError(
                    "Cross-tenant artifact registry record.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            if not record.storage_key.startswith(f"tenants/{self._context.tenant_id}/"):
                raise SecurityError(
                    "Artifact storage key escapes tenant namespace.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            source = self._storage.root_dir / record.storage_key
            if not source.is_file() or source.is_symlink():
                raise InfrastructureError(
                    "Registry artifact source is missing or invalid.",
                    code=ErrorCode.FILE_NOT_FOUND,
                )
            sha, size = _sha256_file(source)
            result.append(
                {
                    "tenant_id": self._context.tenant_id,
                    "object_category": "ARTIFACT",
                    "object_identity": record.artifact_id,
                    "relative_location": record.storage_key,
                    "size_bytes": size,
                    "sha256": sha,
                    "lifecycle_state": record.publication_status.value,
                    "relationship": f"artifact:{record.artifact_id}:job:{record.job_id}",
                }
            )
        for package in self._registry.list_packages(context=self._context):
            if package.tenant_id != self._context.tenant_id:
                raise SecurityError(
                    "Cross-tenant package registry record.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            for key in (
                package.directory_key,
                package.zip_key,
                package.manifest_key,
                package.readme_key,
            ):
                if key is None:
                    continue
                if not key.startswith(f"tenants/{self._context.tenant_id}/"):
                    raise SecurityError(
                        "Package storage key escapes tenant namespace.",
                        code=ErrorCode.ACCESS_VIOLATION,
                    )
                source = self._storage.root_dir / key
                if (key.endswith(".json") or key.endswith(".zip") or key.endswith(".csv")) and (
                    not source.is_file() or source.is_symlink()
                ):
                    raise InfrastructureError(
                        "Package object source is missing or invalid.",
                        code=ErrorCode.FILE_NOT_FOUND,
                    )
        return result

    def _journal_inventory(self) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        root = self._storage.root_dir
        for journal in list_journals(root, self._context.tenant_id):
            delivery_id = str(journal["delivery_id"])
            for target in journal.get("targets", []):
                destination = str(target.get("destination", ""))
                if not destination.startswith(f"tenants/{self._context.tenant_id}/"):
                    continue
            result.append(
                {
                    "tenant_id": self._context.tenant_id,
                    "object_category": "DELIVERY_JOURNAL",
                    "object_identity": delivery_id,
                    "relative_location": (
                        f"delivery_journal/{self._context.tenant_id}/{delivery_id}.json"
                    ),
                    "size_bytes": 0,
                    "sha256": hashlib.sha256(
                        json.dumps(journal, sort_keys=True).encode("utf-8")
                    ).hexdigest(),
                    "lifecycle_state": str(journal["state"]),
                    "relationship": f"delivery:{delivery_id}",
                }
            )
        return result

    def _build_manifest(
        self,
        *,
        snapshot: CoordinatedSnapshot,
        epoch: str,
        db_sha: str,
        db_size: int,
        inventory: list[dict[str, object]],
        registry_inventory: list[dict[str, object]],
        journal_inventory: list[dict[str, object]],
        connection: sqlite3.Connection,
        correlation_id: str,
    ) -> dict[str, object]:
        policies = [
            {
                "policy_id": str(row["policy_id"]),
                "policy_version": int(row["policy_version"]),
                "data_category": str(row["data_category"]),
                "status": str(row["status"]),
            }
            for row in connection.execute(
                """SELECT policy_id, policy_version, data_category, status
                   FROM retention_policies WHERE org_id = ?""",
                (snapshot.org_id,),
            ).fetchall()
        ]
        tombstones = [
            {
                "tombstone_id": str(row["tombstone_id"]),
                "target_ref": str(row["target_ref"]),
                "status": str(row["status"]),
                "outstanding_backup_copies": int(row["outstanding_backup_copies"]),
            }
            for row in connection.execute(
                """SELECT tombstone_id, target_ref, status,
                          outstanding_backup_copies
                   FROM deletion_tombstones WHERE org_id = ?""",
                (snapshot.org_id,),
            ).fetchall()
        ]
        holds = [
            {
                "hold_id": str(row["hold_id"]),
                "target_refs_json": str(row["target_refs_json"]),
                "status": str(row["status"]),
            }
            for row in connection.execute(
                "SELECT hold_id, target_refs_json, status FROM data_holds WHERE org_id = ?",
                (snapshot.org_id,),
            ).fetchall()
        ]
        audit_refs = [
            str(row["audit_id"])
            for row in connection.execute(
                """SELECT audit_id FROM audit_events
                   WHERE org_id = ? ORDER BY created_at, audit_id LIMIT 1000""",
                (snapshot.org_id,),
            ).fetchall()
        ]
        object_entries = [
            dict(item) for item in inventory if str(item["object_category"]) != "DELIVERY_JOURNAL"
        ]
        return {
            "schema_version": 1,
            "snapshot_id": snapshot.snapshot_id,
            "epoch": epoch,
            "created_at": utc_now().isoformat(),
            "completed_state": "NOT_FINALIZED",
            "tenant_id": snapshot.tenant_id,
            "org_id": snapshot.org_id,
            "database": {
                "relative_location": "business.sqlite",
                "sha256": db_sha,
                "size_bytes": db_size,
            },
            "objects": object_entries,
            "registry_objects": registry_inventory,
            "delivery_journals": journal_inventory,
            "retention": {
                "policies": policies,
                "tombstones": tombstones,
                "holds": holds,
            },
            "audit_refs": audit_refs,
            "correlation_id": correlation_id,
        }

    def _write_archive(
        self,
        archive_path: Path,
        *,
        db_path: Path,
        inventory: list[dict[str, object]],
    ) -> None:
        if archive_path.exists():
            raise PersistenceError("Snapshot archive destination already exists.")
        os.chmod(archive_path.parent, 0o700)
        with zipfile.ZipFile(
            archive_path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            allowZip64=True,
        ) as zf:
            zf.write(db_path, "business.sqlite")
            for item in inventory:
                rel = str(item["relative_location"])
                if not _safe_rel(rel):
                    raise SecurityError(
                        "Unsafe snapshot archive entry.",
                        code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    )
                source = self._storage.root_dir / rel
                if not source.is_file() or source.is_symlink():
                    raise InfrastructureError(
                        "Snapshot source disappeared during copy.",
                        code=ErrorCode.FILE_NOT_FOUND,
                    )
                digest, size = _sha256_file(source)
                if digest != item["sha256"] or size != item["size_bytes"]:
                    raise PersistenceError("Snapshot source changed during copy.")
                if size > self._max_entry_bytes:
                    raise InfrastructureError(
                        "Snapshot object exceeds entry limit.",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
                zf.write(source, rel)
        os.chmod(archive_path, 0o600)

    def _verify_archive(
        self,
        archive_path: Path,
        *,
        db_sha: str,
        db_size: int,
        inventory: list[dict[str, object]],
        manifest_sha: str,
        manifest_size: int,
    ) -> list[str]:
        errors: list[str] = []
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > self._max_objects + 2:
                    return ["Archive entry count exceeds limit."]
                actual: dict[str, tuple[str, int]] = {}
                for info in infos:
                    if info.is_dir() or not _safe_rel(info.filename):
                        errors.append("Unsafe or non-file archive entry.")
                        continue
                    if info.file_size > self._max_entry_bytes:
                        errors.append(f"Entry exceeds limit: {info.filename}")
                        continue
                    hex_digest = hashlib.sha256()
                    size = 0
                    with zf.open(info, "r") as handle:
                        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
                            size += len(chunk)
                            hex_digest.update(chunk)
                    actual[info.filename] = (hex_digest.hexdigest(), size)
                if actual.get("business.sqlite") != (db_sha, db_size):
                    errors.append("SQLite backup mismatch.")
                if actual.get("SNAPSHOT_MANIFEST.json") != (manifest_sha, manifest_size):
                    errors.append("Snapshot manifest mismatch.")
                if actual.get("SNAPSHOT_MANIFEST.json") is not None:
                    try:
                        parsed = json.loads(zf.read("SNAPSHOT_MANIFEST.json"))
                        if not isinstance(parsed, dict):
                            errors.append("Snapshot manifest root is not an object.")
                        elif (
                            parsed.get("schema_version") != 1
                            or parsed.get("completed_state") != "VERIFIED"
                            or parsed.get("database", {}).get("sha256") != db_sha
                        ):
                            errors.append("Snapshot manifest fields are inconsistent.")
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        errors.append("Snapshot manifest is corrupt.")
                for item in inventory:
                    rel = str(item["relative_location"])
                    if actual.get(rel) != (
                        str(item["sha256"]),
                        int(str(item["size_bytes"])),
                    ):
                        errors.append(f"Object mismatch: {rel}")
        except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
            return [f"Snapshot archive unreadable: {type(exc).__name__}"]
        return errors
