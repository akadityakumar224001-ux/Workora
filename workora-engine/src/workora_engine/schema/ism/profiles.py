"""Persistent, versioned, tenant-isolated reusable mapping profile store (ISM §9).

Features:
- Atomic `0o600` JSON persistence under `<persist_dir>/registry/ism_profiles/` (`0o700` dirs).
- Full restart hydration from disk on initialization (no in-memory loss across restarts).
- Symlink refusal & `resolve_safe_path()` directory confinement.
- Strict tenant isolation (`ACCESS_VIOLATION` on cross-tenant read/update).
- Immutable historical approved versions
  (`DRAFT -> PENDING_APPROVAL -> APPROVED -> SUPERSEDED/DEPRECATED`).
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError, SecurityError
from workora_engine.core.security import resolve_safe_path, validate_identifier
from workora_engine.schema.ism.models import (
    ALLOWED_PROFILE_TRANSITIONS,
    MappingProfile,
    ProfileLifecycleStatus,
)
from workora_engine.schema.models import InferredDataType


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    return datetime.fromisoformat(raw)


def _profile_from_dict(data: dict[str, Any]) -> MappingProfile:
    exp_types = {k: InferredDataType(v) for k, v in data.get("expected_types", {}).items()}
    return MappingProfile(
        profile_id=str(data["profile_id"]),
        tenant_id=str(data["tenant_id"]),
        customer_ref=str(data["customer_ref"]),
        source_system=str(data.get("source_system", "")),
        mapping_version=int(data["mapping_version"]),
        status=ProfileLifecycleStatus(str(data["status"])),
        source_schema_fingerprint=str(data["source_schema_fingerprint"]),
        order_insensitive_fingerprint=str(data["order_insensitive_fingerprint"]),
        worksheet_name=str(data.get("worksheet_name", "")),
        approved_mappings={str(k): str(v) for k, v in data.get("approved_mappings", {}).items()},
        original_column_names={
            str(k): str(v) for k, v in data.get("original_column_names", {}).items()
        },
        expected_types=exp_types,
        business_descriptions={
            str(k): str(v) for k, v in data.get("business_descriptions", {}).items()
        },
        value_pattern_signatures={
            str(k): str(v) for k, v in data.get("value_pattern_signatures", {}).items()
        },
        created_at=(
            _parse_dt(data.get("created_at"))
            or datetime.fromisoformat("2026-01-01T00:00:00+00:00")
        ),
        created_by=str(data.get("created_by", "system")),
        approved_at=_parse_dt(data.get("approved_at")),
        approved_by=str(data["approved_by"]) if data.get("approved_by") else None,
        parent_profile_version=(
            int(data["parent_profile_version"])
            if data.get("parent_profile_version") is not None
            else None
        ),
    )


class MappingProfileStore:
    """Thread-safe persistent store for reusable ISM MappingProfile versions."""

    def __init__(self, persist_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._profiles: dict[tuple[str, int], MappingProfile] = {}
        self._base_dir: Path | None = None
        if persist_dir is not None:
            if persist_dir.exists() and persist_dir.is_symlink():
                raise SecurityError(
                    "Profile persist_dir must not be a symlink.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
            base = persist_dir / "registry" / "ism_profiles"
            base.mkdir(parents=True, exist_ok=True)
            os.chmod(base, 0o700)
            self._base_dir = base.resolve()
            self._hydrate_from_disk()

    def _hydrate_from_disk(self) -> None:
        if self._base_dir is None:
            return
        for json_file in sorted(self._base_dir.glob("*.json")):
            if json_file.is_symlink() or not json_file.is_file():
                continue
            try:
                raw = json.loads(json_file.read_text(encoding="utf-8"))
                prof = _profile_from_dict(raw)
                self._profiles[(prof.profile_id, prof.mapping_version)] = prof
            except (OSError, KeyError, ValueError, TypeError):
                # Corrupt snapshot files are never silently trusted or deleted.
                continue

    def _write_atomic(self, profile: MappingProfile) -> None:
        if self._base_dir is None:
            return
        validate_identifier(profile.profile_id, label="profile_id")
        rel = f"{profile.profile_id}_v{profile.mapping_version}.json"
        target = resolve_safe_path(self._base_dir, rel)
        payload = json.dumps(profile.to_dict(), indent=2, sort_keys=True).encode("utf-8")
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target.parent,
                prefix=".ismp_",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        except OSError:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise

    def save_profile(self, profile: MappingProfile) -> MappingProfile:
        """Register a new profile version; never overwrite an existing APPROVED version."""
        with self._lock:
            key = (profile.profile_id, profile.mapping_version)
            existing = self._profiles.get(key)
            if existing is not None:
                if existing.tenant_id != profile.tenant_id:
                    raise SecurityError(
                        "Cross-tenant mapping profile overwrite rejected.",
                        code=ErrorCode.ACCESS_VIOLATION,
                    )
                if existing.status in {
                    ProfileLifecycleStatus.APPROVED,
                    ProfileLifecycleStatus.SUPERSEDED,
                    ProfileLifecycleStatus.DEPRECATED,
                }:
                    raise DataError(
                        f"Mapping profile '{profile.profile_id}' v{profile.mapping_version} is "
                        f"immutable in status '{existing.status.value}'. Create a new version.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                    )
            self._write_atomic(profile)
            self._profiles[key] = profile
            return profile

    def transition_status(
        self,
        profile_id: str,
        mapping_version: int,
        new_status: ProfileLifecycleStatus,
        *,
        tenant_id: str,
        actor: str,
    ) -> MappingProfile:
        """Enforce ALLOWED_PROFILE_TRANSITIONS and persist updated lifecycle status."""
        with self._lock:
            prof = self.get_profile(
                profile_id, mapping_version=mapping_version, tenant_id=tenant_id
            )
            if new_status not in ALLOWED_PROFILE_TRANSITIONS[prof.status]:
                raise ProcessingError(
                    f"Invalid profile transition: {prof.status.value} -> {new_status.value}.",
                    code=ErrorCode.INVALID_STATE_TRANSITION,
                )
            from workora_engine.core.models import utc_now

            updated = MappingProfile(
                profile_id=prof.profile_id,
                tenant_id=prof.tenant_id,
                customer_ref=prof.customer_ref,
                source_system=prof.source_system,
                mapping_version=prof.mapping_version,
                status=new_status,
                source_schema_fingerprint=prof.source_schema_fingerprint,
                order_insensitive_fingerprint=prof.order_insensitive_fingerprint,
                worksheet_name=prof.worksheet_name,
                approved_mappings=prof.approved_mappings,
                original_column_names=prof.original_column_names,
                expected_types=prof.expected_types,
                business_descriptions=prof.business_descriptions,
                value_pattern_signatures=prof.value_pattern_signatures,
                created_at=prof.created_at,
                created_by=prof.created_by,
                approved_at=(
                    utc_now() if new_status is ProfileLifecycleStatus.APPROVED else prof.approved_at
                ),
                approved_by=(
                    actor if new_status is ProfileLifecycleStatus.APPROVED else prof.approved_by
                ),
                parent_profile_version=prof.parent_profile_version,
            )
            self._write_atomic(updated)
            self._profiles[(prof.profile_id, prof.mapping_version)] = updated
            return updated

    def get_profile(
        self,
        profile_id: str,
        *,
        mapping_version: int | None = None,
        tenant_id: str,
    ) -> MappingProfile:
        """Retrieve a specific or latest version of a profile enforcing tenant isolation."""
        with self._lock:
            if mapping_version is not None:
                prof = self._profiles.get((profile_id, mapping_version))
                if prof is None:
                    raise DataError(
                        f"Mapping profile '{profile_id}' v{mapping_version} not found.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                    )
            else:
                matches = [p for (pid, _v), p in self._profiles.items() if pid == profile_id]
                if not matches:
                    raise DataError(
                        f"Mapping profile '{profile_id}' not found.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                    )
                matches.sort(key=lambda p: p.mapping_version, reverse=True)
                prof = matches[0]
            if prof.tenant_id != tenant_id:
                raise SecurityError(
                    "Cross-tenant mapping profile access denied.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            return prof

    def list_versions(self, profile_id: str, *, tenant_id: str) -> tuple[MappingProfile, ...]:
        """List all persisted versions of a profile for audit & reproducibility."""
        with self._lock:
            matches = [
                p
                for (pid, _v), p in self._profiles.items()
                if pid == profile_id and p.tenant_id == tenant_id
            ]
            matches.sort(key=lambda p: p.mapping_version)
            return tuple(matches)

    def find_compatible_approved_profile(
        self,
        *,
        tenant_id: str,
        customer_ref: str,
        source_schema_fingerprint: str,
        order_insensitive_fingerprint: str,
        worksheet_name: str = "",
        source_system: str = "",
    ) -> MappingProfile | None:
        """Find best APPROVED profile matching tenant/customer and fingerprint/source context."""
        with self._lock:
            candidates = [
                p
                for p in self._profiles.values()
                if p.tenant_id == tenant_id
                and p.customer_ref == customer_ref
                and p.status is ProfileLifecycleStatus.APPROVED
                and p.worksheet_name == worksheet_name
                and (not source_system or p.source_system == source_system)
            ]
            # Exact fingerprint match wins first.
            exact = [
                p for p in candidates if p.source_schema_fingerprint == source_schema_fingerprint
            ]
            if exact:
                exact.sort(key=lambda p: p.mapping_version, reverse=True)
                return exact[0]
            # Order-insensitive match next (reordered equivalent columns).
            reordered = [
                p
                for p in candidates
                if p.order_insensitive_fingerprint == order_insensitive_fingerprint
            ]
            if reordered:
                reordered.sort(key=lambda p: p.mapping_version, reverse=True)
                return reordered[0]
            # Otherwise return latest approved profile for the same customer/source so drift runs.
            if candidates and source_system:
                candidates.sort(key=lambda p: p.mapping_version, reverse=True)
                return candidates[0]
            return None
