"""Small immutable domain types for the first Workora business workflow slice."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,15}_[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_SCOPE_BYTES = 64 * 1024
_MAX_SCOPE_DEPTH = 32


class DomainValidationError(ValueError):
    """A business-domain value failed validation."""


class InvalidRequestTransitionError(DomainValidationError):
    """A request cannot move from its current state to the requested state."""


class ProcessingPreference(StrEnum):
    """Customer processing preference; STANDARD is not AI-transfer authorisation."""

    STANDARD = "STANDARD"
    PRIVATE = "PRIVATE"


class RequestStatus(StrEnum):
    """Request lifecycle vocabulary from the controlled pilot contract."""

    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"
    TRIAGE = "TRIAGE"
    NEEDS_INFORMATION = "NEEDS_INFORMATION"
    QUOTED = "QUOTED"
    ACCEPTED = "ACCEPTED"
    INTAKE_PENDING = "INTAKE_PENDING"
    READY = "READY"
    PROCESSING = "PROCESSING"
    QUALITY_REVIEW = "QUALITY_REVIEW"
    REWORK_REQUIRED = "REWORK_REQUIRED"
    DELIVERY_READY = "DELIVERY_READY"
    DELIVERED = "DELIVERED"
    COMPLETED = "COMPLETED"
    ON_HOLD = "ON_HOLD"
    DECLINED = "DECLINED"
    CANCELLED = "CANCELLED"


class UserStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    DISABLED = "DISABLED"


class ExternalIdentityStatus(StrEnum):
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"


class OrganisationStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    CLOSED = "CLOSED"


class MembershipRole(StrEnum):
    OWNER = "OWNER"
    ADMIN = "ADMIN"
    MEMBER = "MEMBER"


class MembershipStatus(StrEnum):
    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    REVOKED = "REVOKED"


class MembershipCapability(StrEnum):
    VIEW_ORGANISATION = "VIEW_ORGANISATION"
    VIEW_MEMBERSHIPS = "VIEW_MEMBERSHIPS"
    MANAGE_MEMBERSHIPS = "MANAGE_MEMBERSHIPS"
    APPROVE_QUOTES = "APPROVE_QUOTES"


class OperatorCapability(StrEnum):
    SUSPEND_MEMBERSHIP = "SUSPEND_MEMBERSHIP"


class OperatorGrantStatus(StrEnum):
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"


class OperatorGrantReason(StrEnum):
    SECURITY_INCIDENT = "SECURITY_INCIDENT"


def new_id(prefix: str) -> str:
    """Generate a stable opaque UUID-based identifier with a display prefix."""
    if not re.fullmatch(r"[a-z][a-z0-9]{1,14}", prefix):
        raise DomainValidationError("Invalid identifier prefix.")
    return f"{prefix}_{uuid4().hex}"


def _validate_id(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise DomainValidationError(f"{field_name} must be a generated opaque identifier.")


def _validate_text(value: str, field_name: str, max_length: int = 200) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise DomainValidationError(
            f"{field_name} must be non-empty and at most {max_length} characters."
        )
    if "\x00" in value:
        raise DomainValidationError(f"{field_name} must not contain NUL.")


def _validate_utc(value: datetime, field_name: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise DomainValidationError(f"{field_name} must be a timezone-aware UTC datetime.")


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def canonical_scope(scope: Mapping[str, Any]) -> tuple[str, str]:
    """Return bounded canonical JSON and its SHA-256 fingerprint."""
    if not isinstance(scope, Mapping) or any(not isinstance(key, str) for key in scope):
        raise DomainValidationError("Request scope must be a JSON object with string keys.")
    try:
        _validate_json_depth(scope, 0)
        encoded = json.dumps(
            dict(scope), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except DomainValidationError:
        raise
    except (RecursionError, TypeError, ValueError) as exc:
        raise DomainValidationError("Request scope must contain only finite JSON values.") from exc
    payload = encoded.encode("utf-8")
    if len(payload) > _MAX_SCOPE_BYTES:
        raise DomainValidationError("Request scope exceeds the 64 KiB limit.")
    return encoded, hashlib.sha256(payload).hexdigest()


def _validate_json_depth(value: Any, depth: int) -> None:
    if depth > _MAX_SCOPE_DEPTH:
        raise DomainValidationError("Request scope exceeds the maximum nesting depth.")
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise DomainValidationError("Request scope must contain only string object keys.")
        for item in value.values():
            _validate_json_depth(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_json_depth(item, depth + 1)
    elif value is None or isinstance(value, (str, bool, int, float)):
        return
    else:
        raise DomainValidationError("Request scope must contain only finite JSON values.")


@dataclass(frozen=True, slots=True)
class Organisation:
    org_id: str
    tenant_id: str
    display_name: str
    created_at: datetime = field(default_factory=utc_now)
    status: OrganisationStatus = OrganisationStatus.ACTIVE
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.org_id, "org_id")
        _validate_text(self.tenant_id, "tenant_id", 128)
        _validate_text(self.display_name, "display_name", 160)
        _validate_utc(self.created_at, "created_at")
        if not isinstance(self.status, OrganisationStatus):
            raise DomainValidationError("status must be an OrganisationStatus value.")
        _validate_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise DomainValidationError("updated_at cannot precede created_at.")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


@dataclass(frozen=True, slots=True)
class WorkoraUser:
    user_id: str
    status: UserStatus = UserStatus.ACTIVE
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.user_id, "user_id")
        if not isinstance(self.status, UserStatus):
            raise DomainValidationError("status must be a UserStatus value.")
        _validate_utc(self.created_at, "created_at")
        _validate_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise DomainValidationError("updated_at cannot precede created_at.")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


@dataclass(frozen=True, slots=True)
class ExternalIdentity:
    identity_id: str
    user_id: str
    issuer: str
    subject: str
    email_verified: bool
    status: ExternalIdentityStatus = ExternalIdentityStatus.ACTIVE
    created_at: datetime = field(default_factory=utc_now)
    revoked_by_ref: str | None = None
    revoked_at: datetime | None = None
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.identity_id, "identity_id")
        _validate_id(self.user_id, "user_id")
        _validate_text(self.issuer, "issuer", 512)
        try:
            parsed_issuer = urlsplit(self.issuer)
        except ValueError as exc:
            raise DomainValidationError("issuer must be a valid HTTPS issuer URL.") from exc
        if (
            parsed_issuer.scheme != "https"
            or not parsed_issuer.netloc
            or parsed_issuer.username is not None
            or parsed_issuer.password is not None
            or parsed_issuer.query
            or parsed_issuer.fragment
        ):
            raise DomainValidationError("issuer must be an HTTPS issuer URL.")
        _validate_text(self.subject, "subject", 255)
        if any(ord(character) < 32 for character in self.subject):
            raise DomainValidationError("subject must not contain control characters.")
        if not isinstance(self.email_verified, bool):
            raise DomainValidationError("email_verified must be a boolean.")
        if not isinstance(self.status, ExternalIdentityStatus):
            raise DomainValidationError("status must be an ExternalIdentityStatus value.")
        _validate_utc(self.created_at, "created_at")
        if self.status is ExternalIdentityStatus.REVOKED:
            if self.revoked_by_ref is None or self.revoked_at is None:
                raise DomainValidationError("Revoked identities require revoker and timestamp.")
            _validate_text(self.revoked_by_ref, "revoked_by_ref", 128)
            _validate_utc(self.revoked_at, "revoked_at")
            if self.revoked_at < self.created_at:
                raise DomainValidationError("revoked_at cannot precede created_at.")
        elif self.revoked_by_ref is not None or self.revoked_at is not None:
            raise DomainValidationError("Only revoked identities may have revocation details.")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


@dataclass(frozen=True, slots=True)
class OrganisationMembership:
    membership_id: str
    org_id: str
    user_id: str
    role: MembershipRole
    status: MembershipStatus
    granted_by_ref: str
    can_approve_quotes: bool = False
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    revoked_by_ref: str | None = None
    revoked_at: datetime | None = None
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.membership_id, "membership_id")
        _validate_id(self.org_id, "org_id")
        _validate_id(self.user_id, "user_id")
        if not isinstance(self.role, MembershipRole):
            raise DomainValidationError("role must be a MembershipRole value.")
        if not isinstance(self.status, MembershipStatus):
            raise DomainValidationError("status must be a MembershipStatus value.")
        _validate_text(self.granted_by_ref, "granted_by_ref", 128)
        if not isinstance(self.can_approve_quotes, bool):
            raise DomainValidationError("can_approve_quotes must be a boolean.")
        if self.can_approve_quotes and self.role is not MembershipRole.MEMBER:
            raise DomainValidationError("can_approve_quotes is a member-only capability.")
        _validate_utc(self.created_at, "created_at")
        _validate_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise DomainValidationError("updated_at cannot precede created_at.")
        if self.status is MembershipStatus.REVOKED:
            if self.revoked_by_ref is None or self.revoked_at is None:
                raise DomainValidationError("Revoked memberships require revoker and timestamp.")
            _validate_text(self.revoked_by_ref, "revoked_by_ref", 128)
            _validate_utc(self.revoked_at, "revoked_at")
            if self.revoked_at < self.created_at:
                raise DomainValidationError("revoked_at cannot precede created_at.")
        elif self.revoked_by_ref is not None or self.revoked_at is not None:
            raise DomainValidationError("Only revoked memberships may have revocation details.")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


@dataclass(frozen=True, slots=True)
class OperatorAccessGrant:
    grant_id: str
    operator_user_id: str
    org_id: str
    capability: OperatorCapability
    granted_by_ref: str
    reason: OperatorGrantReason
    status: OperatorGrantStatus = OperatorGrantStatus.ACTIVE
    created_at: datetime = field(default_factory=utc_now)
    revoked_by_ref: str | None = None
    revoked_at: datetime | None = None

    def __post_init__(self) -> None:
        _validate_id(self.grant_id, "grant_id")
        _validate_id(self.operator_user_id, "operator_user_id")
        _validate_id(self.org_id, "org_id")
        if not isinstance(self.capability, OperatorCapability):
            raise DomainValidationError("capability must be an OperatorCapability value.")
        _validate_text(self.granted_by_ref, "granted_by_ref", 128)
        if not isinstance(self.reason, OperatorGrantReason):
            raise DomainValidationError("reason must be an OperatorGrantReason value.")
        if not isinstance(self.status, OperatorGrantStatus):
            raise DomainValidationError("status must be an OperatorGrantStatus value.")
        _validate_utc(self.created_at, "created_at")
        revoked_at = self.revoked_at
        if self.status is OperatorGrantStatus.REVOKED:
            if self.revoked_by_ref is None or revoked_at is None:
                raise DomainValidationError("Revoked grants require revoker and timestamp.")
            _validate_text(self.revoked_by_ref, "revoked_by_ref", 128)
            _validate_utc(revoked_at, "revoked_at")
            if revoked_at < self.created_at:
                raise DomainValidationError("revoked_at cannot precede created_at.")
        elif self.revoked_by_ref is not None or revoked_at is not None:
            raise DomainValidationError("Only revoked grants may have revocation details.")


@dataclass(frozen=True, slots=True)
class MembershipReference:
    """Legacy metadata reference; authorization is provided by the identity boundary."""

    membership_id: str
    org_id: str
    actor_ref: str
    role_ref: str
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _validate_id(self.membership_id, "membership_id")
        _validate_id(self.org_id, "org_id")
        _validate_text(self.actor_ref, "actor_ref", 128)
        _validate_text(self.role_ref, "role_ref", 64)
        _validate_utc(self.created_at, "created_at")


@dataclass(frozen=True, slots=True)
class RequestScopeVersion:
    request_id: str
    org_id: str
    scope_version: int
    configuration_version: str
    scope_json: str
    scope_sha256: str
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _validate_id(self.request_id, "request_id")
        _validate_id(self.org_id, "org_id")
        if (
            not isinstance(self.scope_version, int)
            or isinstance(self.scope_version, bool)
            or self.scope_version < 1
        ):
            raise DomainValidationError("scope_version must be a positive integer.")
        _validate_text(self.configuration_version, "configuration_version", 96)
        _validate_text(self.scope_json, "scope_json", _MAX_SCOPE_BYTES)
        if not _SHA256_RE.fullmatch(self.scope_sha256):
            raise DomainValidationError("scope_sha256 must be a lowercase SHA-256 digest.")
        try:
            parsed_scope = json.loads(self.scope_json)
            canonical_json, digest = canonical_scope(parsed_scope)
        except (json.JSONDecodeError, DomainValidationError) as exc:
            raise DomainValidationError("scope_json must be canonical JSON.") from exc
        if canonical_json != self.scope_json:
            raise DomainValidationError("scope_json must use canonical JSON encoding.")
        if digest != self.scope_sha256:
            raise DomainValidationError(
                "scope_json and scope_sha256 must describe the same canonical scope."
            )
        _validate_utc(self.created_at, "created_at")


@dataclass(frozen=True, slots=True)
class ServiceRequest:
    request_id: str
    org_id: str
    requester_ref: str
    service_code: str
    status: RequestStatus
    scope_version: int
    configuration_version: str
    processing_preference: ProcessingPreference
    processing_policy_version: str
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.request_id, "request_id")
        _validate_id(self.org_id, "org_id")
        _validate_text(self.requester_ref, "requester_ref", 128)
        if self.service_code != "DPC":
            raise DomainValidationError("P1.9.2 supports only the DPC service code.")
        if not isinstance(self.status, RequestStatus):
            raise DomainValidationError("status must be a RequestStatus value.")
        if not isinstance(self.processing_preference, ProcessingPreference):
            raise DomainValidationError("processing_preference must be STANDARD or PRIVATE.")
        if (
            not isinstance(self.scope_version, int)
            or isinstance(self.scope_version, bool)
            or self.scope_version < 1
        ):
            raise DomainValidationError("scope_version must be a positive integer.")
        _validate_text(self.configuration_version, "configuration_version", 96)
        _validate_text(self.processing_policy_version, "processing_policy_version", 96)
        _validate_utc(self.created_at, "created_at")
        _validate_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise DomainValidationError("updated_at cannot precede created_at.")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


@dataclass(frozen=True, slots=True)
class CustomerApproval:
    approval_id: str
    org_id: str
    request_id: str
    scope_version: int
    scope_sha256: str
    terms_version: str
    terms_sha256: str
    actor_ref: str
    accepted: bool
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _validate_id(self.approval_id, "approval_id")
        _validate_id(self.org_id, "org_id")
        _validate_id(self.request_id, "request_id")
        if (
            not isinstance(self.scope_version, int)
            or isinstance(self.scope_version, bool)
            or self.scope_version < 1
        ):
            raise DomainValidationError("scope_version must be a positive integer.")
        if not _SHA256_RE.fullmatch(self.scope_sha256) or not _SHA256_RE.fullmatch(
            self.terms_sha256
        ):
            raise DomainValidationError(
                "Approval scope and terms must use lowercase SHA-256 digests."
            )
        _validate_text(self.terms_version, "terms_version", 96)
        _validate_text(self.actor_ref, "actor_ref", 128)
        if not isinstance(self.accepted, bool):
            raise DomainValidationError("accepted must be a boolean.")
        _validate_utc(self.created_at, "created_at")


@dataclass(frozen=True, slots=True)
class InputFileReference:
    """Metadata reference only; no upload bytes or filesystem path is stored here."""

    file_id: str
    org_id: str
    request_id: str
    storage_ref: str
    display_name: str
    detected_format: str
    size_bytes: int
    sha256: str
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _validate_id(self.file_id, "file_id")
        _validate_id(self.org_id, "org_id")
        _validate_id(self.request_id, "request_id")
        _validate_text(self.storage_ref, "storage_ref", 160)
        if "/" in self.storage_ref or "\\" in self.storage_ref or self.storage_ref in {".", ".."}:
            raise DomainValidationError("storage_ref must be opaque and must not be a path.")
        _validate_text(self.display_name, "display_name", 255)
        if any(character in self.display_name for character in ("/", "\\")) or any(
            ord(character) < 32 for character in self.display_name
        ):
            raise DomainValidationError("display_name must be a safe filename, not a path.")
        _validate_text(self.detected_format, "detected_format", 32)
        if (
            not isinstance(self.size_bytes, int)
            or isinstance(self.size_bytes, bool)
            or self.size_bytes < 0
        ):
            raise DomainValidationError("size_bytes must be a non-negative integer.")
        if not _SHA256_RE.fullmatch(self.sha256):
            raise DomainValidationError("sha256 must be a lowercase SHA-256 digest.")
        _validate_utc(self.created_at, "created_at")


@dataclass(frozen=True, slots=True)
class ProcessingJobReference:
    """Link to a separate engine job; it is never the business request itself."""

    job_ref: str
    org_id: str
    request_id: str
    scope_version: int
    configuration_version: str
    engine_tenant_id: str
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _validate_id(self.job_ref, "job_ref")
        _validate_id(self.org_id, "org_id")
        _validate_id(self.request_id, "request_id")
        if (
            not isinstance(self.scope_version, int)
            or isinstance(self.scope_version, bool)
            or self.scope_version < 1
        ):
            raise DomainValidationError("scope_version must be a positive integer.")
        _validate_text(self.configuration_version, "configuration_version", 96)
        _validate_text(self.engine_tenant_id, "engine_tenant_id", 128)
        _validate_utc(self.created_at, "created_at")


class QuarantineUploadStatus(StrEnum):
    """Fail-closed states for intake content that has not been promoted."""

    RECEIVING = "RECEIVING"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    SCAN_PENDING = "SCAN_PENDING"
    SCANNING = "SCANNING"
    SCAN_CLEAN = "SCAN_CLEAN"
    SCAN_FAILED = "SCAN_FAILED"
    REJECTED = "REJECTED"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


@dataclass(frozen=True, slots=True)
class QuarantineUpload:
    """Metadata for tenant-bound quarantine content; never an engine input reference."""

    upload_id: str
    org_id: str
    request_id: str
    storage_ref: str
    declared_extension: str
    status: QuarantineUploadStatus
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    retention_policy_version: str
    size_bytes: int = 0
    sha256: str | None = None
    detected_format: str | None = None
    failure_code: str | None = None
    scanner_name: str | None = None
    scanner_version: str | None = None
    signature_version: str | None = None
    scanned_sha256: str | None = None
    scanned_size_bytes: int | None = None
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.upload_id, "upload_id")
        _validate_id(self.org_id, "org_id")
        _validate_id(self.request_id, "request_id")
        _validate_text(self.storage_ref, "storage_ref", 160)
        if (
            "/" in self.storage_ref
            or "\\" in self.storage_ref
            or self.storage_ref != self.upload_id
        ):
            raise DomainValidationError("storage_ref must be the opaque upload identifier.")
        if self.declared_extension not in {
            ".csv",
            ".xlsx",
            ".pdf",
            ".jpg",
            ".jpeg",
            ".png",
            ".tif",
            ".tiff",
        }:
            raise DomainValidationError("declared_extension is not an approved intake extension.")
        if not isinstance(self.status, QuarantineUploadStatus):
            raise DomainValidationError("status must be a QuarantineUploadStatus value.")
        if (
            not isinstance(self.size_bytes, int)
            or isinstance(self.size_bytes, bool)
            or self.size_bytes < 0
        ):
            raise DomainValidationError("size_bytes must be a non-negative integer.")
        for field_name, digest in (
            ("sha256", self.sha256),
            ("scanned_sha256", self.scanned_sha256),
        ):
            if digest is not None and not _SHA256_RE.fullmatch(digest):
                raise DomainValidationError(f"{field_name} must be a lowercase SHA-256 digest.")
        if self.detected_format is not None and self.detected_format not in {
            "csv",
            "xlsx",
            "pdf",
            "jpeg",
            "png",
            "tiff",
        }:
            raise DomainValidationError("detected_format is not an approved intake format.")
        if self.failure_code is not None and not re.fullmatch(
            r"[A-Z][A-Z0-9_]{0,63}", self.failure_code
        ):
            raise DomainValidationError("failure_code must be a bounded safe reason code.")
        for field_name, value in (
            ("scanner_name", self.scanner_name),
            ("scanner_version", self.scanner_version),
            ("signature_version", self.signature_version),
        ):
            if value is not None:
                _validate_text(value, field_name, 128)
        if self.scanned_size_bytes is not None and (
            not isinstance(self.scanned_size_bytes, int)
            or isinstance(self.scanned_size_bytes, bool)
            or self.scanned_size_bytes < 0
        ):
            raise DomainValidationError("scanned_size_bytes must be a non-negative integer.")
        if self.status in {
            QuarantineUploadStatus.SCAN_PENDING,
            QuarantineUploadStatus.SCANNING,
            QuarantineUploadStatus.SCAN_CLEAN,
            QuarantineUploadStatus.SCAN_FAILED,
        } and (self.sha256 is None or self.size_bytes < 1):
            raise DomainValidationError("Scannable uploads require a non-empty hash and size.")
        if self.status is QuarantineUploadStatus.SCAN_CLEAN and (
            self.scanned_sha256 != self.sha256
            or self.scanned_size_bytes != self.size_bytes
            or self.scanner_name is None
            or self.scanner_version is None
            or self.signature_version is None
        ):
            raise DomainValidationError(
                "A clean scan must identify the exact content and scanner versions."
            )
        _validate_utc(self.created_at, "created_at")
        _validate_utc(self.updated_at, "updated_at")
        _validate_utc(self.expires_at, "expires_at")
        if self.updated_at < self.created_at or self.expires_at <= self.created_at:
            raise DomainValidationError("Upload timestamps are inconsistent.")
        _validate_text(self.retention_policy_version, "retention_policy_version", 96)
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


class RetentionDataCategory(StrEnum):
    """Data categories covered by the P1.9.7 control model."""

    REQUEST = "REQUEST"
    QUARANTINE = "QUARANTINE"
    SOURCE = "SOURCE"
    INTERMEDIATE = "INTERMEDIATE"
    OUTPUT = "OUTPUT"
    DELIVERY = "DELIVERY"
    AUDIT = "AUDIT"
    BACKUP = "BACKUP"


class RetentionStartEvent(StrEnum):
    """Explicit event from which a retention duration starts."""

    POLICY_EFFECTIVE = "POLICY_EFFECTIVE"
    REQUEST_SUBMITTED = "REQUEST_SUBMITTED"
    REQUEST_COMPLETED = "REQUEST_COMPLETED"
    DELIVERY_COMPLETED = "DELIVERY_COMPLETED"
    REJECTION_COMPLETED = "REJECTION_COMPLETED"


class RetentionPolicyStatus(StrEnum):
    """Policy lifecycle; UNCONFIGURED is a supported, non-active state."""

    UNCONFIGURED = "UNCONFIGURED"
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    SUPERSEDED = "SUPERSEDED"
    RETIRED = "RETIRED"


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    policy_id: str
    org_id: str
    policy_version: int
    data_category: RetentionDataCategory
    retention_days: int | None
    start_event: RetentionStartEvent | None
    status: RetentionPolicyStatus
    effective_at: datetime | None
    idempotency_key_hash: str
    supersedes_policy_id: str | None = None
    audit_ref: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.policy_id, "policy_id")
        _validate_id(self.org_id, "org_id")
        if (
            not isinstance(self.policy_version, int)
            or isinstance(self.policy_version, bool)
            or self.policy_version < 1
        ):
            raise DomainValidationError("policy_version must be a positive integer.")
        if not isinstance(self.data_category, RetentionDataCategory):
            raise DomainValidationError("data_category must be a RetentionDataCategory.")
        if self.retention_days is not None and (
            not isinstance(self.retention_days, int)
            or isinstance(self.retention_days, bool)
            or self.retention_days < 1
        ):
            raise DomainValidationError("retention_days must be positive or explicitly null.")
        if self.start_event is not None and not isinstance(self.start_event, RetentionStartEvent):
            raise DomainValidationError("start_event must be a RetentionStartEvent.")
        if not isinstance(self.status, RetentionPolicyStatus):
            raise DomainValidationError("status must be a RetentionPolicyStatus.")
        if self.status is RetentionPolicyStatus.UNCONFIGURED:
            if self.retention_days is not None or self.start_event is not None:
                raise DomainValidationError(
                    "An unconfigured retention policy cannot contain duration or start event."
                )
        elif self.retention_days is None or self.start_event is None:
            raise DomainValidationError("Configured policies require duration and start event.")
        if self.supersedes_policy_id is not None:
            _validate_id(self.supersedes_policy_id, "supersedes_policy_id")
        if self.effective_at is not None:
            _validate_utc(self.effective_at, "effective_at")
        if self.status is RetentionPolicyStatus.ACTIVE and self.effective_at is None:
            raise DomainValidationError("Active retention policies require effective_at.")
        if not _SHA256_RE.fullmatch(self.idempotency_key_hash):
            raise DomainValidationError("idempotency_key_hash must be a lowercase SHA-256 digest.")
        if self.audit_ref is not None:
            _validate_text(self.audit_ref, "audit_ref", 128)
        _validate_utc(self.created_at, "created_at")
        _validate_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise DomainValidationError("updated_at cannot precede created_at.")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


class DeletionReason(StrEnum):
    CUSTOMER_REQUEST = "CUSTOMER_REQUEST"
    RETENTION_EXPIRY = "RETENTION_EXPIRY"
    INCIDENT = "INCIDENT"
    SECURITY = "SECURITY"
    POLICY = "POLICY"


class DeletionTombstoneStatus(StrEnum):
    PENDING = "PENDING"
    DELETING = "DELETING"
    PARTIAL = "PARTIAL"
    BACKUP_EXPIRY_PENDING = "BACKUP_EXPIRY_PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True, slots=True)
class DeletionTombstone:
    tombstone_id: str
    org_id: str
    target_ref: str
    data_category: RetentionDataCategory
    deletion_reason: DeletionReason
    status: DeletionTombstoneStatus
    authorizing_actor_ref: str | None
    correlation_id: str
    idempotency_key_hash: str
    outstanding_backup_copies: int = 0
    backup_expiry_at: datetime | None = None
    audit_ref: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.tombstone_id, "tombstone_id")
        _validate_id(self.org_id, "org_id")
        _validate_id(self.target_ref, "target_ref")
        if not isinstance(self.data_category, RetentionDataCategory):
            raise DomainValidationError("data_category must be a RetentionDataCategory.")
        if not isinstance(self.deletion_reason, DeletionReason):
            raise DomainValidationError("deletion_reason must be a DeletionReason.")
        if not isinstance(self.status, DeletionTombstoneStatus):
            raise DomainValidationError("status must be a DeletionTombstoneStatus.")
        if self.authorizing_actor_ref is not None:
            _validate_text(self.authorizing_actor_ref, "authorizing_actor_ref", 128)
        _validate_text(self.correlation_id, "correlation_id", 128)
        if not _SHA256_RE.fullmatch(self.idempotency_key_hash):
            raise DomainValidationError("idempotency_key_hash must be a lowercase SHA-256 digest.")
        if (
            not isinstance(self.outstanding_backup_copies, int)
            or isinstance(self.outstanding_backup_copies, bool)
            or self.outstanding_backup_copies < 0
        ):
            raise DomainValidationError("outstanding_backup_copies must be non-negative.")
        if self.backup_expiry_at is not None:
            _validate_utc(self.backup_expiry_at, "backup_expiry_at")
            if self.backup_expiry_at < self.created_at:
                raise DomainValidationError("backup_expiry_at cannot precede created_at.")
        if self.audit_ref is not None:
            _validate_text(self.audit_ref, "audit_ref", 128)
        _validate_utc(self.created_at, "created_at")
        _validate_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise DomainValidationError("updated_at cannot precede created_at.")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


class SnapshotStatus(StrEnum):
    STAGING = "STAGING"
    VERIFIED = "VERIFIED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class CoordinatedSnapshot:
    snapshot_id: str
    org_id: str
    tenant_id: str
    actor_ref: str
    epoch: str
    status: SnapshotStatus
    manifest_sha256: str | None
    database_sha256: str | None
    object_count: int
    total_size_bytes: int
    audit_ref: str | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.snapshot_id, "snapshot_id")
        _validate_id(self.org_id, "org_id")
        _validate_text(self.tenant_id, "tenant_id", 128)
        _validate_text(self.actor_ref, "actor_ref", 128)
        _validate_text(self.epoch, "epoch", 128)
        if not isinstance(self.status, SnapshotStatus):
            raise DomainValidationError("status must be a SnapshotStatus.")
        for name, digest in (
            ("manifest_sha256", self.manifest_sha256),
            ("database_sha256", self.database_sha256),
        ):
            if digest is not None and not _SHA256_RE.fullmatch(digest):
                raise DomainValidationError(f"{name} must be a lowercase SHA-256 digest.")
        if (
            not isinstance(self.object_count, int)
            or isinstance(self.object_count, bool)
            or self.object_count < 0
        ):
            raise DomainValidationError("object_count must be non-negative.")
        if (
            not isinstance(self.total_size_bytes, int)
            or isinstance(self.total_size_bytes, bool)
            or self.total_size_bytes < 0
        ):
            raise DomainValidationError("total_size_bytes must be non-negative.")
        if self.audit_ref is not None:
            _validate_text(self.audit_ref, "audit_ref", 128)
        _validate_utc(self.created_at, "created_at")
        _validate_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise DomainValidationError("updated_at cannot precede created_at.")
        if self.completed_at is not None:
            _validate_utc(self.completed_at, "completed_at")
            if self.completed_at < self.created_at:
                raise DomainValidationError("completed_at cannot precede created_at.")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


class HoldReasonCategory(StrEnum):
    LEGAL = "LEGAL"
    INCIDENT = "INCIDENT"
    SECURITY_INVESTIGATION = "SECURITY_INVESTIGATION"


class HoldStatus(StrEnum):
    ACTIVE = "ACTIVE"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"


@dataclass(frozen=True, slots=True)
class DataHold:
    hold_id: str
    org_id: str
    target_refs: tuple[str, ...]
    data_category: RetentionDataCategory
    reason_category: HoldReasonCategory
    status: HoldStatus
    authorizing_actor_ref: str
    correlation_id: str
    idempotency_key_hash: str
    created_at: datetime
    updated_at: datetime
    released_at: datetime | None = None
    released_actor_ref: str | None = None
    audit_ref: str | None = None
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.hold_id, "hold_id")
        _validate_id(self.org_id, "org_id")
        if not isinstance(self.target_refs, tuple) or not self.target_refs:
            raise DomainValidationError("target_refs must be a non-empty tuple.")
        if len(self.target_refs) > 128:
            raise DomainValidationError("target_refs must contain at most 128 references.")
        if len(set(self.target_refs)) != len(self.target_refs):
            raise DomainValidationError("target_refs must not contain duplicates.")
        for target_ref in self.target_refs:
            _validate_id(target_ref, "target_ref")
        if not isinstance(self.data_category, RetentionDataCategory):
            raise DomainValidationError("data_category must be a RetentionDataCategory.")
        if not isinstance(self.reason_category, HoldReasonCategory):
            raise DomainValidationError("reason_category must be a HoldReasonCategory.")
        if not isinstance(self.status, HoldStatus):
            raise DomainValidationError("status must be a HoldStatus.")
        _validate_text(self.authorizing_actor_ref, "authorizing_actor_ref", 128)
        _validate_text(self.correlation_id, "correlation_id", 128)
        if not _SHA256_RE.fullmatch(self.idempotency_key_hash):
            raise DomainValidationError("idempotency_key_hash must be a lowercase SHA-256 digest.")
        _validate_utc(self.created_at, "created_at")
        _validate_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise DomainValidationError("updated_at cannot precede created_at.")
        if self.released_at is not None:
            _validate_utc(self.released_at, "released_at")
            if self.released_at < self.created_at:
                raise DomainValidationError("released_at cannot precede created_at.")
        if self.released_actor_ref is not None:
            _validate_text(self.released_actor_ref, "released_actor_ref", 128)
        if self.status is HoldStatus.RELEASED and (
            self.released_at is None or self.released_actor_ref is None
        ):
            raise DomainValidationError("Released holds require release metadata.")
        if self.audit_ref is not None:
            _validate_text(self.audit_ref, "audit_ref", 128)
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


class RecoveryIntentState(StrEnum):
    """Durable state for reconciling a database/filesystem side effect."""

    PREPARED = "PREPARED"
    FILESYSTEM_APPLIED = "FILESYSTEM_APPLIED"
    COMPLETED = "COMPLETED"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


@dataclass(frozen=True, slots=True)
class RecoveryIntent:
    """Hash-bound cross-store intent; refs are opaque and never filesystem paths."""

    intent_id: str
    org_id: str
    operation: str
    aggregate_ref: str
    idempotency_key_hash: str
    expected_sha256: str
    source_ref: str | None = None
    destination_ref: str | None = None
    state: RecoveryIntentState = RecoveryIntentState.PREPARED
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 0

    def __post_init__(self) -> None:
        _validate_id(self.intent_id, "intent_id")
        _validate_id(self.org_id, "org_id")
        _validate_text(self.operation, "operation", 64)
        if self.operation not in {"FILE_PROMOTION", "ENGINE_EXECUTION", "DELIVERY_PUBLICATION"}:
            raise DomainValidationError("operation is not a supported recovery-intent type.")
        _validate_text(self.aggregate_ref, "aggregate_ref", 160)
        if not _SHA256_RE.fullmatch(self.idempotency_key_hash):
            raise DomainValidationError("idempotency_key_hash must be a lowercase SHA-256 digest.")
        if not _SHA256_RE.fullmatch(self.expected_sha256):
            raise DomainValidationError("expected_sha256 must be a lowercase SHA-256 digest.")
        for name, value in (
            ("source_ref", self.source_ref),
            ("destination_ref", self.destination_ref),
        ):
            if value is not None:
                _validate_text(value, name, 160)
                if "/" in value or "\\" in value or value in {".", ".."}:
                    raise DomainValidationError(f"{name} must be an opaque reference, not a path.")
        if self.operation == "FILE_PROMOTION" and (
            self.source_ref is None or self.destination_ref is None
        ):
            raise DomainValidationError(
                "File promotion intents require opaque source and destination refs."
            )
        if not isinstance(self.state, RecoveryIntentState):
            raise DomainValidationError("state must be a RecoveryIntentState value.")
        _validate_utc(self.created_at, "created_at")
        _validate_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise DomainValidationError("updated_at cannot precede created_at.")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


class DpcExecutionState(StrEnum):
    """Application lifecycle for one bounded DPC execution."""

    ACCEPTED = "ACCEPTED"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    HUMAN_REVIEW_REQUIRED = "HUMAN_REVIEW_REQUIRED"
    QA_REJECTED = "QA_REJECTED"
    DELIVERY_PENDING = "DELIVERY_PENDING"
    DELIVERED = "DELIVERED"


class DpcQaStatus(StrEnum):
    PASSED = "PASS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    REJECTED = "REJECTED"


class DpcReviewReason(StrEnum):
    AMBIGUOUS_MAPPING = "AMBIGUOUS_MAPPING"
    DUPLICATE_BUSINESS_KEY = "DUPLICATE_BUSINESS_KEY"
    UNSUPPORTED_CURRENCY = "UNSUPPORTED_CURRENCY"
    INVALID_INPUT = "INVALID_INPUT"
    QUALITY_WARNING = "QUALITY_WARNING"
    EXCEPTION_PRESENT = "EXCEPTION_PRESENT"
    ROW_COUNT_MISMATCH = "ROW_COUNT_MISMATCH"
    OUTPUT_INTEGRITY = "OUTPUT_INTEGRITY"


class DpcReviewDecisionType(StrEnum):
    APPROVE_FOR_DELIVERY = "APPROVE_FOR_DELIVERY"
    REJECT = "REJECT"


class DpcReviewDecisionReason(StrEnum):
    ACCEPTED_AFTER_REVIEW = "ACCEPTED_AFTER_REVIEW"
    REJECTED_UNRESOLVED = "REJECTED_UNRESOLVED"


@dataclass(frozen=True, slots=True)
class DpcExecution:
    """Tenant-owned metadata; never contains source rows or raw filesystem paths."""

    execution_id: str
    org_id: str
    request_id: str
    actor_ref: str
    offer_version: str
    configuration_fingerprint: str
    input_manifest_sha256: str
    idempotency_key_hash: str
    request_sha256: str
    engine_job_id: str
    engine_execution_id: str
    output_manifest_key: str | None = None
    state: DpcExecutionState = DpcExecutionState.ACCEPTED
    retry_of_execution_id: str | None = None
    input_file_count: int | None = None
    input_bytes: int | None = None
    input_record_count: int | None = None
    output_record_count: int | None = None
    exception_count: int | None = None
    qa_status: DpcQaStatus | None = None
    failure_code: str | None = None
    delivery_id: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 0

    def __post_init__(self) -> None:
        for field_name, value in (
            ("execution_id", self.execution_id),
            ("org_id", self.org_id),
            ("request_id", self.request_id),
            ("engine_job_id", self.engine_job_id),
            ("engine_execution_id", self.engine_execution_id),
        ):
            _validate_id(value, field_name)
        if self.retry_of_execution_id is not None:
            _validate_id(self.retry_of_execution_id, "retry_of_execution_id")
        if self.output_manifest_key is not None and self.output_manifest_key != (
            f"outputs/{self.engine_job_id}/{self.engine_execution_id}/pipeline/"
            "pipeline_manifest.json"
        ):
            raise DomainValidationError("output_manifest_key is not the generated tenant key.")
        _validate_text(self.actor_ref, "actor_ref", 128)
        _validate_text(self.offer_version, "offer_version", 96)
        for field_name, value in (
            ("configuration_fingerprint", self.configuration_fingerprint),
            ("input_manifest_sha256", self.input_manifest_sha256),
            ("idempotency_key_hash", self.idempotency_key_hash),
            ("request_sha256", self.request_sha256),
        ):
            if not _SHA256_RE.fullmatch(value):
                raise DomainValidationError(f"{field_name} must be a lowercase SHA-256 digest.")
        if not isinstance(self.state, DpcExecutionState):
            raise DomainValidationError("state must be a DpcExecutionState value.")
        if self.qa_status is not None and not isinstance(self.qa_status, DpcQaStatus):
            raise DomainValidationError("qa_status must be a DpcQaStatus value.")
        qa_counts = (
            self.input_file_count,
            self.input_bytes,
            self.input_record_count,
            self.output_record_count,
            self.exception_count,
        )
        if (self.qa_status is None) != all(value is None for value in qa_counts):
            raise DomainValidationError("QA status and QA counts must be recorded together.")
        for count_name, count_value in zip(
            (
                "input_file_count",
                "input_bytes",
                "input_record_count",
                "output_record_count",
                "exception_count",
            ),
            qa_counts,
            strict=True,
        ):
            if count_value is not None and (
                not isinstance(count_value, int) or isinstance(count_value, bool) or count_value < 0
            ):
                raise DomainValidationError(f"{count_name} must be a non-negative integer.")
        if self.qa_status is not None and (self.input_file_count == 0 or self.input_bytes == 0):
            raise DomainValidationError("A completed QA record must include non-empty inputs.")
        if self.failure_code is not None and not re.fullmatch(
            r"[A-Z][A-Z0-9_]{0,63}", self.failure_code
        ):
            raise DomainValidationError("failure_code must be a safe uppercase reason code.")
        if self.delivery_id is not None:
            _validate_text(self.delivery_id, "delivery_id", 160)
            if "/" in self.delivery_id or "\\" in self.delivery_id:
                raise DomainValidationError("delivery_id must be an opaque reference.")
        _validate_utc(self.created_at, "created_at")
        _validate_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise DomainValidationError("updated_at cannot precede created_at.")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise DomainValidationError("version must be a non-negative integer.")


@dataclass(frozen=True, slots=True)
class DpcReviewFinding:
    """Sanitized review reference; source values and filenames are deliberately excluded."""

    finding_id: str
    org_id: str
    execution_id: str
    reason: DpcReviewReason
    exception_ref: str
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _validate_id(self.finding_id, "finding_id")
        _validate_id(self.org_id, "org_id")
        _validate_id(self.execution_id, "execution_id")
        if not isinstance(self.reason, DpcReviewReason):
            raise DomainValidationError("reason must be a DpcReviewReason value.")
        if not _SHA256_RE.fullmatch(self.exception_ref):
            raise DomainValidationError("exception_ref must be a lowercase SHA-256 digest.")
        _validate_utc(self.created_at, "created_at")


@dataclass(frozen=True, slots=True)
class DpcReviewDecision:
    """Append-only internal review outcome; it is not customer approval."""

    decision_id: str
    org_id: str
    execution_id: str
    actor_ref: str
    decision: DpcReviewDecisionType
    reason: DpcReviewDecisionReason
    exception_refs: tuple[str, ...]
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _validate_id(self.decision_id, "decision_id")
        _validate_id(self.org_id, "org_id")
        _validate_id(self.execution_id, "execution_id")
        _validate_text(self.actor_ref, "actor_ref", 128)
        if not isinstance(self.decision, DpcReviewDecisionType):
            raise DomainValidationError("decision must be a DpcReviewDecisionType value.")
        if not isinstance(self.reason, DpcReviewDecisionReason):
            raise DomainValidationError("reason must be a DpcReviewDecisionReason value.")
        if not self.exception_refs or len(set(self.exception_refs)) != len(self.exception_refs):
            raise DomainValidationError("A review decision must reference unique findings.")
        if any(not _SHA256_RE.fullmatch(value) for value in self.exception_refs):
            raise DomainValidationError("Review references must be lowercase SHA-256 digests.")
        _validate_utc(self.created_at, "created_at")
