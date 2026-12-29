"""Versioned, thread-safe, immutable consent & revocation store (P1.2 ADV-004/005).

Remediations:
- ADV-004: Corrupt persistence JSON files never crash startup; they are preserved untouched,
  `storage_healthy` becomes `False`, and `check_active_consent()` fails closed.
- ADV-005: Canonical scope `(tenant_id, service_code, task_purpose, approved_provider)`.
  Granting a replacement supersedes prior active records in the same scope, and
  `revoke_consent(revoke_scope=True)` invalidates all active consents in that scope.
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
from workora_engine.core.models import utc_now
from workora_engine.core.security import resolve_safe_path, validate_identifier
from workora_engine.privacy.audit import PrivacyAuditLog
from workora_engine.privacy.models import (
    DATA_CLASSIFICATION_RANK,
    AiTaskPurpose,
    ConsentRecord,
    ConsentStatus,
    DataClassification,
    new_consent_id,
)

ConsentScopeKey = tuple[str, str, AiTaskPurpose, str]


def _scope_key(rec: ConsentRecord) -> ConsentScopeKey:
    return (rec.tenant_id, rec.service_code, rec.task_purpose, rec.approved_provider)


def _consent_from_dict(raw: dict[str, Any]) -> ConsentRecord:
    return ConsentRecord(
        consent_id=str(raw["consent_id"]),
        consent_version=int(raw["consent_version"]),
        tenant_id=str(raw["tenant_id"]),
        org_id=str(raw["org_id"]) if raw.get("org_id") else None,
        service_code=str(raw["service_code"]),
        task_purpose=AiTaskPurpose(str(raw["task_purpose"])),
        approved_provider=str(raw["approved_provider"]),
        data_categories=frozenset(str(c) for c in raw.get("data_categories", ())),
        max_classification=DataClassification(str(raw["max_classification"])),
        allow_sample_values=bool(raw.get("allow_sample_values", False)),
        status=ConsentStatus(str(raw["status"])),
        granted_by=str(raw["granted_by"]),
        granted_at=datetime.fromisoformat(str(raw["granted_at"])),
        expires_at=(
            datetime.fromisoformat(str(raw["expires_at"])) if raw.get("expires_at") else None
        ),
        revoked_by=str(raw["revoked_by"]) if raw.get("revoked_by") else None,
        revoked_at=(
            datetime.fromisoformat(str(raw["revoked_at"])) if raw.get("revoked_at") else None
        ),
        revocation_reason=str(raw.get("revocation_reason", "")),
        policy_version_ref=str(raw.get("policy_version_ref", "")),
        terms_version=str(raw.get("terms_version", "1.0")),
        schema_version=str(raw.get("schema_version", "privacy.consent.v1")),
    )


class ConsentStore:
    """Thread-safe immutable consent ledger with canonical scope enforcement & fail-closed load."""

    def __init__(
        self,
        *,
        persist_dir: Path | None = None,
        audit_log: PrivacyAuditLog | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._records: dict[tuple[str, int], ConsentRecord] = {}
        self._audit = audit_log
        self._base_dir: Path | None = None
        self._storage_healthy: bool = True
        self._corrupted_files: list[str] = []
        if persist_dir is not None:
            if persist_dir.exists() and persist_dir.is_symlink():
                raise SecurityError(
                    "Consent persist_dir must not be a symlink.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
            base = persist_dir / "registry" / "privacy_consents"
            base.mkdir(parents=True, exist_ok=True)
            os.chmod(base, 0o700)
            self._base_dir = base.resolve()
            self._hydrate()

    @property
    def storage_healthy(self) -> bool:
        return self._storage_healthy

    @property
    def corrupted_files(self) -> tuple[str, ...]:
        return tuple(self._corrupted_files)

    def _hydrate(self) -> None:
        if self._base_dir is None:
            return
        for jf in sorted(self._base_dir.glob("*.json")):
            if jf.is_symlink() or not jf.is_file():
                self._storage_healthy = False
                self._corrupted_files.append(jf.name)
                continue
            try:
                raw = json.loads(jf.read_text(encoding="utf-8"))
                rec = _consent_from_dict(raw)
                self._records[(rec.consent_id, rec.consent_version)] = rec
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                KeyError,
                ValueError,
                TypeError,
            ):
                # Preserve corrupted file untouched & fail closed (ADV-004).
                self._storage_healthy = False
                self._corrupted_files.append(jf.name)

    def _write_atomic(self, rec: ConsentRecord) -> None:
        if self._base_dir is None:
            return
        validate_identifier(rec.consent_id, label="consent_id")
        target = resolve_safe_path(self._base_dir, f"{rec.consent_id}_v{rec.consent_version}.json")
        payload = json.dumps(rec.to_dict(), indent=2, sort_keys=True).encode("utf-8")
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=target.parent, prefix=".cns_", delete=False
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def _latest_by_id(self) -> dict[str, ConsentRecord]:
        latest: dict[str, ConsentRecord] = {}
        for rec in self._records.values():
            prev = latest.get(rec.consent_id)
            if prev is None or rec.consent_version > prev.consent_version:
                latest[rec.consent_id] = rec
        return latest

    def _append_revoked(
        self,
        latest: ConsentRecord,
        *,
        revoked_by: str,
        reason: str,
    ) -> ConsentRecord:
        next_ver = latest.consent_version + 1
        revoked = ConsentRecord(
            consent_id=latest.consent_id,
            consent_version=next_ver,
            tenant_id=latest.tenant_id,
            org_id=latest.org_id,
            service_code=latest.service_code,
            task_purpose=latest.task_purpose,
            approved_provider=latest.approved_provider,
            data_categories=latest.data_categories,
            max_classification=latest.max_classification,
            allow_sample_values=False,
            status=ConsentStatus.REVOKED,
            granted_by=latest.granted_by,
            granted_at=latest.granted_at,
            expires_at=latest.expires_at,
            revoked_by=revoked_by,
            revoked_at=utc_now(),
            revocation_reason=reason,
            policy_version_ref=latest.policy_version_ref,
            terms_version=latest.terms_version,
        )
        self._write_atomic(revoked)
        self._records[(latest.consent_id, next_ver)] = revoked
        if self._audit is not None:
            self._audit.record(
                event_type="CONSENT_REVOKED",
                tenant_id=latest.tenant_id,
                service_code=latest.service_code,
                actor_ref=revoked_by,
                decision="DENY",
                reason_code="CONSENT_REVOKED",
                provider_id=latest.approved_provider,
                task_purpose=latest.task_purpose.value,
                consent_id=f"{latest.consent_id}@v{next_ver}",
            )
        return revoked

    def grant_consent(
        self,
        *,
        tenant_id: str,
        service_code: str,
        task_purpose: AiTaskPurpose,
        approved_provider: str,
        data_categories: frozenset[str],
        max_classification: DataClassification,
        granted_by: str,
        org_id: str | None = None,
        allow_sample_values: bool = False,
        expires_at: datetime | None = None,
        policy_version_ref: str = "",
        terms_version: str = "1.0",
        consent_id: str | None = None,
    ) -> ConsentRecord:
        """Record an explicit versioned grant, superseding any prior active grant in same scope."""
        if not tenant_id.strip() or not granted_by.strip() or not approved_provider.strip():
            raise ProcessingError(
                "tenant_id, granted_by, and approved_provider must be non-empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not data_categories:
            raise ProcessingError(
                "Explicit consent must specify at least one permitted data category.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        with self._lock:
            cid = consent_id or new_consent_id()
            prev_same_id = [r for (rid, _v), r in self._records.items() if rid == cid]
            if prev_same_id and any(r.tenant_id != tenant_id for r in prev_same_id):
                raise SecurityError(
                    "Cross-tenant consent update rejected.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )

            # Supersede any prior ACTIVE consent in the same canonical scope (ADV-005).
            target_scope: ConsentScopeKey = (
                tenant_id,
                service_code,
                task_purpose,
                approved_provider,
            )
            for existing in self._latest_by_id().values():
                if (
                    existing.consent_id != cid
                    and _scope_key(existing) == target_scope
                    and existing.status is ConsentStatus.ACTIVE
                ):
                    self._append_revoked(
                        existing,
                        revoked_by=granted_by,
                        reason=f"Superseded by replacement consent '{cid}'.",
                    )

            next_ver = (max(r.consent_version for r in prev_same_id) + 1) if prev_same_id else 1
            rec = ConsentRecord(
                consent_id=cid,
                consent_version=next_ver,
                tenant_id=tenant_id,
                org_id=org_id,
                service_code=service_code,
                task_purpose=task_purpose,
                approved_provider=approved_provider,
                data_categories=data_categories,
                max_classification=max_classification,
                allow_sample_values=allow_sample_values,
                status=ConsentStatus.ACTIVE,
                granted_by=granted_by,
                granted_at=utc_now(),
                expires_at=expires_at,
                policy_version_ref=policy_version_ref,
                terms_version=terms_version,
            )
            self._write_atomic(rec)
            self._records[(cid, next_ver)] = rec
            if self._audit is not None:
                self._audit.record(
                    event_type="CONSENT_GRANTED",
                    tenant_id=tenant_id,
                    service_code=service_code,
                    actor_ref=granted_by,
                    decision="ALLOW",
                    reason_code="CONSENT_GRANTED",
                    provider_id=approved_provider,
                    task_purpose=task_purpose.value,
                    consent_id=f"{cid}@v{next_ver}",
                )
            return rec

    def revoke_consent(
        self,
        consent_id: str,
        *,
        tenant_id: str,
        revoked_by: str,
        reason: str,
        revoke_scope: bool = True,
    ) -> ConsentRecord:
        """Append REVOKED version; when `revoke_scope=True`, revokes all active in same scope."""
        if not revoked_by.strip() or not reason.strip():
            raise ProcessingError(
                "revoked_by and reason must be non-empty for consent revocation.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        with self._lock:
            latest_map = self._latest_by_id()
            target = latest_map.get(consent_id)
            if target is None:
                raise DataError(
                    f"Consent '{consent_id}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                )
            if target.tenant_id != tenant_id:
                raise SecurityError(
                    "Cross-tenant consent revocation denied.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            revoked_primary = self._append_revoked(target, revoked_by=revoked_by, reason=reason)
            if revoke_scope:
                scope = _scope_key(target)
                for other in latest_map.values():
                    if (
                        other.consent_id != consent_id
                        and _scope_key(other) == scope
                        and other.status is ConsentStatus.ACTIVE
                    ):
                        self._append_revoked(other, revoked_by=revoked_by, reason=reason)
            return revoked_primary

    def get_history(self, consent_id: str, *, tenant_id: str) -> tuple[ConsentRecord, ...]:
        with self._lock:
            versions = [r for (rid, _v), r in self._records.items() if rid == consent_id]
            if versions and any(r.tenant_id != tenant_id for r in versions):
                raise SecurityError(
                    "Cross-tenant consent history access denied.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            versions.sort(key=lambda r: r.consent_version)
            return tuple(versions)

    def check_active_consent(
        self,
        *,
        tenant_id: str,
        service_code: str,
        task_purpose: AiTaskPurpose,
        provider_id: str,
        data_categories: frozenset[str],
        classification: DataClassification,
        requires_sample_values: bool = False,
        now_utc: datetime | None = None,
    ) -> tuple[ConsentRecord | None, str]:
        """Return `(active_consent, reason_code)` failing closed on corruption/missing/revoked."""
        now = now_utc or utc_now()
        with self._lock:
            if not self._storage_healthy:
                return None, "CONSENT_STORAGE_CORRUPTED"
            target_scope: ConsentScopeKey = (tenant_id, service_code, task_purpose, provider_id)
            scoped = [
                rec
                for rec in self._latest_by_id().values()
                if rec.tenant_id == tenant_id
                and rec.service_code == service_code
                and rec.task_purpose is task_purpose
            ]
            if not scoped:
                return None, "CONSENT_MISSING"

            matching = [r for r in scoped if _scope_key(r) == target_scope]
            if not matching:
                return None, "CONSENT_SCOPE_MISMATCH"

            saw_revoked = False
            saw_expired = False
            for rec in matching:
                if rec.status is ConsentStatus.REVOKED:
                    saw_revoked = True
                    continue
                if rec.status is ConsentStatus.EXPIRED or (
                    rec.expires_at is not None and now >= rec.expires_at
                ):
                    saw_expired = True
                    continue
                if not data_categories.issubset(rec.data_categories):
                    continue
                if (
                    DATA_CLASSIFICATION_RANK[classification]
                    > DATA_CLASSIFICATION_RANK[rec.max_classification]
                ):
                    continue
                if requires_sample_values and not rec.allow_sample_values:
                    continue
                return rec, "CONSENT_VALID"

            if saw_revoked:
                return None, "CONSENT_REVOKED"
            if saw_expired:
                return None, "CONSENT_EXPIRED"
            return None, "CONSENT_SCOPE_MISMATCH"
