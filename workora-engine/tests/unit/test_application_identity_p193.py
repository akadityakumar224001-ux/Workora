from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from workora_engine.application import (
    AuthenticatedPrincipal,
    AuthenticationDeniedError,
    AuthorizationDeniedError,
    BusinessStore,
    IdentityProvisioner,
    IdentityService,
    IdentityVerificationError,
    MembershipCapability,
    MembershipRole,
    MembershipService,
    MembershipStatus,
    OperatorCapability,
    OperatorGrantReason,
    OptimisticConcurrencyError,
    VerifiedIdentityClaims,
    initialize_database,
    new_id,
    utc_now,
)
from workora_engine.application.migrations import MIGRATIONS
from workora_engine.application.persistence import _utc_text


class FakeIdentityVerifier:
    def __init__(self) -> None:
        self.assertions: dict[str, VerifiedIdentityClaims] = {}

    def verify(self, provider_response: object) -> VerifiedIdentityClaims:
        if not isinstance(provider_response, str) or provider_response not in self.assertions:
            raise IdentityVerificationError
        return self.assertions[provider_response]


class TestEnrollmentPolicy:
    def allows_account_enrollment(self, claims: VerifiedIdentityClaims) -> bool:
        del claims
        return True

    def allows_organisation_creation(self, claims: VerifiedIdentityClaims) -> bool:
        del claims
        return True


@dataclass
class IdentityEnvironment:
    store: BusinessStore
    verifier: FakeIdentityVerifier
    identity: IdentityService
    provisioner: IdentityProvisioner
    memberships: MembershipService
    owner_user_id: str
    org_id: str
    owner_principal: AuthenticatedPrincipal
    claims: dict[str, VerifiedIdentityClaims] = field(default_factory=dict)

    def add_assertion(
        self,
        token: str,
        subject: str,
        *,
        email: str = "owner@example.test",
        identity_verified: bool = True,
        email_verified: bool = True,
    ) -> None:
        claims = VerifiedIdentityClaims(
            issuer="https://id.example.test",
            subject=subject,
            identity_verified=identity_verified,
            email_verified=email_verified,
            email_address=email,
        )
        self.claims[token] = claims
        self.verifier.assertions[token] = claims


@pytest.fixture
def identity_environment(tmp_path: Path) -> IdentityEnvironment:
    root = tmp_path / "control"
    root.mkdir(mode=0o700)
    store = BusinessStore.create(root / "business.sqlite")
    verifier = FakeIdentityVerifier()
    identity = IdentityService(store, verifier)
    provisioner = IdentityProvisioner(store, identity, TestEnrollmentPolicy())
    memberships = MembershipService(store, identity)
    claims = VerifiedIdentityClaims(
        issuer="https://id.example.test",
        subject="provider-subject-owner",
        identity_verified=True,
        email_verified=True,
        email_address="owner@example.test",
    )
    verifier.assertions["owner"] = claims
    owner = provisioner.provision_user("owner")
    organisation = provisioner.provision_organisation("owner", display_name="Pilot")
    env = IdentityEnvironment(
        store=store,
        verifier=verifier,
        identity=identity,
        provisioner=provisioner,
        memberships=memberships,
        owner_user_id=owner.user_id,
        org_id=organisation.org_id,
        owner_principal=identity.authenticate("owner", org_id=organisation.org_id),
    )
    return env


def _new_member(
    env: IdentityEnvironment,
    token: str,
    subject: str,
    *,
    email: str = "member@example.test",
    role: MembershipRole = MembershipRole.MEMBER,
) -> tuple[str, str]:
    env.add_assertion(token, subject, email=email)
    user = env.provisioner.provision_user(token)
    membership = env.memberships.create_membership(
        env.owner_principal, user_id=user.user_id, role=role
    )
    return user.user_id, membership.membership_id


def _insert_operator_grant(store: BusinessStore, *, operator_user_id: str, org_id: str) -> str:
    grant_id = new_id("grt")
    created_at = _utc_text(utc_now())
    with store.transaction() as connection:
        connection.execute(
            """INSERT INTO operator_access_grants (
                grant_id, operator_user_id, org_id, capability, status, granted_by_ref,
                reason, created_at, revoked_by_ref, revoked_at, version
            ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?, NULL, NULL, 0)""",
            (
                grant_id,
                operator_user_id,
                org_id,
                OperatorCapability.SUSPEND_MEMBERSHIP.value,
                "approved-provisioning-authority",
                OperatorGrantReason.SECURITY_INCIDENT.value,
                created_at,
            ),
        )
    return grant_id


