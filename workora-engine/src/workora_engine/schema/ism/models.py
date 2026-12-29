"""Immutable type-safe models for Workora ISM (Intelligent Schema Mapping & Approval)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.schema.models import InferredDataType, MappingMethod

ISM_TEMPLATE_VERSION: Final[str] = "ism.workbook.v1"
ISM_SCHEMA_VERSION: Final[str] = "ism.v1"


class IsmDecisionStatus(StrEnum):
    """Mapping decision lifecycle statuses per ISM §5."""

    AUTO_APPROVED = "AUTO_APPROVED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    UNMAPPED = "UNMAPPED"
    INCOMPATIBLE = "INCOMPATIBLE"
    CUSTOMER_APPROVED = "CUSTOMER_APPROVED"
    OPERATOR_APPROVED = "OPERATOR_APPROVED"
    REJECTED = "REJECTED"


APPROVED_DECISION_STATUSES: Final[frozenset[IsmDecisionStatus]] = frozenset(
    {
        IsmDecisionStatus.AUTO_APPROVED,
        IsmDecisionStatus.CUSTOMER_APPROVED,
        IsmDecisionStatus.OPERATOR_APPROVED,
    }
)


class WorkbookDecisionValue(StrEnum):
    """Controlled customer/operator decision values in the Excel mapping workbook."""

    APPROVE = "APPROVE"
    REJECT = "REJECT"
    CORRECT = "CORRECT"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"


class ProfileLifecycleStatus(StrEnum):
    """Reusable mapping profile lifecycle states per ISM §9."""

    DRAFT = "DRAFT"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    SUPERSEDED = "SUPERSEDED"
    DEPRECATED = "DEPRECATED"


ALLOWED_PROFILE_TRANSITIONS: Final[
    dict[ProfileLifecycleStatus, frozenset[ProfileLifecycleStatus]]
] = {
    ProfileLifecycleStatus.DRAFT: frozenset(
        {
            ProfileLifecycleStatus.PENDING_APPROVAL,
            ProfileLifecycleStatus.APPROVED,
            ProfileLifecycleStatus.DEPRECATED,
        }
    ),
    ProfileLifecycleStatus.PENDING_APPROVAL: frozenset(
        {
            ProfileLifecycleStatus.APPROVED,
            ProfileLifecycleStatus.DRAFT,
            ProfileLifecycleStatus.DEPRECATED,
        }
    ),
    ProfileLifecycleStatus.APPROVED: frozenset(
        {ProfileLifecycleStatus.SUPERSEDED, ProfileLifecycleStatus.DEPRECATED}
    ),
    ProfileLifecycleStatus.SUPERSEDED: frozenset({ProfileLifecycleStatus.DEPRECATED}),
    ProfileLifecycleStatus.DEPRECATED: frozenset(),
}


class IsmDriftClassification(StrEnum):
    """Schema drift severity levels per ISM §10."""

    NO_CHANGE = "NO_CHANGE"
    MINOR_CHANGE = "MINOR_CHANGE"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    BREAKING_CHANGE = "BREAKING_CHANGE"


class ApprovalActorKind(StrEnum):
    """Kind of actor responsible for a mapping decision."""

    SYSTEM = "SYSTEM"
    CUSTOMER = "CUSTOMER"
    OPERATOR = "OPERATOR"


def new_request_id() -> str:
    return f"ismreq_{uuid4().hex}"


def new_mapping_id() -> str:
    return f"ismap_{uuid4().hex[:16]}"


def new_profile_id() -> str:
    return f"ismp_{uuid4().hex}"


def new_audit_id() -> str:
    return f"ismaud_{uuid4().hex[:16]}"


@dataclass(frozen=True, slots=True)
class IsmApprovalPolicy:
    """Configurable approval policy controlling deterministic auto-approval & AI usage."""

    policy_version: str = "1.0.0"
    allow_auto_approve_exact: bool = True
    allow_auto_approve_normalised: bool = True
    allow_auto_approve_alias: bool = True
    allow_auto_approve_profile_reuse: bool = True
    allow_auto_approve_synonyms: bool = False
    allow_auto_approve_ai: bool = False  # AI must never silently approve uncertain mappings.
    require_review_for_financial_fields: bool = False
    require_review_for_customer_specific_fields: bool = True
    synonym_review_threshold: float = 0.60
    max_alternatives: int = 3
    allow_external_ai: bool = False
    authorize_sample_values_for_ai: bool = False
    authorize_sample_values_in_workbook: bool = False
    ai_timeout_seconds: float = 10.0
    max_sample_values: int = 5
    financial_field_tokens: tuple[str, ...] = (
        "amount",
        "total",
        "subtotal",
        "tax",
        "vat",
        "gst",
        "gross",
        "net",
        "debit",
        "credit",
        "balance",
        "price",
        "cost",
        "revenue",
        "discount",
    )
    customer_specific_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not (0.0 <= self.synonym_review_threshold <= 1.0):
            raise ValueError("synonym_review_threshold must be between 0.0 and 1.0.")
        if self.ai_timeout_seconds <= 0:
            raise ValueError("ai_timeout_seconds must be positive.")
        if self.max_sample_values < 0 or self.max_sample_values > 20:
            raise ValueError("max_sample_values must be between 0 and 20.")


@dataclass(frozen=True, slots=True)
class ColumnDiscoveryRecord:
    """Enriched per-column discovery snapshot built from E4 ColumnProfile."""

    source_filename: str
    worksheet_name: str
    schema_fingerprint: str
    original_name: str
    normalised_name: str
    position: int
    detected_type: InferredDataType
    type_distribution: Mapping[str, int]
    null_percent: float
    empty_percent: float
    distinct_count: int | None
    value_patterns: tuple[str, ...]
    sample_values: tuple[str, ...]
    samples_suppressed: bool
    min_length: int | None
    max_length: int | None
    avg_length: float | None
    numeric_summary: Mapping[str, Any] | None
    date_formats: tuple[str, ...]
    is_sensitive: bool
    has_leading_zeros: bool


@dataclass(frozen=True, slots=True)
class AiMappingRecommendation:
    """Strict structured recommendation returned by an AiMappingProvider."""

    source_column: str
    proposed_canonical_field: str | None
    alternative_candidates: tuple[str, ...] = ()
    explanation: str = ""
    supporting_evidence: tuple[str, ...] = ()
    semantic_compatibility: str = "UNKNOWN"  # HIGH | MEDIUM | LOW | INCOMPATIBLE | UNKNOWN
    data_type_compatibility: str = "UNKNOWN"  # COMPATIBLE | INCOMPATIBLE | UNKNOWN
    potential_conflicts: tuple[str, ...] = ()
    review_required: bool = True
    calibrated_score: float | None = None
    provider_name: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_column": self.source_column,
            "proposed_canonical_field": self.proposed_canonical_field,
            "alternative_candidates": list(self.alternative_candidates),
            "explanation": self.explanation,
            "supporting_evidence": list(self.supporting_evidence),
            "semantic_compatibility": self.semantic_compatibility,
            "data_type_compatibility": self.data_type_compatibility,
            "potential_conflicts": list(self.potential_conflicts),
            "review_required": self.review_required,
            "calibrated_score": self.calibrated_score,
            "provider_name": self.provider_name,
        }


@dataclass(frozen=True, slots=True)
class MappingAuditEvent:
    """Immutable audit record for every mapping decision or profile change."""

    audit_id: str
    mapping_id: str
    timestamp: datetime
    actor_kind: ApprovalActorKind
    actor_ref: str
    previous_field: str | None
    new_field: str | None
    previous_status: IsmDecisionStatus | None
    new_status: IsmDecisionStatus
    mapping_version: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "mapping_id": self.mapping_id,
            "timestamp": self.timestamp.isoformat(),
            "actor_kind": self.actor_kind.value,
            "actor_ref": self.actor_ref,
            "previous_field": self.previous_field,
            "new_field": self.new_field,
            "previous_status": self.previous_status.value if self.previous_status else None,
            "new_status": self.new_status.value,
            "mapping_version": self.mapping_version,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class IsmMappingEntry:
    """Single source-column mapping proposal/decision with full evidence & provenance."""

    mapping_id: str
    source_filename: str
    worksheet_name: str
    original_column: str
    normalised_column: str
    detected_type: InferredDataType
    sample_values: tuple[str, ...]
    suggested_canonical_field: str | None
    alternative_suggestions: tuple[str, ...]
    method: MappingMethod | str
    explanation: str
    supporting_evidence: tuple[str, ...]
    conflicts: tuple[str, ...]
    status: IsmDecisionStatus
    decision_reason: str
    is_required: bool
    recommendation_score: float | None = None
    ai_recommendation: AiMappingRecommendation | None = None
    customer_decision: WorkbookDecisionValue | None = None
    corrected_canonical_field: str | None = None
    customer_comments: str = ""
    decided_by: str | None = None
    decided_at: datetime | None = None
    mapping_version: int = 1
    reference_checksum: str = ""

    @property
    def effective_canonical_field(self) -> str | None:
        if self.corrected_canonical_field:
            return self.corrected_canonical_field
        return self.suggested_canonical_field

    def compute_reference_checksum(self) -> str:
        """Deterministic checksum over system-generated immutable reference fields."""
        payload = {
            "mapping_id": self.mapping_id,
            "source_filename": self.source_filename,
            "worksheet_name": self.worksheet_name,
            "original_column": self.original_column,
            "suggested_canonical_field": self.suggested_canonical_field or "",
            "detected_type": self.detected_type.value,
            "is_required": self.is_required,
        }
        return canonical_sha256(payload)[:16]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mapping_id": self.mapping_id,
            "source_filename": self.source_filename,
            "worksheet_name": self.worksheet_name,
            "original_column": self.original_column,
            "normalised_column": self.normalised_column,
            "detected_type": self.detected_type.value,
            "sample_values": list(self.sample_values),
            "suggested_canonical_field": self.suggested_canonical_field,
            "alternative_suggestions": list(self.alternative_suggestions),
            "method": self.method.value if isinstance(self.method, MappingMethod) else self.method,
            "explanation": self.explanation,
            "supporting_evidence": list(self.supporting_evidence),
            "conflicts": list(self.conflicts),
            "status": self.status.value,
            "decision_reason": self.decision_reason,
            "is_required": self.is_required,
            "recommendation_score": self.recommendation_score,
            "customer_decision": self.customer_decision.value if self.customer_decision else None,
            "corrected_canonical_field": self.corrected_canonical_field,
            "customer_comments": self.customer_comments,
            "decided_by": self.decided_by,
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
            "mapping_version": self.mapping_version,
            "reference_checksum": self.reference_checksum or self.compute_reference_checksum(),
        }


@dataclass(frozen=True, slots=True)
class MappingDriftFinding:
    """Single drift finding detected between an approved profile and an incoming schema."""

    drift_type: str  # NEW_COLUMN | REMOVED_COLUMN | RENAMED_COLUMN | TYPE_CHANGED | ...
    classification: IsmDriftClassification
    column_name: str
    previous_value: str | None
    current_value: str | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "drift_type": self.drift_type,
            "classification": self.classification.value,
            "column_name": self.column_name,
            "previous_value": self.previous_value,
            "current_value": self.current_value,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class IsmDriftReport:
    """Drift assessment comparing an incoming schema against a reusable mapping profile."""

    profile_id: str | None
    profile_version: int | None
    previous_fingerprint: str | None
    current_fingerprint: str
    classification: IsmDriftClassification
    profile_still_valid: bool
    requires_new_proposal: bool
    findings: tuple[MappingDriftFinding, ...] = ()
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "profile_version": self.profile_version,
            "previous_fingerprint": self.previous_fingerprint,
            "current_fingerprint": self.current_fingerprint,
            "classification": self.classification.value,
            "profile_still_valid": self.profile_still_valid,
            "requires_new_proposal": self.requires_new_proposal,
            "findings": [f.to_dict() for f in self.findings],
            "summary": self.summary,
        }


@dataclass(frozen=True, slots=True)
class MappingProfile:
    """Reusable, versioned, tenant-scoped approved column mapping profile."""

    profile_id: str
    tenant_id: str
    customer_ref: str
    source_system: str
    mapping_version: int
    status: ProfileLifecycleStatus
    source_schema_fingerprint: str
    order_insensitive_fingerprint: str
    worksheet_name: str
    approved_mappings: Mapping[str, str]  # normalised_source_col -> canonical_field
    original_column_names: Mapping[str, str]  # normalised_source_col -> original_name
    expected_types: Mapping[str, InferredDataType]  # normalised_source_col -> type
    business_descriptions: Mapping[str, str] = field(default_factory=dict)
    value_pattern_signatures: Mapping[str, str] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utc_now)
    created_by: str = "system"
    approved_at: datetime | None = None
    approved_by: str | None = None
    parent_profile_version: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "tenant_id": self.tenant_id,
            "customer_ref": self.customer_ref,
            "source_system": self.source_system,
            "mapping_version": self.mapping_version,
            "status": self.status.value,
            "source_schema_fingerprint": self.source_schema_fingerprint,
            "order_insensitive_fingerprint": self.order_insensitive_fingerprint,
            "worksheet_name": self.worksheet_name,
            "approved_mappings": dict(self.approved_mappings),
            "original_column_names": dict(self.original_column_names),
            "expected_types": {k: v.value for k, v in self.expected_types.items()},
            "business_descriptions": dict(self.business_descriptions),
            "value_pattern_signatures": dict(self.value_pattern_signatures),
            "created_at": self.created_at.isoformat(),
            "created_by": self.created_by,
            "approved_at": self.approved_at.isoformat() if self.approved_at else None,
            "approved_by": self.approved_by,
            "parent_profile_version": self.parent_profile_version,
        }


@dataclass(frozen=True, slots=True)
class MappingRequest:
    """Complete mapping proposal, review state, profile lineage, and audit trail."""

    request_id: str
    tenant_id: str
    customer_ref: str
    source_filename: str
    worksheet_name: str
    schema_fingerprint: str
    order_insensitive_fingerprint: str
    template_version: str
    canonical_fields: tuple[dict[str, Any], ...]
    entries: tuple[IsmMappingEntry, ...]
    discovery: tuple[ColumnDiscoveryRecord, ...]
    drift_report: IsmDriftReport | None = None
    applied_profile_id: str | None = None
    applied_profile_version: int | None = None
    # DISABLED | USED | UNAVAILABLE_FALLBACK | INVALID_RESPONSE_FALLBACK
    ai_status: str = "DISABLED"
    ai_warnings: tuple[str, ...] = ()
    audit_log: tuple[MappingAuditEvent, ...] = ()
    created_at: datetime = field(default_factory=utc_now)
    mapping_version: int = 1

    @property
    def unmapped_entries(self) -> tuple[IsmMappingEntry, ...]:
        return tuple(e for e in self.entries if e.status is IsmDecisionStatus.UNMAPPED)

    @property
    def pending_review_entries(self) -> tuple[IsmMappingEntry, ...]:
        return tuple(
            e
            for e in self.entries
            if e.status in {IsmDecisionStatus.REVIEW_REQUIRED, IsmDecisionStatus.INCOMPATIBLE}
        )

    @property
    def can_proceed_to_consolidation(self) -> bool:
        """True only when zero review/incompatible items and all required fields approved."""
        required_names = {f["name"] for f in self.canonical_fields if f.get("required")}
        approved_targets: set[str] = set()
        for entry in self.entries:
            if entry.status in {IsmDecisionStatus.REVIEW_REQUIRED, IsmDecisionStatus.INCOMPATIBLE}:
                return False
            if entry.status in APPROVED_DECISION_STATUSES and entry.effective_canonical_field:
                approved_targets.add(entry.effective_canonical_field)
        return required_names.issubset(approved_targets)

    def to_summary_dict(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for entry in self.entries:
            counts[entry.status.value] = counts.get(entry.status.value, 0) + 1
        return {
            "request_id": self.request_id,
            "tenant_id": self.tenant_id,
            "customer_ref": self.customer_ref,
            "source_filename": self.source_filename,
            "worksheet_name": self.worksheet_name,
            "schema_fingerprint": self.schema_fingerprint,
            "template_version": self.template_version,
            "status_counts": counts,
            "ai_status": self.ai_status,
            "ai_warnings": list(self.ai_warnings),
            "applied_profile_id": self.applied_profile_id,
            "applied_profile_version": self.applied_profile_version,
            "can_proceed_to_consolidation": self.can_proceed_to_consolidation,
        }


@dataclass(frozen=True, slots=True)
class WorkbookValidationIssue:
    """Structured issue raised while validating an imported Excel mapping workbook."""

    code: str
    severity: str  # ERROR | WARNING
    mapping_id: str | None
    column: str | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "mapping_id": self.mapping_id,
            "column": self.column,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class WorkbookImportResult:
    """Result of validating and applying a returned customer Excel mapping workbook."""

    valid: bool
    request: MappingRequest | None
    issues: tuple[WorkbookValidationIssue, ...]
    applied_decisions: int
    rejected_count: int
    needs_clarification_count: int
    corrected_count: int
    approved_count: int
    quarantine_required: bool
    summary: str
