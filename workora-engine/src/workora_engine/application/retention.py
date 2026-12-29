"""Synthetic-only P1.9.7 retention, tombstone and hold control adapter."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from workora_engine.application.domain import (
    DataHold,
    DeletionReason,
    DeletionTombstone,
    DeletionTombstoneStatus,
    HoldReasonCategory,
    HoldStatus,
    RetentionDataCategory,
    RetentionPolicy,
    RetentionPolicyStatus,
    RetentionStartEvent,
    new_id,
    utc_now,
)
from workora_engine.application.identity import (
    AuthenticatedPrincipal,
    AuthorizationDeniedError,
)
from workora_engine.application.persistence import BusinessStore
from workora_engine.storage.tenant import TenantExecutionContext, require_verified_tenant_context


class RetentionOperatorAction(StrEnum):
    POLICY_ACTIVATE = "POLICY_ACTIVATE"
    POLICY_RETIRE = "POLICY_RETIRE"
    TOMBSTONE_CREATE = "TOMBSTONE_CREATE"
    TOMBSTONE_TRANSITION = "TOMBSTONE_TRANSITION"
    HOLD_CREATE = "HOLD_CREATE"
    HOLD_RELEASE = "HOLD_RELEASE"


@dataclass(frozen=True, slots=True)
class RetentionOperatorAccess:
    org_id: str
    actor_ref: str
    action: RetentionOperatorAction
    tenant_context: TenantExecutionContext


class RetentionOperatorAuthorizer(Protocol):
    def authorize(
        self,
        principal: AuthenticatedPrincipal,
        *,
        resource_id: str,
        action: RetentionOperatorAction,
    ) -> RetentionOperatorAccess: ...


class RetentionControlService:
    """Synthetic control-plane service; no route, CLI or production authorizer is wired."""

    def __init__(
        self,
        store: BusinessStore,
        authorizer: RetentionOperatorAuthorizer,
    ) -> None:
        self._store = store
        self._authorizer = authorizer

    def create_policy(
        self,
        principal: AuthenticatedPrincipal,
        *,
        data_category: RetentionDataCategory,
        retention_days: int | None,
        start_event: RetentionStartEvent | None,
        status: RetentionPolicyStatus = RetentionPolicyStatus.DRAFT,
        supersedes_policy_id: str | None = None,
        idempotency_key: str,
    ) -> RetentionPolicy:
        access = self._authorize(
            principal,
            f"{data_category.value}:CREATE",
            RetentionOperatorAction.POLICY_ACTIVATE,
        )
        policy_id = new_id("retp")
        now = utc_now()
        with self._store.connection() as connection:
            row = connection.execute(
                """SELECT COALESCE(MAX(policy_version), 0)
                   FROM retention_policies
                   WHERE org_id = ? AND data_category = ?""",
                (access.org_id, data_category.value),
            ).fetchone()
            policy_version = int(row[0]) + 1
        policy = RetentionPolicy(
            policy_id=policy_id,
            org_id=access.org_id,
            policy_version=policy_version,
            data_category=data_category,
            retention_days=retention_days,
            start_event=start_event,
            status=status,
            effective_at=None,
            idempotency_key_hash=hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest(),
            supersedes_policy_id=supersedes_policy_id,
            audit_ref=None,
            created_at=now,
            updated_at=now,
        )
        return self._store.create_retention_policy(
            policy,
            actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
            idempotency_key=idempotency_key,
        )

    def activate_policy(
        self,
        principal: AuthenticatedPrincipal,
        policy_id: str,
        *,
        effective_at: datetime | None = None,
    ) -> RetentionPolicy:
        access = self._authorize(
            principal,
            policy_id,
            RetentionOperatorAction.POLICY_ACTIVATE,
        )
        current = self._store.get_retention_policy(access.org_id, policy_id)
        return self._store.activate_retention_policy(
            access.org_id,
            policy_id,
            effective_at=effective_at or utc_now(),
            expected_version=current.version,
            actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
        )

    def retire_policy(
        self,
        principal: AuthenticatedPrincipal,
        policy_id: str,
    ) -> RetentionPolicy:
        access = self._authorize(
            principal,
            policy_id,
            RetentionOperatorAction.POLICY_RETIRE,
        )
        current = self._store.get_retention_policy(access.org_id, policy_id)
        return self._store.retire_retention_policy(
            access.org_id,
            policy_id,
            expected_version=current.version,
            actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
        )

    def create_tombstone(
        self,
        principal: AuthenticatedPrincipal,
        *,
        target_ref: str,
        data_category: RetentionDataCategory,
        deletion_reason: DeletionReason,
        idempotency_key: str,
    ) -> DeletionTombstone:
        access = self._authorize(
            principal,
            target_ref,
            RetentionOperatorAction.TOMBSTONE_CREATE,
        )
        now = utc_now()
        tombstone = DeletionTombstone(
            tombstone_id=new_id("tomb"),
            org_id=access.org_id,
            target_ref=target_ref,
            data_category=data_category,
            deletion_reason=deletion_reason,
            status=DeletionTombstoneStatus.PENDING,
            authorizing_actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
            idempotency_key_hash=hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest(),
            outstanding_backup_copies=0,
            created_at=now,
            updated_at=now,
        )
        return self._store.create_deletion_tombstone(
            tombstone,
            actor_ref=access.actor_ref,
            correlation_id=tombstone.correlation_id,
            idempotency_key=idempotency_key,
        )

    def transition_tombstone(
        self,
        principal: AuthenticatedPrincipal,
        tombstone_id: str,
        target: DeletionTombstoneStatus,
        *,
        outstanding_backup_copies: int | None = None,
        backup_expiry_at: datetime | None = None,
    ) -> DeletionTombstone:
        access = self._authorize(
            principal,
            tombstone_id,
            RetentionOperatorAction.TOMBSTONE_TRANSITION,
        )
        current = self._store.get_deletion_tombstone(access.org_id, tombstone_id)
        return self._store.transition_deletion_tombstone(
            access.org_id,
            tombstone_id,
            target,
            expected_version=current.version,
            actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
            outstanding_backup_copies=outstanding_backup_copies,
            backup_expiry_at=backup_expiry_at,
        )

    def create_hold(
        self,
        principal: AuthenticatedPrincipal,
        *,
        target_refs: tuple[str, ...],
        data_category: RetentionDataCategory,
        reason_category: HoldReasonCategory,
        idempotency_key: str,
    ) -> DataHold:
        access = self._authorize(
            principal,
            ",".join(target_refs),
            RetentionOperatorAction.HOLD_CREATE,
        )
        now = utc_now()
        hold = DataHold(
            hold_id=new_id("hold"),
            org_id=access.org_id,
            target_refs=target_refs,
            data_category=data_category,
            reason_category=reason_category,
            status=HoldStatus.ACTIVE,
            authorizing_actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
            idempotency_key_hash=hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest(),
            created_at=now,
            updated_at=now,
        )
        return self._store.create_data_hold(
            hold,
            actor_ref=access.actor_ref,
            correlation_id=hold.correlation_id,
            idempotency_key=idempotency_key,
        )

    def release_hold(
        self,
        principal: AuthenticatedPrincipal,
        hold_id: str,
    ) -> DataHold:
        access = self._authorize(
            principal,
            hold_id,
            RetentionOperatorAction.HOLD_RELEASE,
        )
        current = self._store.get_data_hold(access.org_id, hold_id)
        return self._store.release_data_hold(
            access.org_id,
            hold_id,
            expected_version=current.version,
            actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
        )

    def _authorize(
        self,
        principal: AuthenticatedPrincipal,
        resource_id: str,
        action: RetentionOperatorAction,
    ) -> RetentionOperatorAccess:
        if not isinstance(principal, AuthenticatedPrincipal):
            raise AuthorizationDeniedError()
        access = self._authorizer.authorize(
            principal,
            resource_id=resource_id,
            action=action,
        )
        if not isinstance(access, RetentionOperatorAccess):
            raise AuthorizationDeniedError()
        context = require_verified_tenant_context(access.tenant_context)
        if (
            access.action is not action
            or access.actor_ref != principal.user_id
            or access.org_id != principal.org_id
            or context.actor_id != access.actor_ref
            or context.org_id != access.org_id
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