def _audit_events(store: BusinessStore) -> list[tuple[str, str, str, str]]:
    with store.connection() as connection:
        rows = connection.execute(
            """SELECT event_type, actor_ref, entity_ref, outcome
               FROM audit_events ORDER BY created_at, audit_id"""
        ).fetchall()
    return [
        (str(row["event_type"]), str(row["actor_ref"]), str(row["entity_ref"]), str(row["outcome"]))
        for row in rows
    ]


def test_subject_identity_is_distinct_from_email_and_email_is_not_persisted(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    env.add_assertion("same-email-other-subject", "different-provider-subject")
    second_user = env.provisioner.provision_user("same-email-other-subject")
    env.add_assertion("duplicate-owner-subject", "provider-subject-owner")
    with pytest.raises(AuthenticationDeniedError):
        env.provisioner.provision_user("duplicate-owner-subject")

    with env.store.connection() as connection:
        identities = connection.execute(
            """SELECT issuer, subject, user_id, email_verified
               FROM external_identities ORDER BY subject"""
        ).fetchall()
        columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(external_identities)").fetchall()
        }
    assert env.owner_user_id != second_user.user_id
    assert len(identities) == 2
    assert {str(row["user_id"]) for row in identities} == {
        env.owner_user_id,
        second_user.user_id,
    }
    assert "email" not in columns and "email_address" not in columns
    assert b"owner@example.test" not in env.store.path.read_bytes()


