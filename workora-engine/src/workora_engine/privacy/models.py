"""Core immutable data models for Workora Privacy Foundation (P1)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.models import canonical_sha256, utc_now

PRIVACY_POLICY_SCHEMA_VERSION: Final[str] = "privacy.policy.v1"
CONSENT_SCHEMA_VERSION: Final[str] = "privacy.consent.v1"


class ProcessingMode(StrEnum):
    """Data-processing privacy modes defined in WORKORA-PRIVACY-001."""

    PRIVATE_NO_EXTERNAL_AI = "PRIVATE_NO_EXTERNAL_AI"
    AI_ASSISTED_OPT_IN = "AI_ASSISTED_OPT_IN"


class DataClassification(StrEnum):
    """Platform-wide 4-tier data sensitivity classification."""

    PUBLIC = "PUBLIC"
    INTERNAL = "INTERNAL"
    CONFIDENTIAL = "CONFIDENTIAL"
    RESTRICTED = "RESTRICTED"


DATA_CLASSIFICATION_RANK: Final[dict[DataClassification, int]] = {
    DataClassification.PUBLIC: 0,
    DataClassification.INTERNAL: 1,
    DataClassification.CONFIDENTIAL: 2,
    DataClassification.RESTRICTED: 3,
}


class PrivacyPolicyLevel(StrEnum):
    """Inheritance hierarchy for privacy policies (most restrictive wins)."""

    ORGANISATION = "ORGANISATION"
    CUSTOMER = "CUSTOMER"
    SERVICE = "SERVICE"
    JOB = "JOB"


class ConsentStatus(StrEnum):
    """Lifecycle status of an explicit customer consent record."""

    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"


class AiTaskPurpose(StrEnum):
    """Enumerated AI-assisted processing purposes requiring explicit consent."""

    SCHEMA_MAPPING_SUGGESTION = "SCHEMA_MAPPING_SUGGESTION"
    DOCUMENT_FIELD_ASSIST = "DOCUMENT_FIELD_ASSIST"
    REPORT_NARRATIVE_SUMMARY = "REPORT_NARRATIVE_SUMMARY"
    CLOUD_OCR_PROCESSING = "CLOUD_OCR_PROCESSING"


def new_policy_id() -> str:
    return f"ppol_{uuid4().hex[:20]}"


def new_consent_id() -> str:
    return f"cns_{uuid4().hex[:20]}"


def new_privacy_audit_id() -> str:
    return f"paud_{uuid4().hex[:20]}"


@dataclass(frozen=True, slots=True)
class PrivacyPolicyScope:
    """Single-level privacy policy rule (org, customer, service, or job).

    All unspecified (`None`) fields inherit from stricter surrounding levels.
    The default `PRIVATE_NO_EXTERNAL_AI` ensures zero implicit AI opt-in.
    """

    policy_id: str
    level: PrivacyPolicyLevel
    scope_ref: str  # org_id | tenant_id | service_code | job_id
    tenant_id: str
    policy_version: int = 1
    processing_mode: ProcessingMode = ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    allowed_providers: frozenset[str] = frozenset()
    allowed_data_categories: frozenset[str] = frozenset()
    allowed_purposes: frozenset[AiTaskPurpose] = frozenset()
    max_classification_for_ai: DataClassification = DataClassification.PUBLIC
    allow_sample_values: bool = False
    allow_cloud_ocr: bool = False
    created_by: str = "system"
    created_at: datetime = field(default_factory=utc_now)
    reason: str = "Default private policy"

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "level": self.level.value,
            "scope_ref": self.scope_ref,
            "tenant_id": self.tenant_id,
            "policy_version": self.policy_version,
            "processing_mode": self.processing_mode.value,
            "allowed_providers": sorted(self.allowed_providers),
            "allowed_data_categories": sorted(self.allowed_data_categories),
            "allowed_purposes": sorted(p.value for p in self.allowed_purposes),
            "max_classification_for_ai": self.max_classification_for_ai.value,
            "allow_sample_values": self.allow_sample_values,
            "allow_cloud_ocr": self.allow_cloud_ocr,
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat(),
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class EffectivePrivacyPolicy:
    """Resolved immutable privacy policy snapshot pinned to a job execution."""

    tenant_id: str
    org_id: str | None
    service_code: str
    job_id: str | None
    processing_mode: ProcessingMode
    allowed_providers: frozenset[str]
    allowed_data_categories: frozenset[str]
    allowed_purposes: frozenset[AiTaskPurpose]
    max_classification_for_ai: DataClassification
    allow_sample_values: bool
    allow_cloud_ocr: bool
    source_policy_refs: tuple[str, ...]
    resolved_at: datetime = field(default_factory=utc_now)
    schema_version: str = PRIVACY_POLICY_SCHEMA_VERSION

    @property
    def allows_external_ai(self) -> bool:
        return (
            self.processing_mode is ProcessingMode.AI_ASSISTED_OPT_IN
            and bool(self.allowed_providers)
            and bool(self.allowed_purposes)
        )

    def fingerprint(self) -> str:
        return canonical_sha256(
            {
                "tenant_id": self.tenant_id,
                "org_id": self.org_id,
                "service_code": self.service_code,
                "job_id": self.job_id,
                "processing_mode": self.processing_mode.value,
                "allowed_providers": sorted(self.allowed_providers),
                "allowed_data_categories": sorted(self.allowed_data_categories),
                "allowed_purposes": sorted(p.value for p in self.allowed_purposes),
                "max_classification_for_ai": self.max_classification_for_ai.value,
                "allow_sample_values": self.allow_sample_values,
                "allow_cloud_ocr": self.allow_cloud_ocr,
                "source_policy_refs": list(self.source_policy_refs),
                "schema_version": self.schema_version,
            }
        )

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "processing_mode": self.processing_mode.value,
            "allows_external_ai": self.allows_external_ai,
            "allowed_providers": sorted(self.allowed_providers),
            "allowed_purposes": sorted(p.value for p in self.allowed_purposes),
            "max_classification_for_ai": self.max_classification_for_ai.value,
            "allow_sample_values": self.allow_sample_values,
            "allow_cloud_ocr": self.allow_cloud_ocr,
            "source_policy_refs": list(self.source_policy_refs),
            "policy_fingerprint": self.fingerprint(),
            "resolved_at": self.resolved_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class ConsentRecord:
    """Immutable versioned explicit customer consent record (never silently mutated)."""

    consent_id: str
    consent_version: int
    tenant_id: str
    org_id: str | None
    service_code: str
    task_purpose: AiTaskPurpose
    approved_provider: str
    data_categories: frozenset[str]
    max_classification: DataClassification
    allow_sample_values: bool
    status: ConsentStatus
    granted_by: str
    granted_at: datetime
    expires_at: datetime | None = None
    revoked_by: str | None = None
    revoked_at: datetime | None = None
    revocation_reason: str = ""
    policy_version_ref: str = ""
    terms_version: str = "1.0"
    schema_version: str = CONSENT_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "consent_id": self.consent_id,
            "consent_version": self.consent_version,
            "tenant_id": self.tenant_id,
            "org_id": self.org_id,
            "service_code": self.service_code,
            "task_purpose": self.task_purpose.value,
            "approved_provider": self.approved_provider,
            "data_categories": sorted(self.data_categories),
            "max_classification": self.max_classification.value,
            "allow_sample_values": self.allow_sample_values,
            "status": self.status.value,
            "granted_by": self.granted_by,
            "granted_at": self.granted_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "revoked_by": self.revoked_by,
            "revoked_at": self.revoked_at.isoformat() if self.revoked_at else None,
            "revocation_reason": self.revocation_reason,
            "policy_version_ref": self.policy_version_ref,
            "terms_version": self.terms_version,
            "schema_version": self.schema_version,
        }


@dataclass(frozen=True, slots=True)
class RedactionSummary:
    """Metadata-only summary of free-text PII/secret scrubbing (zero raw sensitive values)."""

    fields_inspected: int
    fields_redacted: int
    replacement_counts: Mapping[str, int]
    uncertain_matches_detected: bool
    review_required: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "fields_inspected": self.fields_inspected,
            "fields_redacted": self.fields_redacted,
            "replacement_counts": dict(self.replacement_counts),
            "uncertain_matches_detected": self.uncertain_matches_detected,
            "review_required": self.review_required,
        }


@dataclass(frozen=True, slots=True)
class PrivacyAuditEvent:
    """Hash-chained append-only audit entry (strictly metadata; zero raw payloads)."""

    audit_id: str
    event_type: str  # POLICY_SAVED | CONSENT_GRANTED | CONSENT_REVOKED | AI_ALLOW | AI_DENY ...
    tenant_id: str
    service_code: str
    job_id: str | None
    correlation_id: str
    actor_ref: str
    decision: str  # ALLOW | DENY | INFO
    reason_code: str
    provider_id: str | None
    task_purpose: str | None
    policy_fingerprint: str | None
    consent_id: str | None
    payload_sha256: str | None
    byte_count: int
    prev_hash: str
    entry_hash: str
    timestamp: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "event_type": self.event_type,
            "tenant_id": self.tenant_id,
            "service_code": self.service_code,
            "job_id": self.job_id,
            "correlation_id": self.correlation_id,
            "actor_ref": self.actor_ref,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "provider_id": self.provider_id,
            "task_purpose": self.task_purpose,
            "policy_fingerprint": self.policy_fingerprint,
            "consent_id": self.consent_id,
            "payload_sha256": self.payload_sha256,
            "byte_count": self.byte_count,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "timestamp": self.timestamp.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class AiGatewayRequest:
    """Uniform request submitted to the central AiDataGateway."""

    tenant_id: str
    org_id: str | None
    service_code: str
    job_id: str | None
    correlation_id: str
    provider_id: str
    task_purpose: AiTaskPurpose
    data_categories: frozenset[str]
    classification: DataClassification
    payload_data: Mapping[str, Any]
    free_text_fields: Mapping[str, str] = field(default_factory=dict)
    includes_sample_values: bool = False
    requested_mode: ProcessingMode = ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    timeout_seconds: float = 10.0


@dataclass(frozen=True, slots=True)
class AiGatewayResponse:
    """Result returned by AiDataGateway (never raises raw provider secrets)."""

    allowed: bool
    status: str  # ALLOWED | DENIED | UNAVAILABLE_FALLBACK | INVALID_RESPONSE_FALLBACK
    reason_code: str
    provider_id: str
    model_version: str | None
    response_payload: Any
    redaction_summary: RedactionSummary | None
    audit_id: str
    warnings: tuple[str, ...] = ()
