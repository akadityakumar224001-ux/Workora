from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest

from workora_engine.application import (
    AuthenticatedPrincipal,
    AuthorizationDeniedError,
    BusinessStore,
    DeletionReason,
    DeletionTombstoneStatus,
    HoldReasonCategory,
    HoldStatus,
    IdentityProvisioner,
    IdentityService,
    IdentityVerificationError,
    InvalidStateTransitionError,
    OptimisticConcurrencyError,
    RetentionControlService,
    RetentionDataCategory,
    RetentionOperatorAccess,
    RetentionOperatorAction,
    RetentionPolicy,
    RetentionPolicyStatus,
    RetentionStartEvent,
    VerifiedIdentityClaims,
    canonical_scope,
    new_id,
    utc_now,
)


class _Verifier:
    def __init__(self) -> None:
        self.claims = {
            "owner": VerifiedIdentityClaims(
                issuer="https://id.example.test",
                subject="retention-owner",
                identity_verified=True,
                email_verified=True,
                email_address="owner@example.test",
            )
        }

    def verify(self, provider_response: object) -> VerifiedIdentityClaims:
        if not isinstance(provider_response, str) or provider_response not in self.claims:
            raise IdentityVerificationError
        return self.claims[provider_response]


class _EnrollmentPolicy:
    def allows_account_enrollment(self, claims: VerifiedIdentityClaims) -> bool:
        del claims
        return True

    def allows_organisation_creation(self, claims: VerifiedIdentityClaims) -> bool:
        del claims
        return True


class _Authorizer:
    def __init__(
        self,
        principal: AuthenticatedPrincipal,
        organisation,
        *,
        denied: frozenset[RetentionOperatorAction] = frozenset(),
        forged_org: str | None = None,
    ) -> None:
        self.principal = principal
        self.organisation = organisation
        self.denied = denied
        self.forged_org = forged_org

    def authorize(
        self,
        principal: AuthenticatedPrincipal,
        *,
        resource_id: str,
        action: RetentionOperatorAction,
    ) -> RetentionOperatorAccess:
        del resource_id
        if principal.user_id != self.principal.user_id or action in self.denied:
            raise AuthorizationDeniedError()
        org_id = self.forged_org or self.organisation.org_id
        from workora_engine.storage.tenant import TenantExecutionContext

        context = TenantExecutionContext(
            tenant_id=self.organisation.tenant_id,
            org_id=org_id,
            actor_id=principal.user_id,
            verified_by_auth_layer=True,
        )
        return RetentionOperatorAccess(
            org_id=org_id,
            actor_ref=principal.user_id,
            action=action,
            tenant_context=context,
        )


@pytest.fixture
def retention_environment(tmp_path: Path):
    root = tmp_path / "control"
    root.mkdir(mode=0o700)
    store = BusinessStore.create(root / "business.sqlite")
    identity = IdentityService(store, _Verifier())
    provisioner = IdentityProvisioner(store, identity, _EnrollmentPolicy())
    provisioner.provision_user("owner")
    organisation = provisioner.provision_organisation("owner", display_name="Retention Pilot")
    principal = identity.authenticate("owner", org_id=organisation.org_id)
    authorizer = _Authorizer(principal, organisation)
    service = RetentionControlService(store, authorizer)
    return store, organisation, principal, service, authorizer


def _create_request(store: BusinessStore, organisation) -> object:
    from workora_engine.application import (
        ProcessingPreference,
        RequestScopeVersion,
        RequestStatus,
        ServiceRequest,
    )

    request_id = new_id("req")
    scope_json, scope_sha = canonical_scope({"outcome": "synthetic retention target"})
    now = utc_now()
    scope = RequestScopeVersion(
        request_id=request_id,
        org_id=organisation.org_id,
        scope_version=1,
        configuration_version="retention-test-v1",
        scope_json=scope_json,
        scope_sha256=scope_sha,
        created_at=now,
    )
    request = ServiceRequest(
        request_id=request_id,
        org_id=organisation.org_id,
        requester_ref="synthetic-requester",
        service_code="DPC",
        status=RequestStatus.DRAFT,
        scope_version=1,
        configuration_version="retention-test-v1",
        processing_preference=ProcessingPreference.PRIVATE,
        processing_policy_version="retention-test-policy-v1",
        created_at=now,
        updated_at=now,
    )
    store.create_request(
        request,
        scope,
        idempotency_key=f"retention-request-{request_id}",
        correlation_id=new_id("cor"),
    )
    return request


