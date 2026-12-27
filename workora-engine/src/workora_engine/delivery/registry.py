"""Thread-safe central artifact and delivery package registry (Milestone E9 §3 & §9)."""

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
from workora_engine.core.security import resolve_safe_path
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    DeliveryReason,
    PackageRecord,
    PublicationStatus,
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
    )


class ArtifactRegistry:
    """Central thread-safe registry persisting artifacts, immutable package versions, and audit."""

    def __init__(self, persist_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._artifacts: dict[str, ArtifactRecord] = {}
        self._packages: dict[str, PackageRecord] = {}
        self._audit: list[dict[str, Any]] = []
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

    def _atomic_write(self, rel_path: str, payload: Any) -> None:
        if self._persist_root is None:
            return
        target = resolve_safe_path(self._persist_root, rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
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
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise InfrastructureError(
                f"Failed to persist registry record: {type(exc).__name__}",
                code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
            ) from exc

    def _load_from_disk(self) -> None:
        if self._persist_root is None:
            return
        art_dir = self._persist_root / "artifacts"
        if art_dir.exists():
            for path in sorted(art_dir.rglob("*.json")):
                if path.is_symlink():
                    continue
                try:
                    rec = _deserialize_artifact(json.loads(path.read_text(encoding="utf-8")))
                    self._artifacts[rec.artifact_id] = rec
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        pkg_dir = self._persist_root / "packages"
        if pkg_dir.exists():
            for path in sorted(pkg_dir.rglob("*.json")):
                if path.is_symlink():
                    continue
                try:
                    pkg = _deserialize_package(json.loads(path.read_text(encoding="utf-8")))
                    self._packages[pkg.package_id] = pkg
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        audit_file = self._persist_root / "audit" / "delivery_audit.json"
        if audit_file.exists() and not audit_file.is_symlink():
            try:
                raw_a = json.loads(audit_file.read_text(encoding="utf-8"))
                if isinstance(raw_a, list):
                    self._audit = raw_a
            except (OSError, ValueError):
                pass

    def record_audit(self, event_type: str, target_id: str, detail: dict[str, Any]) -> None:
        entry = {
            "event_type": event_type,
            "target_id": target_id,
            "detail": detail,
            "timestamp": utc_now().isoformat(),
        }
        with self._lock:
            self._audit.append(entry)
            self._atomic_write("audit/delivery_audit.json", self._audit)

    def get_audit_log(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(dict(e) for e in self._audit)

    def register_artifact(self, record: ArtifactRecord) -> None:
        _validate_logical_key(record.storage_key)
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
        with self._lock:
            if record.artifact_id in self._artifacts:
                raise ProcessingError(
                    f"Duplicate artifact_id registration rejected: '{record.artifact_id}'.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            self._artifacts[record.artifact_id] = record
            self._atomic_write(f"artifacts/{record.artifact_id}.json", record.to_dict())
        self.record_audit(
            "ARTIFACT_REGISTERED",
            record.artifact_id,
            {
                "execution_id": record.execution_id,
                "artifact_type": record.artifact_type.value,
                "version": record.artifact_version,
            },
        )

    def mark_artifact_replaced(self, old_artifact_id: str, new_artifact_id: str) -> ArtifactRecord:
        with self._lock:
            old = self._artifacts.get(old_artifact_id)
            if old is None:
                raise ProcessingError(
                    f"Artifact not found: '{old_artifact_id}'.",
                    code=ErrorCode.FILE_NOT_FOUND,
                )
            updated = replace(
                old,
                publication_status=PublicationStatus.SUPERSEDED,
                replaced_by_artifact_id=new_artifact_id,
            )
            self._artifacts[old_artifact_id] = updated
            self._atomic_write(f"artifacts/{old_artifact_id}.json", updated.to_dict())
        self.record_audit(
            "ARTIFACT_SUPERSEDED",
            old_artifact_id,
            {"replaced_by": new_artifact_id},
        )
        return updated

    def mark_artifact_deleted(self, artifact_id: str, reason: str) -> ArtifactRecord:
        with self._lock:
            rec = self._artifacts.get(artifact_id)
            if rec is None:
                raise ProcessingError(
                    f"Artifact not found: '{artifact_id}'.",
                    code=ErrorCode.FILE_NOT_FOUND,
                )
            updated = replace(rec, publication_status=PublicationStatus.DELETED)
            self._artifacts[artifact_id] = updated
            self._atomic_write(f"artifacts/{artifact_id}.json", updated.to_dict())
        self.record_audit("ARTIFACT_DELETED", artifact_id, {"reason": reason})
        return updated

    def register_package(self, package: PackageRecord) -> None:
        if package.directory_key is not None:
            _validate_logical_key(package.directory_key)
        if package.zip_key is not None:
            _validate_logical_key(package.zip_key)
        _validate_logical_key(package.manifest_key)
        with self._lock:
            existing = self._packages.get(package.package_id)
            if existing is not None:
                raise ProcessingError(
                    f"Published package version is immutable: '{package.package_id}'.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            self._packages[package.package_id] = package
            self._atomic_write(f"packages/{package.package_id}.json", package.to_dict())
            if package.parent_package_id is not None:
                parent = self._packages.get(package.parent_package_id)
                if parent is not None:
                    sup = replace(
                        parent,
                        publication_status=PublicationStatus.SUPERSEDED,
                        replaced_by_package_id=package.package_id,
                    )
                    self._packages[parent.package_id] = sup
                    self._atomic_write(f"packages/{parent.package_id}.json", sup.to_dict())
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
        )

    def mark_package_deleted(self, package_id: str, reason: str) -> PackageRecord:
        with self._lock:
            pkg = self._packages.get(package_id)
            if pkg is None:
                raise ProcessingError(
                    f"Package not found: '{package_id}'.",
                    code=ErrorCode.FILE_NOT_FOUND,
                )
            updated = replace(pkg, publication_status=PublicationStatus.DELETED)
            self._packages[package_id] = updated
            self._atomic_write(f"packages/{package_id}.json", updated.to_dict())
        self.record_audit("PACKAGE_DELETED", package_id, {"reason": reason})
        return updated

    def get_artifact(self, artifact_id: str) -> ArtifactRecord | None:
        with self._lock:
            return self._artifacts.get(artifact_id)

    def get_package(self, package_id: str) -> PackageRecord | None:
        with self._lock:
            return self._packages.get(package_id)

    def list_artifacts(
        self,
        *,
        job_id: str | None = None,
        execution_id: str | None = None,
        artifact_type: ArtifactType | None = None,
    ) -> tuple[ArtifactRecord, ...]:
        with self._lock:
            items = [
                a
                for a in self._artifacts.values()
                if (job_id is None or a.job_id == job_id)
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
    ) -> tuple[PackageRecord, ...]:
        with self._lock:
            items = [
                p
                for p in self._packages.values()
                if (job_id is None or p.job_id == job_id)
                and (execution_id is None or p.execution_id == execution_id)
                and (package_version is None or p.package_version == package_version)
            ]
            items.sort(key=lambda p: (p.version_number, p.created_at, p.package_id))
            return tuple(items)

    def next_version_number(self, job_id: str) -> int:
        pkgs = self.list_packages(job_id=job_id)
        if not pkgs:
            return 1
        return max(p.version_number for p in pkgs) + 1
