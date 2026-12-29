"""Hash-chained append-only privacy audit log with separate checkpoint anchor (P1.2 ADV-004/006).

Note: Hash chains + separate local checkpoints provide tamper *detection* (including
tail truncation). True tamper *prevention* requires external WORM/KMS-signed anchoring
outside the local OS security boundary.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Final

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import utc_now
from workora_engine.core.security import resolve_safe_path
from workora_engine.privacy.models import PrivacyAuditEvent, new_privacy_audit_id

_GENESIS_HASH: Final[str] = "0" * 64


def _compute_hash(payload: dict[str, object]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PrivacyAuditLog:
    """Thread-safe hash-chained privacy audit store with separate tail-truncation checkpoint."""

    def __init__(self, persist_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._events: list[PrivacyAuditEvent] = []
        self._last_hash: str = _GENESIS_HASH
        self._log_path: Path | None = None
        self._checkpoint_path: Path | None = None
        self._storage_healthy: bool = True
        self._corrupted_files: list[str] = []

        if persist_dir is not None:
            if persist_dir.exists() and persist_dir.is_symlink():
                raise SecurityError(
                    "Audit persist_dir must not be a symlink.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
            base = persist_dir / "registry" / "privacy_audit"
            base.mkdir(parents=True, exist_ok=True)
            os.chmod(base, 0o700)
            self._log_path = resolve_safe_path(base.resolve(), "privacy_audit.jsonl")

            cp_dir = persist_dir / "registry" / "privacy_audit_checkpoint"
            cp_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(cp_dir, 0o700)
            self._checkpoint_path = resolve_safe_path(cp_dir.resolve(), "audit_checkpoint.json")
            self._hydrate()

    @property
    def storage_healthy(self) -> bool:
        return self._storage_healthy

    @property
    def corrupted_files(self) -> tuple[str, ...]:
        return tuple(self._corrupted_files)

    def _hydrate(self) -> None:
        if self._log_path is None or not self._log_path.exists():
            return
        if self._log_path.is_symlink():
            self._storage_healthy = False
            self._corrupted_files.append(self._log_path.name)
            return
        try:
            for line in self._log_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                raw = json.loads(line)
                ev = PrivacyAuditEvent(
                    audit_id=str(raw["audit_id"]),
                    event_type=str(raw["event_type"]),
                    tenant_id=str(raw["tenant_id"]),
                    service_code=str(raw["service_code"]),
                    job_id=raw.get("job_id"),
                    correlation_id=str(raw["correlation_id"]),
                    actor_ref=str(raw["actor_ref"]),
                    decision=str(raw["decision"]),
                    reason_code=str(raw["reason_code"]),
                    provider_id=raw.get("provider_id"),
                    task_purpose=raw.get("task_purpose"),
                    policy_fingerprint=raw.get("policy_fingerprint"),
                    consent_id=raw.get("consent_id"),
                    payload_sha256=raw.get("payload_sha256"),
                    byte_count=int(raw.get("byte_count", 0)),
                    prev_hash=str(raw["prev_hash"]),
                    entry_hash=str(raw["entry_hash"]),
                    timestamp=datetime.fromisoformat(str(raw["timestamp"])),
                )
                self._events.append(ev)
                self._last_hash = ev.entry_hash
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, ValueError, TypeError):
            # Fail closed & preserve corrupted file untouched for investigation (ADV-004).
            self._storage_healthy = False
            self._corrupted_files.append(self._log_path.name)

    def _write_checkpoint_atomic(self) -> None:
        if self._checkpoint_path is None:
            return
        data = {
            "event_count": len(self._events),
            "head_hash": self._last_hash,
            "updated_at": utc_now().isoformat(),
        }
        payload = json.dumps(data, sort_keys=True).encode("utf-8")
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self._checkpoint_path.parent, prefix=".acp_", delete=False
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self._checkpoint_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def record(
        self,
        *,
        event_type: str,
        tenant_id: str,
        service_code: str,
        actor_ref: str,
        decision: str,
        reason_code: str,
        correlation_id: str = "",
        job_id: str | None = None,
        provider_id: str | None = None,
        task_purpose: str | None = None,
        policy_fingerprint: str | None = None,
        consent_id: str | None = None,
        payload_sha256: str | None = None,
        byte_count: int = 0,
    ) -> PrivacyAuditEvent:
        """Append a single tamper-evident metadata-only audit event & update checkpoint."""
        with self._lock:
            audit_id = new_privacy_audit_id()
            ts = utc_now()
            prev = self._last_hash
            core: dict[str, object] = {
                "audit_id": audit_id,
                "event_type": event_type,
                "tenant_id": tenant_id,
                "service_code": service_code,
                "job_id": job_id,
                "correlation_id": correlation_id,
                "actor_ref": actor_ref,
                "decision": decision,
                "reason_code": reason_code,
                "provider_id": provider_id,
                "task_purpose": task_purpose,
                "policy_fingerprint": policy_fingerprint,
                "consent_id": consent_id,
                "payload_sha256": payload_sha256,
                "byte_count": byte_count,
                "prev_hash": prev,
                "timestamp": ts.isoformat(),
            }
            entry_hash = _compute_hash(core)
            ev = PrivacyAuditEvent(
                audit_id=audit_id,
                event_type=event_type,
                tenant_id=tenant_id,
                service_code=service_code,
                job_id=job_id,
                correlation_id=correlation_id,
                actor_ref=actor_ref,
                decision=decision,
                reason_code=reason_code,
                provider_id=provider_id,
                task_purpose=task_purpose,
                policy_fingerprint=policy_fingerprint,
                consent_id=consent_id,
                payload_sha256=payload_sha256,
                byte_count=byte_count,
                prev_hash=prev,
                entry_hash=entry_hash,
                timestamp=ts,
            )
            if self._log_path is not None and self._storage_healthy:
                line = json.dumps(ev.to_dict(), sort_keys=True, ensure_ascii=True) + "\n"
                fd = os.open(
                    str(self._log_path),
                    os.O_APPEND | os.O_CREAT | os.O_WRONLY,
                    0o600,
                )
                try:
                    os.write(fd, line.encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
            self._events.append(ev)
            self._last_hash = entry_hash
            if self._storage_healthy:
                self._write_checkpoint_atomic()
            return ev

    def list_events(self, *, tenant_id: str | None = None) -> tuple[PrivacyAuditEvent, ...]:
        with self._lock:
            if tenant_id is None:
                return tuple(self._events)
            return tuple(e for e in self._events if e.tenant_id == tenant_id)

    def verify_chain(self) -> tuple[bool, str]:
        """Verify hash-chain integrity AND separate checkpoint to detect tail truncation."""
        with self._lock:
            if not self._storage_healthy:
                return False, "Audit storage corrupted or unreadable during hydration."
            expected_prev = _GENESIS_HASH
            for idx, ev in enumerate(self._events):
                if ev.prev_hash != expected_prev:
                    return False, f"Chain break at index {idx}: prev_hash mismatch."
                core: dict[str, object] = {
                    "audit_id": ev.audit_id,
                    "event_type": ev.event_type,
                    "tenant_id": ev.tenant_id,
                    "service_code": ev.service_code,
                    "job_id": ev.job_id,
                    "correlation_id": ev.correlation_id,
                    "actor_ref": ev.actor_ref,
                    "decision": ev.decision,
                    "reason_code": ev.reason_code,
                    "provider_id": ev.provider_id,
                    "task_purpose": ev.task_purpose,
                    "policy_fingerprint": ev.policy_fingerprint,
                    "consent_id": ev.consent_id,
                    "payload_sha256": ev.payload_sha256,
                    "byte_count": ev.byte_count,
                    "prev_hash": ev.prev_hash,
                    "timestamp": ev.timestamp.isoformat(),
                }
                if _compute_hash(core) != ev.entry_hash:
                    return False, f"Tampered audit entry at index {idx}."
                expected_prev = ev.entry_hash

            # Check separate tail-truncation checkpoint anchor (ADV-006 / P1.3).
            if self._checkpoint_path is not None:
                if not self._checkpoint_path.exists():
                    if self._events:
                        return False, "Audit checkpoint missing for non-empty audit log."
                    return True, "OK"
                try:
                    cp = json.loads(self._checkpoint_path.read_text(encoding="utf-8"))
                    cp_count = int(cp["event_count"])
                    cp_head = str(cp["head_hash"])
                except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError):
                    return False, "Audit checkpoint corrupted or unreadable."
                if len(self._events) != cp_count or self._last_hash != cp_head:
                    return (
                        False,
                        f"Tail truncation or rollback detected: log has {len(self._events)} "
                        f"events, checkpoint expects {cp_count}.",
                    )
            return True, "OK"
