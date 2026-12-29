"""Immutable domain models for RBI-7 Reusable Reporting Template Framework."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.core.status import ExceptionSeverity
from workora_engine.services.reporting.metric_models import (
    AggregationMethod,
    CurrencyPolicyMode,
)
from workora_engine.services.reporting.modelling_models import (
    ApprovalStatus,
    BusinessEntityType,
    RelationshipCardinality,
)
from workora_engine.services.reporting.reconciliation_models import ReleaseEligibility

_TEMPLATE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
_SEMVER_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_INSTANCE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rtpl_[0-9a-f]{32}$")
_ASSESS_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rass_[0-9a-f]{32}$")
_ISO_CURRENCY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{3}$")


def _validate_pat(val: str, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(val, str) or not pattern.fullmatch(val):
        raise ProcessingError(f"Invalid {label}: {val!r}", code=ErrorCode.CONFIGURATION_ERROR)
    return val


@dataclass(frozen=True, slots=True)
class TemplateId:
    value: str

    def __post_init__(self) -> None:
        _validate_pat(self.value, _TEMPLATE_ID_RE, "TemplateId")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class TemplateInstanceId:
    value: str

    def __post_init__(self) -> None:
        _validate_pat(self.value, _INSTANCE_ID_RE, "TemplateInstanceId")

    @classmethod
    def generate(cls) -> TemplateInstanceId:
        return cls(f"rtpl_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class AssessmentId:
    value: str

    def __post_init__(self) -> None:
        _validate_pat(self.value, _ASSESS_ID_RE, "AssessmentId")

    @classmethod
    def generate(cls) -> AssessmentId:
        return cls(f"rass_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


class TemplateCategory(StrEnum):
    EXECUTIVE_MANAGEMENT = "EXECUTIVE_MANAGEMENT"
    SALES_REVENUE = "SALES_REVENUE"
    FINANCE_PROFITABILITY = "FINANCE_PROFITABILITY"
    HR_WORKFORCE = "HR_WORKFORCE"
    CUSTOMER_CRM = "CUSTOMER_CRM"
    INVENTORY_SUPPLY_CHAIN = "INVENTORY_SUPPLY_CHAIN"
    OPERATIONS_PRODUCTIVITY = "OPERATIONS_PRODUCTIVITY"
    DATA_QUALITY_RECONCILIATION = "DATA_QUALITY_RECONCILIATION"


class TemplateReadinessStatus(StrEnum):
    """Honest implementation/readiness status per RBI-7 §3."""

    CATALOGUE_ONLY = "CATALOGUE_ONLY"
    BLUEPRINT_DEFINED = "BLUEPRINT_DEFINED"
    IMPLEMENTATION_IN_PROGRESS = "IMPLEMENTATION_IN_PROGRESS"
    VALIDATION_REQUIRED = "VALIDATION_REQUIRED"
    PILOT_READY = "PILOT_READY"
    PRODUCTION_READY = "PRODUCTION_READY"


class TemplateLifecycleStatus(StrEnum):
    """Lifecycle states per RBI-7 §12."""

    DRAFT = "DRAFT"
    VALIDATING = "VALIDATING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    APPROVED = "APPROVED"
    DEPRECATED = "DEPRECATED"
    ARCHIVED = "ARCHIVED"


ALLOWED_TEMPLATE_TRANSITIONS: Final[
    dict[TemplateLifecycleStatus, frozenset[TemplateLifecycleStatus]]
] = {
    TemplateLifecycleStatus.DRAFT: frozenset(
        {
            TemplateLifecycleStatus.VALIDATING,
            TemplateLifecycleStatus.REVIEW_REQUIRED,
            TemplateLifecycleStatus.ARCHIVED,
        }
    ),
    TemplateLifecycleStatus.VALIDATING: frozenset(
        {
            TemplateLifecycleStatus.DRAFT,
            TemplateLifecycleStatus.REVIEW_REQUIRED,
            TemplateLifecycleStatus.APPROVED,
            TemplateLifecycleStatus.ARCHIVED,
        }
    ),
    TemplateLifecycleStatus.REVIEW_REQUIRED: frozenset(
        {
            TemplateLifecycleStatus.DRAFT,
            TemplateLifecycleStatus.VALIDATING,
            TemplateLifecycleStatus.APPROVED,
            TemplateLifecycleStatus.ARCHIVED,
        }
    ),
    # APPROVED versions are immutable; only deprecation or archival is permitted.
    TemplateLifecycleStatus.APPROVED: frozenset(
        {TemplateLifecycleStatus.DEPRECATED, TemplateLifecycleStatus.ARCHIVED}
    ),
    TemplateLifecycleStatus.DEPRECATED: frozenset({TemplateLifecycleStatus.ARCHIVED}),
    TemplateLifecycleStatus.ARCHIVED: frozenset(),
}


class TemplateComplexity(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class DataSensitivityLevel(StrEnum):
    INTERNAL = "INTERNAL"
    CONFIDENTIAL = "CONFIDENTIAL"
    RESTRICTED_PII = "RESTRICTED_PII"


class MetricReferenceStatus(StrEnum):
    """Explicit metric governance status per RBI-7 §8."""

    SUGGESTED = "SUGGESTED"
    CUSTOMER_REQUESTED = "CUSTOMER_REQUESTED"
    APPROVED = "APPROVED"
    UNSUPPORTED = "UNSUPPORTED"
    REQUIRES_CLARIFICATION = "REQUIRES_CLARIFICATION"


class SectionType(StrEnum):
    """Abstract report section types per RBI-7 §10 (no rendering)."""

    EXECUTIVE_SUMMARY = "EXECUTIVE_SUMMARY"
    KPI_OVERVIEW = "KPI_OVERVIEW"
    TREND_ANALYSIS = "TREND_ANALYSIS"
    PERIOD_COMPARISON = "PERIOD_COMPARISON"
    CATEGORY_BREAKDOWN = "CATEGORY_BREAKDOWN"
    GEOGRAPHICAL_BREAKDOWN = "GEOGRAPHICAL_BREAKDOWN"
    CUSTOMER_ANALYSIS = "CUSTOMER_ANALYSIS"
    PRODUCT_ANALYSIS = "PRODUCT_ANALYSIS"
    FINANCIAL_SUMMARY = "FINANCIAL_SUMMARY"
    OPERATIONAL_ANALYSIS = "OPERATIONAL_ANALYSIS"
    DATA_QUALITY = "DATA_QUALITY"
    RECONCILIATION_SUMMARY = "RECONCILIATION_SUMMARY"
    EXCEPTION_SUMMARY = "EXCEPTION_SUMMARY"
    METHODOLOGY = "METHODOLOGY"
    NOTES_AND_ASSUMPTIONS = "NOTES_AND_ASSUMPTIONS"


class CompatibilityOutcome(StrEnum):
    COMPATIBLE = "COMPATIBLE"
    COMPATIBLE_WITH_WARNINGS = "COMPATIBLE_WITH_WARNINGS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    INCOMPATIBLE = "INCOMPATIBLE"


@dataclass(frozen=True, slots=True)
class TemplateFieldRequirement:
    field_name: str
    expected_type: str
    mandatory: bool = True
    description: str = ""
    is_sensitive: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "expected_type": self.expected_type,
            "mandatory": self.mandatory,
            "description": self.description,
            "is_sensitive": self.is_sensitive,
        }


@dataclass(frozen=True, slots=True)
class TemplateDatasetRequirement:
    dataset_role: str
    data_category: str
    mandatory: bool
    expected_grain: str
    fields: tuple[TemplateFieldRequirement, ...] = ()
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_role": self.dataset_role,
            "data_category": self.data_category,
            "mandatory": self.mandatory,
            "expected_grain": self.expected_grain,
            "fields": [f.to_dict() for f in self.fields],
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class TemplateRelationshipRequirement:
    left_entity: str
    right_entity: str
    expected_cardinality: RelationshipCardinality
    mandatory: bool = True
    allow_many_to_many: bool = False

    def __post_init__(self) -> None:
        if (
            self.expected_cardinality is RelationshipCardinality.MANY_TO_MANY
            and not self.allow_many_to_many
        ):
            raise SecurityError(
                "Template cannot require unsafe MANY_TO_MANY without explicit flag.",
                code=ErrorCode.UNSAFE_CONFIGURATION,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "left_entity": self.left_entity,
            "right_entity": self.right_entity,
            "expected_cardinality": self.expected_cardinality.value,
            "mandatory": self.mandatory,
            "allow_many_to_many": self.allow_many_to_many,
        }


@dataclass(frozen=True, slots=True)
class TemplateModelRequirement:
    required_entities: tuple[BusinessEntityType, ...] = ()
    required_fact_names: tuple[str, ...] = ()
    required_dimension_names: tuple[str, ...] = ()
    required_relationships: tuple[TemplateRelationshipRequirement, ...] = ()
    expected_grain: str = ""
    require_date_dimension: bool = False
    required_hierarchies: tuple[str, ...] = ()
    require_historical_coverage: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "required_entities": [e.value for e in self.required_entities],
            "required_fact_names": list(self.required_fact_names),
            "required_dimension_names": list(self.required_dimension_names),
            "required_relationships": [r.to_dict() for r in self.required_relationships],
            "expected_grain": self.expected_grain,
            "require_date_dimension": self.require_date_dimension,
            "required_hierarchies": list(self.required_hierarchies),
            "require_historical_coverage": self.require_historical_coverage,
        }


@dataclass(frozen=True, slots=True)
class TemplateMetricReference:
    """Reference to an RBI-4 metric; never invents universal KPI formulas."""

    metric_name: str
    display_name: str
    business_purpose: str
    metric_id: str | None = None
    metric_version: str | None = None
    required_dimensions: tuple[str, ...] = ()
    required_filters: tuple[str, ...] = ()
    expected_aggregation: AggregationMethod | None = None
    required_reporting_period: str = ""
    required_currency_mode: CurrencyPolicyMode | None = None
    mandatory: bool = False
    status: MetricReferenceStatus = MetricReferenceStatus.SUGGESTED
    clarification_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "display_name": self.display_name,
            "business_purpose": self.business_purpose,
            "metric_id": self.metric_id,
            "metric_version": self.metric_version,
            "required_dimensions": list(self.required_dimensions),
            "required_filters": list(self.required_filters),
            "expected_aggregation": (
                self.expected_aggregation.value if self.expected_aggregation else None
            ),
            "required_reporting_period": self.required_reporting_period,
            "required_currency_mode": (
                self.required_currency_mode.value if self.required_currency_mode else None
            ),
            "mandatory": self.mandatory,
            "status": self.status.value,
            "clarification_note": self.clarification_note,
        }


@dataclass(frozen=True, slots=True)
class TemplateSectionSpec:
    """Abstract report section definition (no chart/UI rendering)."""

    section_id: str
    section_type: SectionType
    title: str
    description: str
    order: int
    mandatory: bool = True
    metric_dependencies: tuple[str, ...] = ()
    dataset_dependencies: tuple[str, ...] = ()
    dimension_dependencies: tuple[str, ...] = ()
    component_kinds: tuple[str, ...] = ()
    validation_notes: str = ""

    def __post_init__(self) -> None:
        if not self.section_id.strip() or not self.title.strip():
            raise ProcessingError(
                "TemplateSectionSpec requires non-empty section_id and title.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.order < 0:
            raise ProcessingError(
                "TemplateSectionSpec.order must be non-negative.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "section_id": self.section_id,
            "section_type": self.section_type.value,
            "title": self.title,
            "description": self.description,
            "order": self.order,
            "mandatory": self.mandatory,
            "metric_dependencies": list(self.metric_dependencies),
            "dataset_dependencies": list(self.dataset_dependencies),
            "dimension_dependencies": list(self.dimension_dependencies),
            "component_kinds": list(self.component_kinds),
            "validation_notes": self.validation_notes,
        }


@dataclass(frozen=True, slots=True)
class TemplateParameterSpec:
    """Supported configurable parameter for customer template instances."""

    name: str
    value_type: str  # STRING | INTEGER | BOOL | ENUM | LIST | CURRENCY | DATE
    mandatory: bool = False
    description: str = ""
    allowed_values: tuple[str, ...] = ()
    default_value: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value_type": self.value_type,
            "mandatory": self.mandatory,
            "description": self.description,
            "allowed_values": list(self.allowed_values),
            "default_value": self.default_value,
        }


@dataclass(frozen=True, slots=True)
class TemplateOutputRequirement:
    """Metadata-only output requirement (no rendering or export implementation)."""

    expected_output_types: tuple[str, ...]
    required_release_eligibility: ReleaseEligibility = ReleaseEligibility.ELIGIBLE_WITH_WARNINGS
    require_reconciliation_report: bool = True
    require_exception_report: bool = True
    require_methodology_section: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "expected_output_types": list(self.expected_output_types),
            "required_release_eligibility": self.required_release_eligibility.value,
            "require_reconciliation_report": self.require_reconciliation_report,
            "require_exception_report": self.require_exception_report,
            "require_methodology_section": self.require_methodology_section,
        }


@dataclass(frozen=True, slots=True)
class ReportTemplateDefinition:
    """Master versioned reporting template blueprint (never mutated by customer configs)."""

    template_id: TemplateId
    name: str
    description: str
    category: TemplateCategory
    version: str
    lifecycle_status: TemplateLifecycleStatus
    readiness_status: TemplateReadinessStatus
    business_purpose: str
    intended_audience: tuple[str, ...]
    business_outcomes: tuple[str, ...]
    reporting_use_cases: tuple[str, ...]
    typical_source_datasets: tuple[str, ...]
    expected_granularity: str
    typical_reporting_periods: tuple[str, ...]
    expected_deliverables: tuple[str, ...]
    required_data_categories: tuple[str, ...]
    optional_data_categories: tuple[str, ...]
    customisation_capabilities: tuple[str, ...]
    complexity: TemplateComplexity
    sensitivity: DataSensitivityLevel
    engine_dependencies: tuple[str, ...]
    known_limitations: tuple[str, ...]
    unsupported_conditions: tuple[str, ...]
    dataset_requirements: tuple[TemplateDatasetRequirement, ...] = ()
    model_requirement: TemplateModelRequirement = field(
        default_factory=TemplateModelRequirement
    )
    metric_references: tuple[TemplateMetricReference, ...] = ()
    sections: tuple[TemplateSectionSpec, ...] = ()
    parameters: tuple[TemplateParameterSpec, ...] = ()
    output_requirement: TemplateOutputRequirement = field(
        default_factory=lambda: TemplateOutputRequirement(expected_output_types=())
    )
    requires_rbi5_calculations: bool = False
    requires_rbi6_reconciliation: bool = True
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.name.strip() or not self.description.strip():
            raise ProcessingError(
                "Template name and description must not be empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        _validate_pat(self.version, _SEMVER_RE, "Template version (SemVer)")

    def definition_fingerprint(self) -> str:
        return canonical_sha256(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id.value,
            "name": self.name,
            "description": self.description,
            "category": self.category.value,
            "version": self.version,
            "lifecycle_status": self.lifecycle_status.value,
            "readiness_status": self.readiness_status.value,
            "business_purpose": self.business_purpose,
            "intended_audience": list(self.intended_audience),
            "business_outcomes": list(self.business_outcomes),
            "reporting_use_cases": list(self.reporting_use_cases),
            "typical_source_datasets": list(self.typical_source_datasets),
            "expected_granularity": self.expected_granularity,
            "typical_reporting_periods": list(self.typical_reporting_periods),
            "expected_deliverables": list(self.expected_deliverables),
            "required_data_categories": list(self.required_data_categories),
            "optional_data_categories": list(self.optional_data_categories),
            "customisation_capabilities": list(self.customisation_capabilities),
            "complexity": self.complexity.value,
            "sensitivity": self.sensitivity.value,
            "engine_dependencies": list(self.engine_dependencies),
            "known_limitations": list(self.known_limitations),
            "unsupported_conditions": list(self.unsupported_conditions),
            "dataset_requirements": [d.to_dict() for d in self.dataset_requirements],
            "model_requirement": self.model_requirement.to_dict(),
            "metric_references": [m.to_dict() for m in self.metric_references],
            "sections": [s.to_dict() for s in self.sections],
            "parameters": [p.to_dict() for p in self.parameters],
            "output_requirement": self.output_requirement.to_dict(),
            "requires_rbi5_calculations": self.requires_rbi5_calculations,
            "requires_rbi6_reconciliation": self.requires_rbi6_reconciliation,
        }


@dataclass(frozen=True, slots=True)
class ConfigurationDecisionRecord:
    """Audit record documenting source/rationale for each customer configuration decision."""

    field_name: str
    value_summary: str
    decided_by: str
    source: str
    rationale: str
    timestamp: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "value_summary": self.value_summary,
            "decided_by": self.decided_by,
            "source": self.source,
            "rationale": self.rationale,
            "timestamp": self.timestamp.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class CustomerTemplateInstance:
    """Isolated customer-specific engagement config pinned to exact master template version."""

    instance_id: TemplateInstanceId
    template_id: TemplateId
    template_version: str
    tenant_id: str
    customer_ref: str
    config_version: int = 1
    selected_datasets: Mapping[str, str] = field(default_factory=dict)  # role -> dataset_ref
    approved_field_mappings: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    unresolved_mappings: tuple[str, ...] = ()
    model_id: str | None = None
    model_version: str | None = None
    metric_bindings: Mapping[str, tuple[str, str]] = field(
        default_factory=dict
    )  # template metric_name -> (metric_id, exact metric_version)
    parameters: Mapping[str, Any] = field(default_factory=dict)
    filters: Mapping[str, Any] = field(default_factory=dict)
    enabled_optional_sections: tuple[str, ...] = ()
    custom_requirements: tuple[str, ...] = ()
    approval_status: ApprovalStatus = ApprovalStatus.PENDING_REVIEW
    approved_by: str | None = None
    decisions: tuple[ConfigurationDecisionRecord, ...] = ()
    parent_config_version: int | None = None
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _validate_pat(self.template_version, _SEMVER_RE, "template_version")
        if not self.tenant_id.strip() or not self.customer_ref.strip():
            raise ProcessingError(
                "CustomerTemplateInstance requires non-empty tenant_id and customer_ref.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.config_version <= 0:
            raise ProcessingError(
                "config_version must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        cur = self.parameters.get("reporting_currency")
        if cur is not None and not _ISO_CURRENCY_RE.fullmatch(str(cur).upper()):
            raise ProcessingError(
                f"Invalid reporting_currency '{cur}'; expected 3-letter ISO code.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        fmonth = self.parameters.get("fiscal_year_start_month")
        if fmonth is not None and (
            isinstance(fmonth, bool) or not isinstance(fmonth, int) or not (1 <= fmonth <= 12)
        ):
            raise ProcessingError(
                "fiscal_year_start_month must be an integer between 1 and 12.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def snapshot_fingerprint(self) -> str:
        return canonical_sha256(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id.value,
            "template_id": self.template_id.value,
            "template_version": self.template_version,
            "tenant_id": self.tenant_id,
            "customer_ref": self.customer_ref,
            "config_version": self.config_version,
            "selected_datasets": dict(sorted(self.selected_datasets.items())),
            "approved_field_mappings": {
                k: dict(sorted(v.items()))
                for k, v in sorted(self.approved_field_mappings.items())
            },
            "unresolved_mappings": list(self.unresolved_mappings),
            "model_id": self.model_id,
            "model_version": self.model_version,
            "metric_bindings": {
                k: list(v) for k, v in sorted(self.metric_bindings.items())
            },
            "parameters": dict(sorted(self.parameters.items())),
            "filters": dict(sorted(self.filters.items())),
            "enabled_optional_sections": list(self.enabled_optional_sections),
            "custom_requirements": list(self.custom_requirements),
            "approval_status": self.approval_status.value,
            "approved_by": self.approved_by,
            "decisions": [d.to_dict() for d in self.decisions],
            "parent_config_version": self.parent_config_version,
        }


@dataclass(frozen=True, slots=True)
class TemplateValidationIssue:
    severity: ExceptionSeverity
    code: ErrorCode | None
    component: str
    message: str
    blocking: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity.value,
            "code": self.code.value if self.code else None,
            "component": self.component,
            "message": self.message,
            "blocking": self.blocking,
        }


@dataclass(frozen=True, slots=True)
class TemplateValidationReport:
    valid: bool
    issues: tuple[TemplateValidationIssue, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "issues": [i.to_dict() for i in self.issues],
        }


@dataclass(frozen=True, slots=True)
class TemplateVersionDiff:
    template_id: str
    from_version: str
    to_version: str
    changed_fields: tuple[str, ...]
    added_sections: tuple[str, ...]
    removed_sections: tuple[str, ...]
    added_metrics: tuple[str, ...]
    removed_metrics: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "changed_fields": list(self.changed_fields),
            "added_sections": list(self.added_sections),
            "removed_sections": list(self.removed_sections),
            "added_metrics": list(self.added_metrics),
            "removed_metrics": list(self.removed_metrics),
        }


@dataclass(frozen=True, slots=True)
class TemplateMigrationReport:
    instance_id: str
    template_id: str
    from_version: str
    to_version: str
    compatible: bool
    blocking_issues: tuple[str, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "template_id": self.template_id,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "compatible": self.compatible,
            "blocking_issues": list(self.blocking_issues),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class TemplateCompatibilityReport:
    """Detailed compatibility assessment output per RBI-7 §9."""

    assessment_id: AssessmentId
    template_id: str
    template_version: str
    configuration_ref: str
    dataset_refs: tuple[str, ...]
    outcome: CompatibilityOutcome
    checks_performed: tuple[str, ...]
    passed_checks: tuple[str, ...]
    failed_checks: tuple[str, ...]
    warnings: tuple[str, ...]
    missing_requirements: tuple[str, ...]
    unsupported_requirements: tuple[str, ...]
    required_clarifications: tuple[str, ...]
    suggested_next_actions: tuple[str, ...]
    assessed_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "assessment_id": self.assessment_id.value,
            "template_id": self.template_id,
            "template_version": self.template_version,
            "configuration_ref": self.configuration_ref,
            "dataset_refs": list(self.dataset_refs),
            "outcome": self.outcome.value,
            "checks_performed": list(self.checks_performed),
            "passed_checks": list(self.passed_checks),
            "failed_checks": list(self.failed_checks),
            "warnings": list(self.warnings),
            "missing_requirements": list(self.missing_requirements),
            "unsupported_requirements": list(self.unsupported_requirements),
            "required_clarifications": list(self.required_clarifications),
            "suggested_next_actions": list(self.suggested_next_actions),
            "assessed_at": self.assessed_at.isoformat(),
        }
