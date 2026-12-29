"""Provider-neutral identity resolution and organisation membership authorization."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import NoReturn, Protocol
from urllib.parse import urlsplit

from workora_engine.application.domain import (
    ExternalIdentity,
    ExternalIdentityStatus,
    MembershipCapability,
    MembershipRole,
    MembershipStatus,
    OperatorCapability,
    OperatorGrantReason,
    Organisation,
    OrganisationMembership,
    OrganisationStatus,
    UserStatus,
    WorkoraUser,
    new_id,
    utc_now,
)
from workora_engine.application.persistence import (
    BusinessStore,
    IdentityProvisioningConflictError,
    OptimisticConcurrencyError,
    _read_datetime,
    _utc_text,
)
from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.storage.tenant import TenantExecutionContext, require_verified_tenant_context

_ORG_ID_RE = re.compile(r"^org_[0-9a-f]{32}$")
_PRINCIPAL_SEAL = object()


class IdentityVerificationError(Exception):
    """The injected identity verifier rejected a provider assertion."""


class AuthenticationDeniedError(SecurityError):
    """Authentication or organisation access was denied without revealing why."""

    def __init__(self) -> None:
        super().__init__(
            "Identity or organisation access was denied.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )


class AuthorizationDeniedError(SecurityError):
    """A principal lacks the current permission for an operation."""

    def __init__(self) -> None:
        super().__init__(
            "The requested operation is not authorised.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )


@dataclass(frozen=True, slots=True)
class VerifiedIdentityClaims:
    """Minimal verified provider claims; email is transient and never persisted."""

    issuer: str
    subject: str
    identity_verified: bool
    email_verified: bool
    email_address: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.issuer, str) or len(self.issuer) > 512 or not self.issuer.strip():
            raise ValueError("issuer must be a non-empty HTTPS URL.")
        parsed = urlsplit(self.issuer)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("issuer must be a non-empty HTTPS URL.")
        if (
            not isinstance(self.subject, str)
            or not self.subject.strip()
            or len(self.subject) > 255
            or any(ord(character) < 32 for character in self.subject)
        ):
            raise ValueError("subject must be non-empty and contain no control characters.")
        if not isinstance(self.identity_verified, bool) or not isinstance(
            self.email_verified, bool
        ):
            raise ValueError("verification flags must be booleans.")
        if self.email_address is not None and (
            not isinstance(self.email_address, str)
            or not self.email_address.strip()
            or len(self.email_address) > 320
            or "\x00" in self.email_address
        ):
            raise ValueError("email address, when present, must be bounded text.")


class IdentityVerifier(Protocol):
    """Injected provider adapter; no provider implementation is selected here."""

    def verify(self, provider_response: object) -> VerifiedIdentityClaims: ...


class EnrollmentPolicy(Protocol):
    """Trusted gate for pre-authorised account and organisation provisioning."""

    def allows_account_enrollment(self, claims: VerifiedIdentityClaims) -> bool: ...

    def allows_organisation_creation(self, claims: VerifiedIdentityClaims) -> bool: ...


@dataclass(frozen=True, slots=True)
class AuthenticatedPrincipal:
    """Sealed identity and membership reference minted only after database checks."""

    identity_id: str
    user_id: str
    org_id: str
    membership_id: str
    _seal: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._seal is not _PRINCIPAL_SEAL:
            raise AuthenticationDeniedError()


@dataclass(frozen=True, slots=True)
class AuthorizedTenantAccess:
    """Tenant context bound to one database-verified membership capability."""

    org_id: str
    user_id: str
    capability: MembershipCapability
    _tenant_context: TenantExecutionContext = field(repr=False, compare=False)
    _seal: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._seal is not _PRINCIPAL_SEAL:
            raise AuthorizationDeniedError()
        context = require_verified_tenant_context(self._tenant_context)
        if context.org_id != self.org_id or context.actor_id != self.user_id:
            raise AuthorizationDeniedError()

    def tenant_context_for(self, capability: MembershipCapability) -> TenantExecutionContext:
        """Return the tenant context only when the exact granted capability is requested."""
        if capability is not self.capability:
            raise AuthorizationDeniedError()
        return self._tenant_context


class _AccessFailureError(Exception):
    def __init__(self, reason_code: str, actor_ref: str, org_id: str | None) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.actor_ref = actor_ref
        self.org_id = org_id


_AccessFailure = _AccessFailureError


@contextmanager
def _read_snapshot(store: BusinessStore) -> Iterator[sqlite3.Connection]:
    with store.connection() as connection:
        connection.execute("BEGIN")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise


def _valid_org_id(org_id: object) -> bool:
    return isinstance(org_id, str) and _ORG_ID_RE.fullmatch(org_id) is not None


def _membership_from_row(row: sqlite3.Row) -> OrganisationMembership:
    status = MembershipStatus(str(row["status"]))
    revoked_by_ref = row["revoked_by_ref"]
    revoked_at_value = row["revoked_at"]
    return OrganisationMembership(
        membership_id=str(row["membership_id"]),
        org_id=str(row["org_id"]),
        user_id=str(row["user_id"]),
        role=MembershipRole(str(row["role"])),
        status=status,
        granted_by_ref=str(row["granted_by_ref"]),
        can_approve_quotes=bool(row["can_approve_quotes"]),
        created_at=_read_datetime(str(row["created_at"])),
        updated_at=_read_datetime(str(row["updated_at"])),
        revoked_by_ref=str(revoked_by_ref) if revoked_by_ref is not None else None,
        revoked_at=_read_datetime(str(revoked_at_value)) if revoked_at_value is not None else None,
        version=int(row["version"]),
    )


class IdentityService:
    """Resolve provider assertions and revalidate identity, user, org, and membership."""

    def __init__(self, store: BusinessStore, verifier: IdentityVerifier) -> None:
        self._store = store
        self._verifier = verifier

    def authenticate(self, provider_response: object, *, org_id: str) -> AuthenticatedPrincipal:
        claims = self._verified_claims(provider_response)
        if not _valid_org_id(org_id):
            self._reject(
                capability="VIEW_ORGANISATION",
                reason_code="INVALID_ORGANISATION",
                org_id=None,
            )
        failure: _AccessFailure | None = None
        principal: AuthenticatedPrincipal | None = None
        with _read_snapshot(self._store) as connection:
            identity = connection.execute(
                """SELECT i.identity_id, i.user_id, i.status AS identity_status,
                          u.status AS user_status
                   FROM external_identities AS i
                   JOIN users AS u ON u.user_id = i.user_id
                   WHERE i.issuer = ? AND i.subject = ?""",
                (claims.issuer, claims.subject),
            ).fetchone()
            if identity is None:
                failure = _AccessFailure("IDENTITY_NOT_LINKED", "anonymous", org_id)
            elif (
                str(identity["identity_status"]) != ExternalIdentityStatus.ACTIVE.value
                or str(identity["user_status"]) != UserStatus.ACTIVE.value
            ):
                failure = _AccessFailure(
                    "IDENTITY_OR_USER_INACTIVE", str(identity["user_id"]), org_id
                )
            else:
                organisation = connection.execute(
                    """SELECT tenant_id, status FROM organisations WHERE org_id = ?""",
                    (org_id,),
                ).fetchone()
                if organisation is None:
                    failure = _AccessFailure(
                        "ORGANISATION_NOT_FOUND", str(identity["user_id"]), None
                    )
                elif str(organisation["status"]) != OrganisationStatus.ACTIVE.value:
                    failure = _AccessFailure(
                        "ORGANISATION_INACTIVE", str(identity["user_id"]), org_id
                    )
                else:
                    membership = connection.execute(
                        """SELECT membership_id, status FROM organisation_memberships
                           WHERE org_id = ? AND user_id = ?""",
                        (org_id, str(identity["user_id"])),
                    ).fetchone()
                    if (
                        membership is None
                        or str(membership["status"]) != MembershipStatus.ACTIVE.value
                    ):
                        failure = _AccessFailure(
                            "ACTIVE_MEMBERSHIP_REQUIRED", str(identity["user_id"]), org_id
                        )
                    else:
                        principal = AuthenticatedPrincipal(
                            identity_id=str(identity["identity_id"]),
                            user_id=str(identity["user_id"]),
                            org_id=org_id,
                            membership_id=str(membership["membership_id"]),
                            _seal=_PRINCIPAL_SEAL,
                        )
        if failure is not None:
            self._record_failure(failure, capability="VIEW_ORGANISATION")
            raise AuthenticationDeniedError()
        if principal is None:
            raise RuntimeError("Identity resolution completed without a principal or denial.")
        return principal

    def _verified_claims(self, provider_response: object) -> VerifiedIdentityClaims:
        try:
            claims = self._verifier.verify(provider_response)
        except IdentityVerificationError:
            self._reject(
                capability="AUTHENTICATE",
                reason_code="IDENTITY_ASSERTION_REJECTED",
                org_id=None,
            )
        if not isinstance(claims, VerifiedIdentityClaims) or claims.identity_verified is not True:
            self._reject(
                capability="AUTHENTICATE",
                reason_code="VERIFIED_IDENTITY_REQUIRED",
                org_id=None,
            )
        return claims

    def _reject(self, *, capability: str, reason_code: str, org_id: str | None) -> NoReturn:
        failure = _AccessFailure(reason_code, "anonymous", org_id)
        self._record_failure(failure, capability=capability)
        raise AuthenticationDeniedError()

    def _record_failure(self, failure: _AccessFailure, *, capability: str) -> None:
        self._store.record_authorization_denied(
            actor_ref=failure.actor_ref,
            capability=capability,
            reason_code=failure.reason_code,
            correlation_id=new_id("cor"),
            org_id=failure.org_id,
        )

    def _require_membership(
        self, connection: sqlite3.Connection, principal: AuthenticatedPrincipal
    ) -> sqlite3.Row:
        if (
            not isinstance(principal, AuthenticatedPrincipal)
            or principal._seal is not _PRINCIPAL_SEAL
        ):
            raise _AccessFailure("INVALID_PRINCIPAL", "anonymous", None)
        row = connection.execute(
            """SELECT i.status AS identity_status, u.status AS user_status,
                      o.tenant_id, o.status AS organisation_status,
                      m.membership_id, m.role, m.status AS membership_status,
                      m.can_approve_quotes
               FROM external_identities AS i
               JOIN users AS u ON u.user_id = i.user_id
               JOIN organisation_memberships AS m
                 ON m.user_id = u.user_id AND m.org_id = ?
               JOIN organisations AS o ON o.org_id = m.org_id
               WHERE i.identity_id = ? AND i.user_id = ?
                 AND m.membership_id = ? AND m.user_id = ?""",
            (
                principal.org_id,
                principal.identity_id,
                principal.user_id,
                principal.membership_id,
                principal.user_id,
            ),
        ).fetchone()
        if not isinstance(row, sqlite3.Row):
            raise _AccessFailure("IDENTITY_CONTEXT_MISMATCH", principal.user_id, principal.org_id)
        if str(row["identity_status"]) != ExternalIdentityStatus.ACTIVE.value:
            raise _AccessFailure("IDENTITY_REVOKED", principal.user_id, principal.org_id)
        if str(row["user_status"]) != UserStatus.ACTIVE.value:
            raise _AccessFailure("USER_INACTIVE", principal.user_id, principal.org_id)
        if str(row["organisation_status"]) != OrganisationStatus.ACTIVE.value:
            raise _AccessFailure("ORGANISATION_INACTIVE", principal.user_id, principal.org_id)
        if str(row["membership_status"]) != MembershipStatus.ACTIVE.value:
            raise _AccessFailure("MEMBERSHIP_INACTIVE", principal.user_id, principal.org_id)
        return row

    def _require_capability(
        self,
        connection: sqlite3.Connection,
        principal: AuthenticatedPrincipal,
        capability: MembershipCapability,
    ) -> tuple[sqlite3.Row, TenantExecutionContext]:
        if not isinstance(capability, MembershipCapability):
            raise _AccessFailure("INVALID_CAPABILITY", principal.user_id, principal.org_id)
        row = self._require_membership(connection, principal)
        role = MembershipRole(str(row["role"]))
        permitted = {
            MembershipCapability.VIEW_ORGANISATION: role
            in {MembershipRole.OWNER, MembershipRole.ADMIN, MembershipRole.MEMBER},
            MembershipCapability.VIEW_MEMBERSHIPS: role
            in {MembershipRole.OWNER, MembershipRole.ADMIN},
            MembershipCapability.MANAGE_MEMBERSHIPS: role
            in {MembershipRole.OWNER, MembershipRole.ADMIN},
            MembershipCapability.APPROVE_QUOTES: role is MembershipRole.OWNER
            or (role is MembershipRole.MEMBER and bool(row["can_approve_quotes"])),
        }[capability]
        if not permitted:
            raise _AccessFailure("CAPABILITY_NOT_GRANTED", principal.user_id, principal.org_id)
        context = TenantExecutionContext(
            tenant_id=str(row["tenant_id"]),
            org_id=principal.org_id,
            actor_id=principal.user_id,
            verified_by_auth_layer=True,
        )
        return row, context

    def _require_operator_grant(
        self,
        connection: sqlite3.Connection,
        claims: VerifiedIdentityClaims,
        org_id: str,
    ) -> sqlite3.Row:
        if not _valid_org_id(org_id):
            raise _AccessFailure("INVALID_ORGANISATION", "anonymous", None)
        identity = connection.execute(
            """SELECT i.identity_id, i.user_id, i.status AS identity_status,
                      u.status AS user_status
               FROM external_identities AS i
               JOIN users AS u ON u.user_id = i.user_id
               WHERE i.issuer = ? AND i.subject = ?""",
            (claims.issuer, claims.subject),
        ).fetchone()
        if identity is None:
            raise _AccessFailure("IDENTITY_NOT_LINKED", "anonymous", org_id)
        actor_ref = str(identity["user_id"])
        if (
            str(identity["identity_status"]) != ExternalIdentityStatus.ACTIVE.value
            or str(identity["user_status"]) != UserStatus.ACTIVE.value
        ):
            raise _AccessFailure("IDENTITY_OR_USER_INACTIVE", actor_ref, org_id)
        organisation = connection.execute(
            "SELECT status FROM organisations WHERE org_id = ?", (org_id,)
        ).fetchone()
        if organisation is None or str(organisation["status"]) != OrganisationStatus.ACTIVE.value:
            raise _AccessFailure("ORGANISATION_INACTIVE", actor_ref, org_id)
        grant = connection.execute(
            """SELECT grant_id, reason FROM operator_access_grants
               WHERE operator_user_id = ? AND org_id = ?
                 AND capability = ? AND status = 'ACTIVE'""",
            (actor_ref, org_id, OperatorCapability.SUSPEND_MEMBERSHIP.value),
        ).fetchone()
        if (
            not isinstance(grant, sqlite3.Row)
            or str(grant["reason"]) != OperatorGrantReason.SECURITY_INCIDENT.value
        ):
            raise _AccessFailure("OPERATOR_SCOPE_NOT_GRANTED", actor_ref, org_id)
        return grant

    def _audit_access_failure(
        self, failure: _AccessFailure, *, capability: MembershipCapability | str
    ) -> None:
        self._record_failure(failure, capability=str(capability))


class IdentityProvisioner:
    """Provision accounts and organisations only through injected trusted enrollment policy."""

    def __init__(
        self,
        store: BusinessStore,
        identity_service: IdentityService,
        enrollment_policy: EnrollmentPolicy,
    ) -> None:
        if identity_service._store is not store:
            raise ValueError("Identity and enrollment services must share one BusinessStore.")
        self._store = store
        self._identity = identity_service
        self._enrollment_policy = enrollment_policy

    def link_identity(
        self,
        current_provider_response: object,
        additional_provider_response: object,
        *,
        org_id: str,
    ) -> ExternalIdentity:
        principal = self._identity.authenticate(current_provider_response, org_id=org_id)
        claims = self._identity._verified_claims(additional_provider_response)
        if claims.email_verified is not True:
            self._identity._reject(
                capability="IDENTITY_LINK",
                reason_code="VERIFIED_EMAIL_REQUIRED",
                org_id=org_id,
            )
        identity = ExternalIdentity(
            identity_id=new_id("idn"),
            user_id=principal.user_id,
            issuer=claims.issuer,
            subject=claims.subject,
            email_verified=claims.email_verified,
        )
        failure: _AccessFailure | None = None
        try:
            with self._store.transaction() as connection:
                self._identity._require_membership(connection, principal)
                cursor = connection.execute(
                    """INSERT INTO external_identities (
                        identity_id, user_id, issuer, subject, email_verified, status,
                        created_at, revoked_by_ref, revoked_at, version
                    ) VALUES (?, ?, ?, ?, 1, 'ACTIVE', ?, NULL, NULL, 0)
                    ON CONFLICT (issuer, subject) DO NOTHING""",
                    (
                        identity.identity_id,
                        identity.user_id,
                        identity.issuer,
                        identity.subject,
                        _utc_text(identity.created_at),
                    ),
                )
                if cursor.rowcount != 1:
                    raise _AccessFailure(
                        "IDENTITY_ALREADY_LINKED", principal.user_id, principal.org_id
                    )
                correlation_id = new_id("cor")
                self._store._append_audit_only(
                    connection,
                    org_id=None,
                    actor_ref=principal.user_id,
                    event_type="IDENTITY_ASSOCIATED",
                    entity_type="external_identity",
                    entity_ref=identity.identity_id,
                    correlation_id=correlation_id,
                )
                self._store._append_event(
                    connection,
                    org_id=principal.org_id,
                    actor_ref=principal.user_id,
                    event_type="IDENTITY_LINKED",
                    entity_type="external_identity",
                    entity_ref=identity.identity_id,
                    correlation_id=correlation_id,
                )
        except _AccessFailure as rejected:
            failure = rejected
        if failure is not None:
            self._identity._audit_access_failure(failure, capability="IDENTITY_LINK")
            raise AuthorizationDeniedError()
        return identity

    def provision_user(self, provider_response: object) -> WorkoraUser:
        claims = self._identity._verified_claims(provider_response)
        if claims.email_verified is not True or (
            self._enrollment_policy.allows_account_enrollment(claims) is not True
        ):
            self._identity._reject(
                capability="ACCOUNT_ENROLMENT",
                reason_code="ENROLMENT_NOT_AUTHORISED",
                org_id=None,
            )
        user = WorkoraUser(user_id=new_id("usr"))
        identity = ExternalIdentity(
            identity_id=new_id("idn"),
            user_id=user.user_id,
            issuer=claims.issuer,
            subject=claims.subject,
            email_verified=claims.email_verified,
        )
        try:
            self._store.provision_user(
                user,
                identity,
                actor_ref="identity_provisioner",
                correlation_id=new_id("cor"),
            )
        except IdentityProvisioningConflictError:
            self._identity._reject(
                capability="ACCOUNT_ENROLMENT",
                reason_code="IDENTITY_ALREADY_LINKED",
                org_id=None,
            )
        return user

    def provision_organisation(
        self, provider_response: object, *, display_name: str
    ) -> Organisation:
        claims = self._identity._verified_claims(provider_response)
        if claims.email_verified is not True or (
            self._enrollment_policy.allows_organisation_creation(claims) is not True
        ):
            self._identity._reject(
                capability="ORGANISATION_PROVISIONING",
                reason_code="ORGANISATION_ENROLMENT_NOT_AUTHORISED",
                org_id=None,
            )
        with _read_snapshot(self._store) as connection:
            identity = connection.execute(
                """SELECT i.user_id FROM external_identities AS i
                   JOIN users AS u ON u.user_id = i.user_id
                   WHERE i.issuer = ? AND i.subject = ? AND i.status = 'ACTIVE'
                     AND i.email_verified = 1 AND u.status = 'ACTIVE'""",
                (claims.issuer, claims.subject),
            ).fetchone()
        if identity is None:
            self._identity._reject(
                capability="ORGANISATION_PROVISIONING",
                reason_code="ACTIVE_LINKED_IDENTITY_REQUIRED",
                org_id=None,
            )
        user_id = str(identity["user_id"])
        organisation = Organisation(
            org_id=new_id("org"),
            tenant_id=new_id("tenant"),
            display_name=display_name,
        )
        owner_membership = OrganisationMembership(
            membership_id=new_id("mem"),
            org_id=organisation.org_id,
            user_id=user_id,
            role=MembershipRole.OWNER,
            status=MembershipStatus.ACTIVE,
            granted_by_ref=user_id,
        )
        return self._store.provision_organisation(
            organisation,
            owner_membership,
            actor_ref=user_id,
            correlation_id=new_id("cor"),
        )


class MembershipService:
    """Tenant-scoped membership operations with fresh authorization on every call."""

    def __init__(self, store: BusinessStore, identity_service: IdentityService) -> None:
        if identity_service._store is not store:
            raise ValueError("Identity and membership services must share one BusinessStore.")
        self._store = store
        self._identity = identity_service

    def authorize(
        self,
        principal: AuthenticatedPrincipal,
        capability: MembershipCapability,
    ) -> AuthorizedTenantAccess:
        if not isinstance(capability, MembershipCapability):
            raise ValueError("capability must be a MembershipCapability value.")
        failure: _AccessFailure | None = None
        access: AuthorizedTenantAccess | None = None
        try:
            with _read_snapshot(self._store) as connection:
                _, context = self._identity._require_capability(connection, principal, capability)
                access = AuthorizedTenantAccess(
                    org_id=principal.org_id,
                    user_id=principal.user_id,
                    capability=capability,
                    _tenant_context=context,
                    _seal=_PRINCIPAL_SEAL,
                )
        except _AccessFailure as rejected:
            failure = rejected
        if failure is not None:
            self._identity._audit_access_failure(failure, capability=capability)
            raise AuthorizationDeniedError()
        if access is None:
            raise RuntimeError("Authorization completed without access or denial.")
        return access

    def list_memberships(
        self, principal: AuthenticatedPrincipal
    ) -> tuple[OrganisationMembership, ...]:
        failure: _AccessFailure | None = None
        memberships: tuple[OrganisationMembership, ...] = ()
        try:
            with _read_snapshot(self._store) as connection:
                authority = self._identity._require_membership(connection, principal)
                role = MembershipRole(str(authority["role"]))
                if role not in {MembershipRole.OWNER, MembershipRole.ADMIN}:
                    raise _AccessFailure(
                        "CAPABILITY_NOT_GRANTED", principal.user_id, principal.org_id
                    )
                if role is MembershipRole.ADMIN:
                    rows = connection.execute(
                        """SELECT membership_id, org_id, user_id, role, status,
                                  can_approve_quotes, granted_by_ref, created_at, updated_at,
                                  revoked_by_ref, revoked_at, version
                           FROM organisation_memberships
                           WHERE org_id = ? AND role = 'MEMBER'
                           ORDER BY created_at, membership_id""",
                        (principal.org_id,),
                    ).fetchall()
                else:
                    rows = connection.execute(
                        """SELECT membership_id, org_id, user_id, role, status,
                                  can_approve_quotes, granted_by_ref, created_at, updated_at,
                                  revoked_by_ref, revoked_at, version
                           FROM organisation_memberships
                           WHERE org_id = ?
                           ORDER BY created_at, membership_id""",
                        (principal.org_id,),
                    ).fetchall()
                memberships = tuple(_membership_from_row(row) for row in rows)
        except _AccessFailure as rejected:
            failure = rejected
        if failure is not None:
            self._identity._audit_access_failure(
                failure, capability=MembershipCapability.VIEW_MEMBERSHIPS
            )
            raise AuthorizationDeniedError()
        return memberships

    def create_membership(
        self,
        principal: AuthenticatedPrincipal,
        *,
        user_id: str,
        role: MembershipRole,
        can_approve_quotes: bool = False,
    ) -> OrganisationMembership:
        if not isinstance(role, MembershipRole) or not isinstance(can_approve_quotes, bool):
            raise ValueError("Membership role and capability must use their declared types.")
        failure: _AccessFailure | None = None
        membership: OrganisationMembership | None = None
        try:
            with self._store.transaction() as connection:
                authority = self._identity._require_membership(connection, principal)
                actor_role = MembershipRole(str(authority["role"]))
                if actor_role not in {MembershipRole.OWNER, MembershipRole.ADMIN}:
                    raise _AccessFailure(
                        "CAPABILITY_NOT_GRANTED", principal.user_id, principal.org_id
                    )
                if principal.user_id == user_id:
                    raise _AccessFailure(
                        "SELF_MEMBERSHIP_GRANT", principal.user_id, principal.org_id
                    )
                if actor_role is MembershipRole.ADMIN and (
                    role is not MembershipRole.MEMBER or can_approve_quotes
                ):
                    raise _AccessFailure("ADMIN_SCOPE_LIMITED", principal.user_id, principal.org_id)
                if (
                    actor_role is MembershipRole.OWNER
                    and can_approve_quotes
                    and (role is not MembershipRole.MEMBER)
                ):
                    raise _AccessFailure(
                        "INVALID_MEMBERSHIP_CAPABILITY", principal.user_id, principal.org_id
                    )
                if not isinstance(user_id, str) or not re.fullmatch(r"usr_[0-9a-f]{32}", user_id):
                    raise _AccessFailure(
                        "TARGET_IDENTITY_NOT_ELIGIBLE", principal.user_id, principal.org_id
                    )
                eligible = connection.execute(
                    """SELECT 1 FROM users AS u
                       JOIN external_identities AS i ON i.user_id = u.user_id
                       WHERE u.user_id = ? AND u.status = 'ACTIVE'
                         AND i.status = 'ACTIVE' AND i.email_verified = 1
                       LIMIT 1""",
                    (user_id,),
                ).fetchone()
                if eligible is None:
                    raise _AccessFailure(
                        "TARGET_IDENTITY_NOT_ELIGIBLE", principal.user_id, principal.org_id
                    )
                duplicate = connection.execute(
                    """SELECT 1 FROM organisation_memberships
                       WHERE org_id = ? AND user_id = ? AND status != 'REVOKED'""",
                    (principal.org_id, user_id),
                ).fetchone()
                if duplicate is not None:
                    raise _AccessFailure(
                        "MEMBERSHIP_ALREADY_EXISTS", principal.user_id, principal.org_id
                    )
                membership = OrganisationMembership(
                    membership_id=new_id("mem"),
                    org_id=principal.org_id,
                    user_id=user_id,
                    role=role,
                    status=MembershipStatus.ACTIVE,
                    granted_by_ref=principal.user_id,
                    can_approve_quotes=can_approve_quotes,
                )
                connection.execute(
                    """INSERT INTO organisation_memberships (
                        membership_id, org_id, user_id, role, status, can_approve_quotes,
                        granted_by_ref, created_at, updated_at, revoked_by_ref, revoked_at, version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)""",
                    (
                        membership.membership_id,
                        membership.org_id,
                        membership.user_id,
                        membership.role.value,
                        membership.status.value,
                        int(membership.can_approve_quotes),
                        membership.granted_by_ref,
                        _utc_text(membership.created_at),
                        _utc_text(membership.updated_at),
                        membership.version,
                    ),
                )
                self._store._append_event(
                    connection,
                    org_id=principal.org_id,
                    actor_ref=principal.user_id,
                    event_type="MEMBERSHIP_CREATED",
                    entity_type="organisation_membership",
                    entity_ref=membership.membership_id,
                    correlation_id=new_id("cor"),
                    to_state=membership.role.value,
                )
        except _AccessFailure as rejected:
            failure = rejected
        if failure is not None:
            self._identity._audit_access_failure(
                failure, capability=MembershipCapability.MANAGE_MEMBERSHIPS
            )
            raise AuthorizationDeniedError()
        if membership is None:
            raise RuntimeError("Membership creation completed without a result.")
        return membership

    def change_role(
        self,
        principal: AuthenticatedPrincipal,
        *,
        membership_id: str,
        role: MembershipRole,
        expected_version: int,
    ) -> OrganisationMembership:
        if not isinstance(role, MembershipRole):
            raise ValueError("role must be a MembershipRole value.")
        _validate_expected_version(expected_version)
        if not isinstance(membership_id, str) or len(membership_id) > 64:
            self._deny_for_principal(
                principal,
                "TARGET_NOT_FOUND_OR_OUT_OF_SCOPE",
                MembershipCapability.MANAGE_MEMBERSHIPS,
            )
        failure: _AccessFailure | None = None
        updated: OrganisationMembership | None = None
        try:
            with self._store.transaction() as connection:
                authority = self._identity._require_membership(connection, principal)
                actor_role = MembershipRole(str(authority["role"]))
                if actor_role not in {MembershipRole.OWNER, MembershipRole.ADMIN}:
                    raise _AccessFailure(
                        "CAPABILITY_NOT_GRANTED", principal.user_id, principal.org_id
                    )
                target = connection.execute(
                    """SELECT membership_id, org_id, user_id, role, status,
                              can_approve_quotes, granted_by_ref, created_at, updated_at,
                              revoked_by_ref, revoked_at, version
                       FROM organisation_memberships
                       WHERE membership_id = ? AND org_id = ?""",
                    (membership_id, principal.org_id),
                ).fetchone()
                if target is None:
                    raise _AccessFailure(
                        "TARGET_NOT_FOUND_OR_OUT_OF_SCOPE", principal.user_id, principal.org_id
                    )
                current = _membership_from_row(target)
                if current.user_id == principal.user_id:
                    raise _AccessFailure("SELF_ROLE_CHANGE", principal.user_id, principal.org_id)
                if current.status is not MembershipStatus.ACTIVE:
                    raise _AccessFailure(
                        "TARGET_MEMBERSHIP_INACTIVE", principal.user_id, principal.org_id
                    )
                if current.version != expected_version:
                    raise OptimisticConcurrencyError("Membership changed; reload before retrying.")
                if actor_role is MembershipRole.ADMIN and (
                    current.role is not MembershipRole.MEMBER or role is not MembershipRole.MEMBER
                ):
                    raise _AccessFailure("ADMIN_SCOPE_LIMITED", principal.user_id, principal.org_id)
                if current.role is role:
                    return current
                if (
                    current.role is MembershipRole.OWNER
                    and role is not MembershipRole.OWNER
                    and self._active_owner_count(connection, principal.org_id) <= 1
                ):
                    raise _AccessFailure(
                        "LAST_OWNER_PROTECTED", principal.user_id, principal.org_id
                    )
                self._update_membership(
                    connection,
                    current,
                    expected_version=expected_version,
                    role=role,
                )
                correlation_id = new_id("cor")
                self._store._append_event(
                    connection,
                    org_id=principal.org_id,
                    actor_ref=principal.user_id,
                    event_type="MEMBERSHIP_ROLE_CHANGED",
                    entity_type="organisation_membership",
                    entity_ref=current.membership_id,
                    correlation_id=correlation_id,
                    from_state=current.role.value,
                    to_state=role.value,
                )
                if current.can_approve_quotes and role is not MembershipRole.MEMBER:
                    self._store._append_event(
                        connection,
                        org_id=principal.org_id,
                        actor_ref=principal.user_id,
                        event_type="MEMBERSHIP_CAPABILITY_CHANGED",
                        entity_type="organisation_membership",
                        entity_ref=current.membership_id,
                        correlation_id=correlation_id,
                        from_state="APPROVE_QUOTES:True",
                        to_state="APPROVE_QUOTES:False",
                    )
                updated = self._load_membership(
                    connection, principal.org_id, membership_id, principal.user_id
                )
        except _AccessFailure as rejected:
            failure = rejected
        if failure is not None:
            self._identity._audit_access_failure(
                failure, capability=MembershipCapability.MANAGE_MEMBERSHIPS
            )
            raise AuthorizationDeniedError()
        if updated is None:
            raise RuntimeError("Membership role update completed without a result.")
        return updated

    def set_quote_approval(
        self,
        principal: AuthenticatedPrincipal,
        *,
        membership_id: str,
        enabled: bool,
        expected_version: int,
    ) -> OrganisationMembership:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean.")
        _validate_expected_version(expected_version)
        failure: _AccessFailure | None = None
        updated: OrganisationMembership | None = None
        try:
            with self._store.transaction() as connection:
                authority = self._identity._require_membership(connection, principal)
                if MembershipRole(str(authority["role"])) is not MembershipRole.OWNER:
                    raise _AccessFailure(
                        "OWNER_PERMISSION_REQUIRED", principal.user_id, principal.org_id
                    )
                current = self._load_membership(
                    connection, principal.org_id, membership_id, principal.user_id
                )
                if (
                    current.user_id == principal.user_id
                    or current.status is not MembershipStatus.ACTIVE
                    or current.role is not MembershipRole.MEMBER
                ):
                    raise _AccessFailure(
                        "TARGET_MEMBERSHIP_NOT_ELIGIBLE", principal.user_id, principal.org_id
                    )
                if current.version != expected_version:
                    raise OptimisticConcurrencyError("Membership changed; reload before retrying.")
                if current.can_approve_quotes == enabled:
                    return current
                self._update_membership(
                    connection,
                    current,
                    expected_version=expected_version,
                    can_approve_quotes=enabled,
                )
                self._store._append_event(
                    connection,
                    org_id=principal.org_id,
                    actor_ref=principal.user_id,
                    event_type="MEMBERSHIP_CAPABILITY_CHANGED",
                    entity_type="organisation_membership",
                    entity_ref=current.membership_id,
                    correlation_id=new_id("cor"),
                    from_state=f"APPROVE_QUOTES:{current.can_approve_quotes}",
                    to_state=f"APPROVE_QUOTES:{enabled}",
                )
                updated = self._load_membership(
                    connection, principal.org_id, membership_id, principal.user_id
                )
        except _AccessFailure as rejected:
            failure = rejected
        if failure is not None:
            self._identity._audit_access_failure(
                failure, capability=MembershipCapability.MANAGE_MEMBERSHIPS
            )
            raise AuthorizationDeniedError()
        if updated is None:
            raise RuntimeError("Membership capability update completed without a result.")
        return updated

    def revoke_own_identity(
        self,
        principal: AuthenticatedPrincipal,
        *,
        expected_version: int,
    ) -> None:
        _validate_expected_version(expected_version)
        failure: _AccessFailure | None = None
        try:
            with self._store.transaction() as connection:
                self._identity._require_membership(connection, principal)
                identity = connection.execute(
                    """SELECT status, version, created_at FROM external_identities
                       WHERE identity_id = ? AND user_id = ?""",
                    (principal.identity_id, principal.user_id),
                ).fetchone()
                remaining = connection.execute(
                    """SELECT count(*) AS identity_count FROM external_identities
                       WHERE user_id = ? AND status = 'ACTIVE'""",
                    (principal.user_id,),
                ).fetchone()
                if (
                    identity is None
                    or str(identity["status"]) != ExternalIdentityStatus.ACTIVE.value
                ):
                    raise _AccessFailure("IDENTITY_REVOKED", principal.user_id, principal.org_id)
                if int(remaining["identity_count"]) <= 1:
                    raise _AccessFailure(
                        "LAST_AUTHENTICATION_IDENTITY", principal.user_id, principal.org_id
                    )
                revoked_at = max(utc_now(), _read_datetime(str(identity["created_at"])))
                cursor = connection.execute(
                    """UPDATE external_identities
                       SET status = 'REVOKED', revoked_by_ref = ?, revoked_at = ?,
                           version = version + 1
                       WHERE identity_id = ? AND user_id = ? AND status = 'ACTIVE'
                         AND version = ?""",
                    (
                        principal.user_id,
                        _utc_text(revoked_at),
                        principal.identity_id,
                        principal.user_id,
                        expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise OptimisticConcurrencyError("Identity changed; reload before retrying.")
                self._store._append_event(
                    connection,
                    org_id=principal.org_id,
                    actor_ref=principal.user_id,
                    event_type="IDENTITY_REVOKED",
                    entity_type="external_identity",
                    entity_ref=principal.identity_id,
                    correlation_id=new_id("cor"),
                    from_state=ExternalIdentityStatus.ACTIVE.value,
                    to_state=ExternalIdentityStatus.REVOKED.value,
                )
        except _AccessFailure as rejected:
            failure = rejected
        if failure is not None:
            self._identity._audit_access_failure(
                failure, capability=MembershipCapability.VIEW_ORGANISATION
            )
            raise AuthorizationDeniedError()

    def suspend_membership_as_operator(
        self,
        provider_response: object,
        *,
        org_id: str,
        membership_id: str,
        expected_version: int,
        reason_code: OperatorGrantReason,
    ) -> OrganisationMembership:
        if reason_code is not OperatorGrantReason.SECURITY_INCIDENT:
            raise ValueError("A recognised operator reason code is required.")
        _validate_expected_version(expected_version)
        claims = self._identity._verified_claims(provider_response)
        failure: _AccessFailure | None = None
        updated: OrganisationMembership | None = None
        try:
            with self._store.transaction() as connection:
                grant = self._identity._require_operator_grant(connection, claims, org_id)
                actor_ref = connection.execute(
                    """SELECT user_id FROM external_identities
                       WHERE issuer = ? AND subject = ? AND status = 'ACTIVE'""",
                    (claims.issuer, claims.subject),
                ).fetchone()
                if actor_ref is None:
                    raise _AccessFailure("IDENTITY_REVOKED", "anonymous", org_id)
                operator_user_id = str(actor_ref["user_id"])
                current = self._load_membership(connection, org_id, membership_id, operator_user_id)
                if (
                    current.status is not MembershipStatus.ACTIVE
                    or current.role is not MembershipRole.MEMBER
                ):
                    raise _AccessFailure("OPERATOR_TARGET_OUT_OF_SCOPE", operator_user_id, org_id)
                self._update_membership(
                    connection,
                    current,
                    expected_version=expected_version,
                    status=MembershipStatus.SUSPENDED,
                )
                correlation_id = new_id("cor")
                self._store._append_event(
                    connection,
                    org_id=org_id,
                    actor_ref=operator_user_id,
                    event_type="OPERATOR_ACCESS_USED",
                    entity_type="operator_access_grant",
                    entity_ref=str(grant["grant_id"]),
                    correlation_id=correlation_id,
                    from_state=reason_code.value,
                    to_state=OperatorCapability.SUSPEND_MEMBERSHIP.value,
                )
                self._store._append_event(
                    connection,
                    org_id=org_id,
                    actor_ref=operator_user_id,
                    event_type="MEMBERSHIP_SUSPENDED",
                    entity_type="organisation_membership",
                    entity_ref=membership_id,
                    correlation_id=correlation_id,
                    from_state=MembershipStatus.ACTIVE.value,
                    to_state=MembershipStatus.SUSPENDED.value,
                )
                updated = self._load_membership(connection, org_id, membership_id, operator_user_id)
        except _AccessFailure as rejected:
            failure = rejected
        if failure is not None:
            self._identity._audit_access_failure(
                failure, capability=OperatorCapability.SUSPEND_MEMBERSHIP
            )
            raise AuthorizationDeniedError()
        if updated is None:
            raise RuntimeError("Operator membership suspension completed without a result.")
        return updated

    def suspend_membership(
        self,
        principal: AuthenticatedPrincipal,
        *,
        membership_id: str,
        expected_version: int,
    ) -> OrganisationMembership:
        return self._change_membership_status(
            principal,
            membership_id=membership_id,
            expected_version=expected_version,
            target_status=MembershipStatus.SUSPENDED,
        )

    def reactivate_membership(
        self,
        principal: AuthenticatedPrincipal,
        *,
        membership_id: str,
        expected_version: int,
    ) -> OrganisationMembership:
        return self._change_membership_status(
            principal,
            membership_id=membership_id,
            expected_version=expected_version,
            target_status=MembershipStatus.ACTIVE,
        )

    def revoke_membership(
        self,
        principal: AuthenticatedPrincipal,
        *,
        membership_id: str,
        expected_version: int,
    ) -> OrganisationMembership:
        return self._change_membership_status(
            principal,
            membership_id=membership_id,
            expected_version=expected_version,
            target_status=MembershipStatus.REVOKED,
        )

    def _change_membership_status(
        self,
        principal: AuthenticatedPrincipal,
        *,
        membership_id: str,
        expected_version: int,
        target_status: MembershipStatus,
    ) -> OrganisationMembership:
        _validate_expected_version(expected_version)
        failure: _AccessFailure | None = None
        updated: OrganisationMembership | None = None
        try:
            with self._store.transaction() as connection:
                authority = self._identity._require_membership(connection, principal)
                actor_role = MembershipRole(str(authority["role"]))
                if actor_role not in {MembershipRole.OWNER, MembershipRole.ADMIN}:
                    raise _AccessFailure(
                        "CAPABILITY_NOT_GRANTED", principal.user_id, principal.org_id
                    )
                current = self._load_membership(
                    connection, principal.org_id, membership_id, principal.user_id
                )
                if current.user_id == principal.user_id:
                    raise _AccessFailure(
                        "SELF_MEMBERSHIP_CHANGE", principal.user_id, principal.org_id
                    )
                if actor_role is MembershipRole.ADMIN and current.role is not MembershipRole.MEMBER:
                    raise _AccessFailure("ADMIN_SCOPE_LIMITED", principal.user_id, principal.org_id)
                allowed = {
                    MembershipStatus.SUSPENDED: current.status is MembershipStatus.ACTIVE,
                    MembershipStatus.ACTIVE: current.status is MembershipStatus.SUSPENDED,
                    MembershipStatus.REVOKED: current.status
                    in {
                        MembershipStatus.PENDING,
                        MembershipStatus.ACTIVE,
                        MembershipStatus.SUSPENDED,
                    },
                }[target_status]
                if not allowed:
                    raise _AccessFailure(
                        "INVALID_MEMBERSHIP_TRANSITION", principal.user_id, principal.org_id
                    )
                if (
                    current.role is MembershipRole.OWNER
                    and current.status is MembershipStatus.ACTIVE
                    and target_status is not MembershipStatus.ACTIVE
                    and self._active_owner_count(connection, principal.org_id) <= 1
                ):
                    raise _AccessFailure(
                        "LAST_OWNER_PROTECTED", principal.user_id, principal.org_id
                    )
                self._update_membership(
                    connection,
                    current,
                    expected_version=expected_version,
                    status=target_status,
                    revoked_by_ref=principal.user_id
                    if target_status is MembershipStatus.REVOKED
                    else None,
                    revoked_at=utc_now() if target_status is MembershipStatus.REVOKED else None,
                )
                self._store._append_event(
                    connection,
                    org_id=principal.org_id,
                    actor_ref=principal.user_id,
                    event_type=f"MEMBERSHIP_{target_status.value}",
                    entity_type="organisation_membership",
                    entity_ref=current.membership_id,
                    correlation_id=new_id("cor"),
                    from_state=current.status.value,
                    to_state=target_status.value,
                )
                updated = self._load_membership(
                    connection, principal.org_id, membership_id, principal.user_id
                )
        except _AccessFailure as rejected:
            failure = rejected
        if failure is not None:
            self._identity._audit_access_failure(
                failure, capability=MembershipCapability.MANAGE_MEMBERSHIPS
            )
            raise AuthorizationDeniedError()
        if updated is None:
            raise RuntimeError("Membership status update completed without a result.")
        return updated

    def _deny_for_principal(
        self,
        principal: AuthenticatedPrincipal,
        reason_code: str,
        capability: MembershipCapability,
    ) -> None:
        actor_ref = (
            principal.user_id
            if isinstance(principal, AuthenticatedPrincipal) and principal._seal is _PRINCIPAL_SEAL
            else "anonymous"
        )
        org_id = (
            principal.org_id
            if isinstance(principal, AuthenticatedPrincipal) and principal._seal is _PRINCIPAL_SEAL
            else None
        )
        self._identity._audit_access_failure(
            _AccessFailure(reason_code, actor_ref, org_id), capability=capability
        )
        raise AuthorizationDeniedError()

    @staticmethod
    def _active_owner_count(connection: sqlite3.Connection, org_id: str) -> int:
        row = connection.execute(
            """SELECT count(*) AS owner_count FROM organisation_memberships
               WHERE org_id = ? AND role = 'OWNER' AND status = 'ACTIVE'""",
            (org_id,),
        ).fetchone()
        return int(row["owner_count"])

    @staticmethod
    def _load_membership(
        connection: sqlite3.Connection,
        org_id: str,
        membership_id: str,
        actor_ref: str,
    ) -> OrganisationMembership:
        row = connection.execute(
            """SELECT membership_id, org_id, user_id, role, status, can_approve_quotes,
                      granted_by_ref, created_at, updated_at, revoked_by_ref, revoked_at, version
               FROM organisation_memberships
               WHERE org_id = ? AND membership_id = ?""",
            (org_id, membership_id),
        ).fetchone()
        if row is None:
            raise _AccessFailure("TARGET_NOT_FOUND_OR_OUT_OF_SCOPE", actor_ref, org_id)
        return _membership_from_row(row)

    @staticmethod
    def _update_membership(
        connection: sqlite3.Connection,
        current: OrganisationMembership,
        *,
        expected_version: int,
        role: MembershipRole | None = None,
        status: MembershipStatus | None = None,
        can_approve_quotes: bool | None = None,
        revoked_by_ref: str | None = None,
        revoked_at: datetime | None = None,
    ) -> None:
        next_role = role or current.role
        next_status = status or current.status
        next_capability = (
            can_approve_quotes if can_approve_quotes is not None else current.can_approve_quotes
        )
        if next_role is not MembershipRole.MEMBER:
            next_capability = False
        updated_at = max(utc_now(), current.updated_at)
        cursor = connection.execute(
            """UPDATE organisation_memberships
               SET role = ?, status = ?, can_approve_quotes = ?, updated_at = ?,
                   revoked_by_ref = ?, revoked_at = ?, version = version + 1
               WHERE org_id = ? AND membership_id = ? AND version = ?""",
            (
                next_role.value,
                next_status.value,
                int(next_capability),
                _utc_text(updated_at),
                revoked_by_ref,
                _utc_text(revoked_at) if revoked_at is not None else None,
                current.org_id,
                current.membership_id,
                expected_version,
            ),
        )
        if cursor.rowcount != 1:
            raise OptimisticConcurrencyError("Membership changed; reload before retrying.")


def _validate_expected_version(version: int) -> None:
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise ValueError("expected_version must be a non-negative integer.")
