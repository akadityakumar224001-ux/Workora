"""Server-side RBAC, tenant-isolation guards, and hash-chained append-only audit log (DEX-7)."""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime
from typing import Protocol

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import utc_now
from workora_engine.services.document_extraction.dex7_models import (
    ROLE_PERMISSIONS,
    AuditAction,
    AuditEventRecord,
    AuthenticatedReviewer,
    ReviewPermission,
    ReviewRole,
)

_GENESIS_HASH = "0" * 64


class IdentityProvider(Protocol):
    """Host-platform identity resolution protocol (no parallel auth system in DEX-7)."""

    def resolve_reviewer(self, auth_token: str) -> AuthenticatedReviewer: ...


def require_permission(
    reviewer: AuthenticatedReviewer,
    permission: ReviewPermission,
    *,
    case_tenant_id: str | None = None,
    assigned_reviewer: str | None = None,
    require_assignment_for_reviewer: bool = False,
) -> None:
    """Enforce verified identity, tenant isolation (IDOR guard), role RBAC, and assignment."""
    if not isinstance(reviewer, AuthenticatedReviewer) or not reviewer.verified_by_auth_layer:
        raise SecurityError(
            "Action requires a server-verified AuthenticatedReviewer.",
            code=ErrorCode.ACCESS_VIOLATION,
        )
    if (
        case_tenant_id is not None
        and reviewer.role is not ReviewRole.ADMINISTRATOR
        and reviewer.tenant_id != case_tenant_id
    ):
        raise SecurityError(
            "Cross-customer access denied.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="You do not have access to this review case.",
        )

    perms = ROLE_PERMISSIONS[reviewer.role]
    if permission not in perms:
        raise SecurityError(
            f"Role '{reviewer.role.value}' lacks permission '{permission.value}'.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="You do not have permission to perform this review action.",
        )

    if (
        require_assignment_for_reviewer
        and ReviewPermission.VIEW_ALL not in perms
        and assigned_reviewer != reviewer.actor_id
    ):
        raise SecurityError(
            "REVIEWER may only act on cases assigned to them.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="This case is not assigned to you.",
        )


def _compute_entry_hash(
    *,
    audit_event_id: str,
    actor_id: str,
    tenant_id: str,
    action: AuditAction,
    entity_type: str,
    entity_id: str,
    previous_state_ref: str | None,
    new_state_ref: str | None,
    reason: str,
    related_id: str | None,
    correlation_id: str,
    prev_hash: str,
    timestamp_iso: str,
) -> str:
    payload = {
        "audit_event_id": audit_event_id,
        "actor_id": actor_id,
        "tenant_id": tenant_id,
        "action": action.value,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "previous_state_ref": previous_state_ref,
        "new_state_ref": new_state_ref,
        "reason": reason,
        "related_id": related_id,
        "correlation_id": correlation_id,
        "prev_hash": prev_hash,
        "timestamp": timestamp_iso,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class AppendOnlyAuditLog:
    """Thread-safe, SHA-256 hash-chained append-only audit log (no update/delete API)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._events: list[AuditEventRecord] = []
        self._seq = 0

    def append(
        self,
        *,
        actor_id: str,
        tenant_id: str,
        action: AuditAction,
        entity_type: str,
        entity_id: str,
        reason: str,
        correlation_id: str,
        previous_state_ref: str | None = None,
        new_state_ref: str | None = None,
        related_id: str | None = None,
        job_id: str | None = None,
        document_id: str | None = None,
        case_id: str | None = None,
    ) -> AuditEventRecord:
        with self._lock:
            self._seq += 1
            prev_hash = self._events[-1].entry_hash if self._events else _GENESIS_HASH
            ts = utc_now()
            event_id = f"aud_{self._seq:08d}_{hashlib.sha256(f'{prev_hash}:{self._seq}'.encode()).hexdigest()[:12]}"  # noqa: E501
            entry_hash = _compute_entry_hash(
                audit_event_id=event_id,
                actor_id=actor_id,
                tenant_id=tenant_id,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                previous_state_ref=previous_state_ref,
                new_state_ref=new_state_ref,
                reason=reason,
                related_id=related_id,
                correlation_id=correlation_id,
                prev_hash=prev_hash,
                timestamp_iso=ts.isoformat(),
            )
            ev = AuditEventRecord(
                audit_event_id=event_id,
                actor_id=actor_id,
                tenant_id=tenant_id,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                previous_state_ref=previous_state_ref,
                new_state_ref=new_state_ref,
                reason=reason,
                related_id=related_id,
                correlation_id=correlation_id,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                job_id=job_id,
                document_id=document_id,
                case_id=case_id,
                timestamp=ts,
            )
            self._events.append(ev)
            return ev

    def checkpoint_index(self) -> int:
        """Internal transactional checkpoint index used solely for rollback on write failure."""
        with self._lock:
            return len(self._events)

    def rollback_to(self, index: int) -> None:
        """Rollback uncommitted tail entries from a failed atomic operation."""
        with self._lock:
            if 0 <= index <= len(self._events):
                del self._events[index:]
                self._seq = index

    def verify_integrity(self) -> bool:
        """Verify complete SHA-256 chain integrity from genesis event."""
        with self._lock:
            prev = _GENESIS_HASH
            for ev in self._events:
                if ev.prev_hash != prev:
                    return False
                expected = _compute_entry_hash(
                    audit_event_id=ev.audit_event_id,
                    actor_id=ev.actor_id,
                    tenant_id=ev.tenant_id,
                    action=ev.action,
                    entity_type=ev.entity_type,
                    entity_id=ev.entity_id,
                    previous_state_ref=ev.previous_state_ref,
                    new_state_ref=ev.new_state_ref,
                    reason=ev.reason,
                    related_id=ev.related_id,
                    correlation_id=ev.correlation_id,
                    prev_hash=ev.prev_hash,
                    timestamp_iso=ev.timestamp.isoformat(),
                )
                if ev.entry_hash != expected:
                    return False
                prev = ev.entry_hash
            return True

    def query(
        self,
        *,
        tenant_id: str | None = None,
        document_id: str | None = None,
        job_id: str | None = None,
        case_id: str | None = None,
        actor_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[AuditEventRecord, ...]:
        with self._lock:
            out: list[AuditEventRecord] = []
            for ev in self._events:
                if tenant_id is not None and ev.tenant_id != tenant_id:
                    continue
                if document_id is not None and ev.document_id != document_id:
                    continue
                if job_id is not None and ev.job_id != job_id:
                    continue
                if case_id is not None and ev.case_id != case_id:
                    continue
                if actor_id is not None and ev.actor_id != actor_id:
                    continue
                if since is not None and ev.timestamp < since:
                    continue
                if until is not None and ev.timestamp > until:
                    continue
                out.append(ev)
            return tuple(out)