def test_policy_creation_activation_supersession_and_unconfigured(retention_environment) -> None:
    store, organisation, principal, service, _authorizer = retention_environment

    unconfigured = service.create_policy(
        principal,
        data_category=RetentionDataCategory.REQUEST,
        retention_days=None,
        start_event=None,
        status=RetentionPolicyStatus.UNCONFIGURED,
        idempotency_key="synthetic-unconfigured-policy-key",
    )
    assert unconfigured.status is RetentionPolicyStatus.UNCONFIGURED
    with pytest.raises(InvalidStateTransitionError):
        service.activate_policy(principal, unconfigured.policy_id)

    first = service.create_policy(
        principal,
        data_category=RetentionDataCategory.REQUEST,
        retention_days=30,
        start_event=RetentionStartEvent.REQUEST_COMPLETED,
        idempotency_key="synthetic-first-retention-policy-key",
    )
    duplicate_first = service.create_policy(
        principal,
        data_category=RetentionDataCategory.REQUEST,
        retention_days=30,
        start_event=RetentionStartEvent.REQUEST_COMPLETED,
        idempotency_key="synthetic-first-retention-policy-key",
    )
    assert duplicate_first.policy_id == first.policy_id
    activated = service.activate_policy(principal, first.policy_id)
    assert activated.status is RetentionPolicyStatus.ACTIVE

    second = service.create_policy(
        principal,
        data_category=RetentionDataCategory.REQUEST,
        retention_days=60,
        start_event=RetentionStartEvent.REQUEST_COMPLETED,
        supersedes_policy_id=first.policy_id,
        idempotency_key="synthetic-second-retention-policy-key",
    )
    superseding = service.activate_policy(principal, second.policy_id)
    assert superseding.policy_version == 3
    assert store.get_retention_policy(organisation.org_id, first.policy_id).status is (
        RetentionPolicyStatus.SUPERSEDED
    )
    assert store.get_retention_policy(organisation.org_id, first.policy_id).policy_version == 2


def test_invalid_policy_values_and_activation_authorization(retention_environment) -> None:
    store, organisation, principal, service, authorizer = retention_environment
    del authorizer
    del service
    with pytest.raises(ValueError):
        RetentionPolicy(
            policy_id=new_id("retp"),
            org_id=organisation.org_id,
            policy_version=1,
            data_category=RetentionDataCategory.REQUEST,
            retention_days=None,
            start_event=RetentionStartEvent.REQUEST_COMPLETED,
            status=RetentionPolicyStatus.DRAFT,
            effective_at=None,
            idempotency_key_hash="0" * 64,
        )

    denied = _Authorizer(
        principal,
        organisation,
        denied=frozenset({RetentionOperatorAction.POLICY_ACTIVATE}),
    )
    with pytest.raises(AuthorizationDeniedError):
        RetentionControlService(store, denied).create_policy(
            principal,
            data_category=RetentionDataCategory.REQUEST,
            retention_days=30,
            start_event=RetentionStartEvent.REQUEST_COMPLETED,
            idempotency_key="synthetic-denied-policy-key",
        )


def test_tombstone_hold_block_release_and_duplicate(retention_environment) -> None:
    store, organisation, principal, service, _authorizer = retention_environment
    request = _create_request(store, organisation)

    tombstone = service.create_tombstone(
        principal,
        target_ref=request.request_id,
        data_category=RetentionDataCategory.REQUEST,
        deletion_reason=DeletionReason.CUSTOMER_REQUEST,
        idempotency_key="synthetic-tombstone-idempotency",
    )
    duplicate = service.create_tombstone(
        principal,
        target_ref=request.request_id,
        data_category=RetentionDataCategory.REQUEST,
        deletion_reason=DeletionReason.CUSTOMER_REQUEST,
        idempotency_key="synthetic-tombstone-idempotency",
    )
    assert duplicate.tombstone_id == tombstone.tombstone_id

    hold = service.create_hold(
        principal,
        target_refs=(request.request_id,),
        data_category=RetentionDataCategory.REQUEST,
        reason_category=HoldReasonCategory.LEGAL,
        idempotency_key="synthetic-hold-idempotency-key",
    )
    duplicate_hold = service.create_hold(
        principal,
        target_refs=(request.request_id,),
        data_category=RetentionDataCategory.REQUEST,
        reason_category=HoldReasonCategory.LEGAL,
        idempotency_key="synthetic-hold-idempotency-key",
    )
    assert duplicate_hold.hold_id == hold.hold_id
    assert hold.status is HoldStatus.ACTIVE
    with pytest.raises(InvalidStateTransitionError, match="active hold"):
        service.transition_tombstone(
            principal,
            tombstone.tombstone_id,
            DeletionTombstoneStatus.DELETING,
        )

    released = service.release_hold(principal, hold.hold_id)
    assert released.status is HoldStatus.RELEASED
    deleting = service.transition_tombstone(
        principal,
        tombstone.tombstone_id,
        DeletionTombstoneStatus.DELETING,
    )
    assert deleting.status is DeletionTombstoneStatus.DELETING
    partial = service.transition_tombstone(
        principal,
        tombstone.tombstone_id,
        DeletionTombstoneStatus.PARTIAL,
    )
    assert partial.status is DeletionTombstoneStatus.PARTIAL