def test_external_subject_uniqueness_and_membership_foreign_keys(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    with (
        pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"),
        env.store.transaction() as connection,
    ):
        connection.execute(
            """INSERT INTO external_identities (
                identity_id, user_id, issuer, subject, email_verified, status, created_at,
                revoked_by_ref, revoked_at, version
            ) VALUES (?, ?, ?, ?, 1, 'ACTIVE', ?, NULL, NULL, 0)""",
            (
                new_id("idn"),
                env.owner_user_id,
                "https://id.example.test",
                "provider-subject-owner",
                _utc_text(utc_now()),
            ),
        )
    with (
        pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"),
        env.store.transaction() as connection,
    ):
        connection.execute(
            """INSERT INTO organisation_memberships (
                membership_id, org_id, user_id, role, status, can_approve_quotes,
                granted_by_ref, created_at, updated_at, revoked_by_ref, revoked_at, version
            ) VALUES (?, ?, ?, 'MEMBER', 'ACTIVE', 0, ?, ?, ?, NULL, NULL, 0)""",
            (
                new_id("mem"),
                env.org_id,
                new_id("usr"),
                env.owner_user_id,
                _utc_text(utc_now()),
                _utc_text(utc_now()),
            ),
        )


def test_authenticated_principal_cannot_be_manufactured_from_supplied_ids() -> None:
    with pytest.raises(AuthenticationDeniedError):
        AuthenticatedPrincipal(
            identity_id=new_id("idn"),
            user_id=new_id("usr"),
            org_id=new_id("org"),
            membership_id=new_id("mem"),
            _seal=object(),
        )


def test_unverified_and_unlinked_assertions_fail_closed_and_are_audited(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    env.add_assertion("unlinked-same-email", "unlinked-subject", email="owner@example.test")
    with pytest.raises(AuthenticationDeniedError):
        env.identity.authenticate("unlinked-same-email", org_id=env.org_id)

    env.add_assertion(
        "unverified-assertion",
        "unverified-subject",
        identity_verified=False,
        email_verified=True,
    )
    with pytest.raises(AuthenticationDeniedError):
        env.identity.authenticate("unverified-assertion", org_id=env.org_id)
    env.add_assertion(
        "unverified-email",
        "unverified-email-subject",
        email_verified=False,
    )
    with pytest.raises(AuthenticationDeniedError):
        env.provisioner.provision_user("unverified-email")

    assert sum(event[0] == "USER_CREATED" for event in _audit_events(env.store)) == 1
    assert ("AUTHORIZATION_DENIED", "anonymous", "identity_boundary", "REJECTED") in _audit_events(
        env.store
    )
    assert "unlinked-subject" not in str(_audit_events(env.store))
    assert "owner@example.test" not in str(_audit_events(env.store))


def test_capabilities_are_revalidated_and_member_quote_approval_is_explicit(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    user_id, membership_id = _new_member(env, "member", "provider-subject-member")
    principal = env.identity.authenticate("member", org_id=env.org_id)

    with pytest.raises(AuthorizationDeniedError):
        env.memberships.authorize(principal, MembershipCapability.APPROVE_QUOTES)

    enabled = env.memberships.set_quote_approval(
        env.owner_principal,
        membership_id=membership_id,
        enabled=True,
        expected_version=0,
    )
    assert enabled.can_approve_quotes
    with pytest.raises(OptimisticConcurrencyError):
        env.memberships.set_quote_approval(
            env.owner_principal,
            membership_id=membership_id,
            enabled=False,
            expected_version=0,
        )
    access = env.memberships.authorize(principal, MembershipCapability.APPROVE_QUOTES)
    context = access.tenant_context_for(MembershipCapability.APPROVE_QUOTES)
    assert context.tenant_id.startswith("tenant_")
    assert context.org_id == env.org_id
    assert context.actor_id == user_id
    with pytest.raises(AuthorizationDeniedError):
        access.tenant_context_for(MembershipCapability.VIEW_ORGANISATION)

    env.memberships.suspend_membership(
        env.owner_principal, membership_id=membership_id, expected_version=1
    )
    with pytest.raises(AuthorizationDeniedError):
        env.memberships.authorize(principal, MembershipCapability.VIEW_ORGANISATION)
    reactivated = env.memberships.reactivate_membership(
        env.owner_principal, membership_id=membership_id, expected_version=2
    )
    assert reactivated.status is MembershipStatus.ACTIVE
    revoked = env.memberships.revoke_membership(
        env.owner_principal, membership_id=membership_id, expected_version=3
    )
    assert revoked.status is MembershipStatus.REVOKED
    with pytest.raises(AuthenticationDeniedError):
        env.identity.authenticate("member", org_id=env.org_id)


def test_admin_scope_and_cross_organisation_membership_ids_are_limited(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    _ = _new_member(env, "admin", "provider-subject-admin", role=MembershipRole.ADMIN)
    _, member_membership_id = _new_member(env, "member", "provider-subject-member")
    admin = env.identity.authenticate("admin", org_id=env.org_id)

    listed = env.memberships.list_memberships(admin)
    assert [item.membership_id for item in listed] == [member_membership_id]
    with env.store.connection() as connection:
        owner_membership_id = connection.execute(
            """SELECT membership_id FROM organisation_memberships
               WHERE org_id = ? AND user_id = ?""",
            (env.org_id, env.owner_user_id),
        ).fetchone()["membership_id"]
    with pytest.raises(AuthorizationDeniedError):
        env.memberships.change_role(
            admin,
            membership_id=owner_membership_id,
            role=MembershipRole.OWNER,
            expected_version=0,
        )
    with pytest.raises(AuthorizationDeniedError):
        env.memberships.create_membership(
            admin, user_id=env.owner_user_id, role=MembershipRole.ADMIN
        )

    other_org = env.provisioner.provision_organisation("owner", display_name="Other")
    other_owner = env.identity.authenticate("owner", org_id=other_org.org_id)
    env.add_assertion("other-member", "provider-subject-other-member")
    other_user = env.provisioner.provision_user("other-member")
    other_membership = env.memberships.create_membership(
        other_owner, user_id=other_user.user_id, role=MembershipRole.MEMBER
    )
    with pytest.raises(AuthorizationDeniedError):
        env.memberships.suspend_membership(
            env.owner_principal,
            membership_id=other_membership.membership_id,
            expected_version=0,
        )
    with pytest.raises(AuthenticationDeniedError):
        env.identity.authenticate("member", org_id=other_org.org_id)

    with env.store.connection() as connection:
        status = connection.execute(
            "SELECT status FROM organisation_memberships WHERE membership_id = ?",
            (other_membership.membership_id,),
        ).fetchone()["status"]
    assert status == MembershipStatus.ACTIVE.value


def test_last_active_owner_cannot_be_removed_even_by_direct_database_update(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    env.add_assertion("second-owner", "provider-subject-second-owner")
    second_owner = env.provisioner.provision_user("second-owner")
    second_membership = env.memberships.create_membership(
        env.owner_principal, user_id=second_owner.user_id, role=MembershipRole.OWNER
    )
    second_principal = env.identity.authenticate("second-owner", org_id=env.org_id)
    with env.store.connection() as connection:
        first_membership_id = connection.execute(
            """SELECT membership_id FROM organisation_memberships
               WHERE org_id = ? AND user_id = ?""",
            (env.org_id, env.owner_user_id),
        ).fetchone()["membership_id"]

    env.memberships.change_role(
        second_principal,
        membership_id=first_membership_id,
        role=MembershipRole.ADMIN,
        expected_version=0,
    )
    with (
        pytest.raises(sqlite3.IntegrityError, match="invalid or immutable membership update"),
        env.store.transaction() as connection,
    ):
        connection.execute(
            """UPDATE organisation_memberships
               SET role = 'ADMIN', version = version + 1,
                   updated_at = ?
               WHERE membership_id = ? AND version = 0""",
            (_utc_text(utc_now()), second_membership.membership_id),
        )
    with env.store.connection() as connection:
        active_owners = connection.execute(
            """SELECT count(*) FROM organisation_memberships
               WHERE org_id = ? AND role = 'OWNER' AND status = 'ACTIVE'""",
            (env.org_id,),
        ).fetchone()[0]
    assert active_owners == 1


def test_identity_link_requires_two_verified_assertions_and_revokes_locally(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    env.add_assertion(
        "additional-identity",
        "provider-subject-linked",
        email="owner@example.test",
    )
    linked = env.provisioner.link_identity("owner", "additional-identity", org_id=env.org_id)
    assert linked.user_id == env.owner_user_id

    env.memberships.revoke_own_identity(env.owner_principal, expected_version=0)
    with pytest.raises(AuthenticationDeniedError):
        env.identity.authenticate("owner", org_id=env.org_id)
    replacement_principal = env.identity.authenticate("additional-identity", org_id=env.org_id)
    assert replacement_principal.user_id == env.owner_user_id

    with pytest.raises(AuthorizationDeniedError):
        env.memberships.revoke_own_identity(replacement_principal, expected_version=0)
    assert env.identity.authenticate("additional-identity", org_id=env.org_id).user_id == (
        env.owner_user_id
    )


def test_suspended_users_and_organisations_cannot_authenticate(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    with env.store.transaction() as connection:
        connection.execute(
            """UPDATE organisations
               SET status = 'SUSPENDED', updated_at = ?, version = version + 1
               WHERE org_id = ? AND version = 0""",
            (_utc_text(utc_now()), env.org_id),
        )
    with pytest.raises(AuthenticationDeniedError):
        env.identity.authenticate("owner", org_id=env.org_id)


def test_suspended_account_is_rejected_on_each_authorization(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    principal = env.owner_principal
    with env.store.transaction() as connection:
        connection.execute(
            """UPDATE users SET status = 'SUSPENDED', updated_at = ?, version = version + 1
               WHERE user_id = ? AND version = 0""",
            (_utc_text(utc_now()), env.owner_user_id),
        )
    with pytest.raises(AuthorizationDeniedError):
        env.memberships.authorize(principal, MembershipCapability.VIEW_ORGANISATION)
    with pytest.raises(AuthenticationDeniedError):
        env.identity.authenticate("owner", org_id=env.org_id)


def test_operator_suspension_requires_explicit_scoped_grant_and_is_audited(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    _, target_membership_id = _new_member(env, "target", "provider-subject-target")
    env.add_assertion("operator", "provider-subject-operator")
    operator = env.provisioner.provision_user("operator")

    with pytest.raises(AuthorizationDeniedError):
        env.memberships.suspend_membership_as_operator(
            "operator",
            org_id=env.org_id,
            membership_id=target_membership_id,
            expected_version=0,
            reason_code=OperatorGrantReason.SECURITY_INCIDENT,
        )

    grant_id = _insert_operator_grant(
        env.store, operator_user_id=operator.user_id, org_id=env.org_id
    )
    suspended = env.memberships.suspend_membership_as_operator(
        "operator",
        org_id=env.org_id,
        membership_id=target_membership_id,
        expected_version=0,
        reason_code=OperatorGrantReason.SECURITY_INCIDENT,
    )
    assert suspended.status is MembershipStatus.SUSPENDED
    assert not hasattr(suspended, "tenant_context")
    events = _audit_events(env.store)
    assert ("OPERATOR_ACCESS_USED", operator.user_id, grant_id, "SUCCEEDED") in events
    assert any(event[0] == "OPERATOR_ACCESS_GRANTED" for event in events)
    assert not hasattr(env.store, "create_operator_access_grant")

    other_org = env.provisioner.provision_organisation("owner", display_name="Other")
    other_owner = env.identity.authenticate("owner", org_id=other_org.org_id)
    env.add_assertion("other-target", "provider-subject-other-target")
    other_target = env.provisioner.provision_user("other-target")
    other_membership = env.memberships.create_membership(
        other_owner, user_id=other_target.user_id, role=MembershipRole.MEMBER
    )
    with pytest.raises(AuthorizationDeniedError):
        env.memberships.suspend_membership_as_operator(
            "operator",
            org_id=other_org.org_id,
            membership_id=other_membership.membership_id,
            expected_version=0,
            reason_code=OperatorGrantReason.SECURITY_INCIDENT,
        )
    with env.store.connection() as connection:
        status = connection.execute(
            "SELECT status FROM organisation_memberships WHERE membership_id = ?",
            (other_membership.membership_id,),
        ).fetchone()["status"]
    assert status == MembershipStatus.ACTIVE.value


def test_audit_failure_rolls_back_membership_transition(
    identity_environment: IdentityEnvironment,
) -> None:
    env = identity_environment
    _, membership_id = _new_member(env, "member", "provider-subject-member")
    with env.store.transaction() as connection:
        connection.execute(
            """CREATE TRIGGER fail_membership_audit
               BEFORE INSERT ON audit_events
               WHEN NEW.event_type = 'MEMBERSHIP_SUSPENDED'
               BEGIN SELECT RAISE(ABORT, 'forced audit failure'); END"""
        )

    with pytest.raises(sqlite3.IntegrityError, match="forced audit failure"):
        env.memberships.suspend_membership(
            env.owner_principal, membership_id=membership_id, expected_version=0
        )
    with env.store.connection() as connection:
        status = connection.execute(
            "SELECT status FROM organisation_memberships WHERE membership_id = ?",
            (membership_id,),
        ).fetchone()["status"]
    assert status == MembershipStatus.ACTIVE.value


def test_v1_database_migrates_to_identity_schema_without_losing_organisation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "control"
    root.mkdir(mode=0o700)
    path = root / "business.sqlite"
    from workora_engine.application import persistence

    monkeypatch.setattr(persistence, "MIGRATIONS", (MIGRATIONS[0],))
    initialize_database(path)
    org_id = new_id("org")
    tenant_id = new_id("tenant")
    with sqlite3.connect(path) as connection:
        connection.execute(
            """INSERT INTO organisations (org_id, tenant_id, display_name, created_at)
               VALUES (?, ?, ?, ?)""",
            (org_id, tenant_id, "Preserved", _utc_text(utc_now())),
        )
    monkeypatch.setattr(persistence, "MIGRATIONS", MIGRATIONS)

    initialize_database(path)
    store = BusinessStore.open(path)
    assert store.health().schema_version == 6
    with store.connection() as connection:
        row = connection.execute(
            """SELECT tenant_id, display_name, status, updated_at
               FROM organisations WHERE org_id = ?""",
            (org_id,),
        ).fetchone()
    assert row["tenant_id"] == tenant_id
    assert row["display_name"] == "Preserved"
    assert row["status"] == "ACTIVE"
    assert row["updated_at"] is not None
    backups = tuple(root.glob("business.sqlite.pre-migration-*.sqlite"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 1