def test_forged_target_cross_tenant_hold_and_unauthorized(retention_environment) -> None:
    store, organisation, principal, service, authorizer = retention_environment
    del authorizer
    with pytest.raises(AuthorizationDeniedError):
        RetentionControlService(
            store,
            _Authorizer(
                principal,
                organisation,
                denied=frozenset({RetentionOperatorAction.HOLD_CREATE}),
            ),
        ).create_hold(
            principal,
            target_refs=(new_id("req"),),
            data_category=RetentionDataCategory.REQUEST,
            reason_category=HoldReasonCategory.INCIDENT,
            idempotency_key="synthetic-denied-hold-key",
        )

    forged = new_id("req")
    with pytest.raises(Exception, match="target"):
        service.create_tombstone(
            principal,
            target_ref=forged,
            data_category=RetentionDataCategory.REQUEST,
            deletion_reason=DeletionReason.SECURITY,
            idempotency_key="synthetic-forged-target-key",
        )

    forged_org = _Authorizer(
        principal,
        organisation,
        forged_org=new_id("org"),
    )
    with pytest.raises(AuthorizationDeniedError):
        RetentionControlService(store, forged_org).create_tombstone(
            principal,
            target_ref=new_id("req"),
            data_category=RetentionDataCategory.REQUEST,
            deletion_reason=DeletionReason.POLICY,
            idempotency_key="synthetic-forged-org-key",
        )


def test_partial_backup_pending_retry_persistence_and_transaction_rollback(
    retention_environment,
    monkeypatch,
) -> None:
    store, organisation, principal, service, _authorizer = retention_environment
    request = _create_request(store, organisation)
    tombstone = service.create_tombstone(
        principal,
        target_ref=request.request_id,
        data_category=RetentionDataCategory.REQUEST,
        deletion_reason=DeletionReason.RETENTION_EXPIRY,
        idempotency_key="synthetic-backup-state-key",
    )
    deleting = service.transition_tombstone(
        principal,
        tombstone.tombstone_id,
        DeletionTombstoneStatus.DELETING,
    )
    backup_pending = service.transition_tombstone(
        principal,
        deleting.tombstone_id,
        DeletionTombstoneStatus.BACKUP_EXPIRY_PENDING,
        outstanding_backup_copies=2,
        backup_expiry_at=utc_now() + timedelta(days=30),
    )
    assert backup_pending.status is DeletionTombstoneStatus.BACKUP_EXPIRY_PENDING
    assert backup_pending.outstanding_backup_copies == 2

    reopened = BusinessStore.open(store.path)
    assert (
        reopened.get_deletion_tombstone(organisation.org_id, tombstone.tombstone_id).status
        is DeletionTombstoneStatus.BACKUP_EXPIRY_PENDING
    )

    original_append = reopened._append_event

    def fail_audit(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("synthetic retention audit failure")

    monkeypatch.setattr(reopened, "_append_event", fail_audit)
    retry = reopened.get_deletion_tombstone(organisation.org_id, tombstone.tombstone_id)
    with pytest.raises(RuntimeError, match="retention audit failure"):
        reopened.transition_deletion_tombstone(
            organisation.org_id,
            retry.tombstone_id,
            DeletionTombstoneStatus.COMPLETED,
            expected_version=retry.version,
            actor_ref=principal.user_id,
            correlation_id=new_id("cor"),
        )
    assert (
        reopened.get_deletion_tombstone(organisation.org_id, tombstone.tombstone_id).status
        is DeletionTombstoneStatus.BACKUP_EXPIRY_PENDING
    )
    monkeypatch.setattr(reopened, "_append_event", original_append)


def test_hold_and_tombstone_concurrency_and_audit(retention_environment) -> None:
    store, organisation, principal, service, _authorizer = retention_environment
    request = _create_request(store, organisation)
    tombstone = service.create_tombstone(
        principal,
        target_ref=request.request_id,
        data_category=RetentionDataCategory.REQUEST,
        deletion_reason=DeletionReason.POLICY,
        idempotency_key="synthetic-concurrent-tombstone",
    )

    def transition(_: int) -> str:
        try:
            store.transition_deletion_tombstone(
                organisation.org_id,
                tombstone.tombstone_id,
                DeletionTombstoneStatus.DELETING,
                expected_version=tombstone.version,
                actor_ref=principal.user_id,
                correlation_id=new_id("cor"),
            )
            return "updated"
        except (InvalidStateTransitionError, OptimisticConcurrencyError):
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(pool.map(transition, range(2)))
    assert outcomes.count("updated") == 1
    assert outcomes.count("conflict") == 1

    events = {str(row["event_type"]) for row in store.list_audit_events(organisation.org_id)}
    assert "DELETION_TOMBSTONE_CREATED" in events
    assert "DELETION_TOMBSTONE_TRANSITIONED" in events
