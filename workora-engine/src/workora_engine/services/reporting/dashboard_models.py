"""Immutable vendor-neutral models for RBI-9 Dashboard Data Prep & Visualisation Specs."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.core.status import ExceptionSeverity
from workora_engine.services.reporting.modelling_models import RelationshipCardinality
from workora_engine.services.reporting.reconciliation_models import ReleaseEligibility
from workora_engine.services.reporting.template_models import (
    DataSensitivityLevel,
    TemplateCategory,
    TemplateLifecycleStatus,
    TemplateReadinessStatus,
)

_DASH_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
_SEMVER_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_CFG_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rdcfg_[0-9a-f]{32}$")
_DS_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rdds_[0-9a-f]{32}$")
_PKG_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rdpkg_[0-9a-f]{32}$")
_ISO_CUR_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{3}$")


def _chk(val: str, pat: re.Pattern[str], label: str) -> str:
    if not isinstance(val, str) or not pat.fullmatch(val):
        raise ProcessingError(f"Invalid {label}: {val!r}", code=ErrorCode.CONFIGURATION_ERROR)
    return val


@dataclass(frozen=True, slots=True)
class DashboardId:
    value: str

    def __post_init__(self) -> None:
        _chk(self.value, _DASH_ID_RE, "DashboardId")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class DashboardConfigId:
    value: str

    def __post_init__(self) -> None:
        _chk(self.value, _CFG_ID_RE, "DashboardConfigId")

    @classmethod
    def generate(cls) -> DashboardConfigId:
        return cls(f"rdcfg_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class DashboardDatasetId:
    value: str

    def __post_init__(self) -> None:
        _chk(self.value, _DS_ID_RE, "DashboardDatasetId")

    @classmethod
    def generate(cls) -> DashboardDatasetId:
        return cls(f"rdds_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class DashboardPackageId:
    value: str

    def __post_init__(self) -> None:
        _chk(self.value, _PKG_ID_RE, "DashboardPackageId")

    @classmethod
    def generate(cls) -> DashboardPackageId:
        return cls(f"rdpkg_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


class VisualisationType(StrEnum):
    """All 16 technology-independent component types per RBI-9 §6."""

    KPI_CARD = "KPI_CARD"
    LINE_CHART = "LINE_CHART"
    BAR_CHART = "BAR_CHART"
    STACKED_BAR_CHART = "STACKED_BAR_CHART"
    AREA_CHART = "AREA_CHART"
    PIE_CHART = "PIE_CHART"
    DONUT_CHART = "DONUT_CHART"
    TABLE = "TABLE"
    PIVOT_TABLE = "PIVOT_TABLE"
    TREND_INDICATOR = "TREND_INDICATOR"
    RANKING_TABLE = "RANKING_TABLE"
    WATERFALL_CHART = "WATERFALL_CHART"
    SCATTER_PLOT = "SCATTER_PLOT"
    HEATMAP = "HEATMAP"
    DATA_QUALITY_INDICATOR = "DATA_QUALITY_INDICATOR"
    RECONCILIATION_INDICATOR = "RECONCILIATION_INDICATOR"


class DashboardFilterOperator(StrEnum):
    """All 10 validated filter operators per RBI-9 §7."""

    EQUALS = "EQUALS"
    NOT_EQUALS = "NOT_EQUALS"
    IN = "IN"
    NOT_IN = "NOT_IN"
    GREATER_THAN = "GREATER_THAN"
    LESS_THAN = "LESS_THAN"
    BETWEEN = "BETWEEN"
    CONTAINS = "CONTAINS"
    IS_NULL = "IS_NULL"
    IS_NOT_NULL = "IS_NOT_NULL"


class DashboardAvailabilityStatus(StrEnum):
    """Honest availability status for unsupported metrics/features per RBI-9 §10."""

    AVAILABLE = "AVAILABLE"
    NOT_AVAILABLE = "NOT_AVAILABLE"
    REQUIRES_CUSTOMER_DEFINITION = "REQUIRES_CUSTOMER_DEFINITION"
    REQUIRES_ADDITIONAL_DATA = "REQUIRES_ADDITIONAL_DATA"
    REQUIRES_REVIEW = "REQUIRES_REVIEW"
    NOT_IMPLEMENTED = "NOT_IMPLEMENTED"


class DashboardComparisonKind(StrEnum):
    PREVIOUS_PERIOD = "PREVIOUS_PERIOD"
    YOY = "YOY"
    MTD = "MTD"
    QTD = "QTD"
    YTD = "YTD"
    ROLLING = "ROLLING"


@dataclass(frozen=True, slots=True)
class DashboardFilterDefinition:
    filter_id: str
    dataset_ref: str
    field_ref: str
    data_type: str  # TEXT | INTEGER | DECIMAL | DATE | BOOL | IDENTIFIER
    allowed_operators: tuple[DashboardFilterOperator, ...]
    mandatory: bool = False
    default_value: Any = None
    available_values: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    restricted_access_tag: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "filter_id": self.filter_id,
            "dataset_ref": self.dataset_ref,
            "field_ref": self.field_ref,
            "data_type": self.data_type,
            "allowed_operators": [op.value for op in self.allowed_operators],
            "mandatory": self.mandatory,
            "default_value": self.default_value,
            "available_values": list(self.available_values),
            "dependencies": list(self.dependencies),
            "restricted_access_tag": self.restricted_access_tag,
        }


@dataclass(frozen=True, slots=True)
class DrillDownDefinition:
    drilldown_id: str
    starting_dataset: str
    levels: tuple[str, ...]  # e.g., ("business_unit", "account_category", "txn_category")
    hierarchy_name: str
    required_cardinality: RelationshipCardinality = RelationshipCardinality.MANY_TO_ONE
    expected_grain: str = ""
    propagate_filters: bool = True
    max_depth: int = 4
    restricted_dimensions: tuple[str, ...] = ()
    access_note: str = ""

    def __post_init__(self) -> None:
        if len(self.levels) < 2:
            raise ProcessingError(
                "DrillDownDefinition requires at least 2 levels.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_depth <= 0:
            raise ProcessingError(
                "DrillDownDefinition.max_depth must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "drilldown_id": self.drilldown_id,
            "starting_dataset": self.starting_dataset,
            "levels": list(self.levels),
            "hierarchy_name": self.hierarchy_name,
            "required_cardinality": self.required_cardinality.value,
            "expected_grain": self.expected_grain,
            "propagate_filters": self.propagate_filters,
            "max_depth": self.max_depth,
            "restricted_dimensions": list(self.restricted_dimensions),
            "access_note": self.access_note,
        }


@dataclass(frozen=True, slots=True)
class VisualisationComponentSpec:
    component_id: str
    component_type: VisualisationType
    title: str
    description: str
    source_dataset_id: str
    x_axis_field: str | None = None
    y_axis_measure: str | None = None
    series_field: str | None = None
    category_field: str | None = None
    grouping_fields: tuple[str, ...] = ()
    sort_field: str | None = None
    sort_descending: bool = True
    display_unit: str = ""
    number_format: str = ""
    currency_code: str | None = None
    date_format: str = "YYYY-MM-DD"
    empty_state_message: str = "No verified data available for the selected filters."
    quality_indicator_dataset: str | None = None
    supported_interactions: tuple[str, ...] = ()
    fallback_type: VisualisationType = VisualisationType.TABLE
    availability_status: DashboardAvailabilityStatus = DashboardAvailabilityStatus.AVAILABLE

    def to_dict(self) -> dict[str, Any]:
        return {
            "component_id": self.component_id,
            "component_type": self.component_type.value,
            "title": self.title,
            "description": self.description,
            "source_dataset_id": self.source_dataset_id,
            "x_axis_field": self.x_axis_field,
            "y_axis_measure": self.y_axis_measure,
            "series_field": self.series_field,
            "category_field": self.category_field,
            "grouping_fields": list(self.grouping_fields),
            "sort_field": self.sort_field,
            "sort_descending": self.sort_descending,
            "display_unit": self.display_unit,
            "number_format": self.number_format,
            "currency_code": self.currency_code,
            "date_format": self.date_format,
            "empty_state_message": self.empty_state_message,
            "quality_indicator_dataset": self.quality_indicator_dataset,
            "supported_interactions": list(self.supported_interactions),
            "fallback_type": self.fallback_type.value,
            "availability_status": self.availability_status.value,
        }


@dataclass(frozen=True, slots=True)
class DashboardSectionSpec:
    section_id: str
    title: str
    description: str
    order: int
    component_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "section_id": self.section_id,
            "title": self.title,
            "description": self.description,
            "order": self.order,
            "component_ids": list(self.component_ids),
        }


@dataclass(frozen=True, slots=True)
class DashboardMetricRef:
    metric_name: str
    metric_version: str | None = None
    mandatory: bool = False
    availability_status: DashboardAvailabilityStatus = (
        DashboardAvailabilityStatus.REQUIRES_CUSTOMER_DEFINITION
    )
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "metric_version": self.metric_version,
            "mandatory": self.mandatory,
            "availability_status": self.availability_status.value,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class DashboardDefinition:
    """Versioned, vendor-neutral master dashboard blueprint (immutable once approved)."""

    dashboard_id: DashboardId
    name: str
    description: str
    category: TemplateCategory
    business_purpose: str
    intended_audience: tuple[str, ...]
    template_id: str
    template_version: str
    version: str
    lifecycle_status: TemplateLifecycleStatus
    readiness_status: TemplateReadinessStatus
    sensitivity: DataSensitivityLevel
    required_models: tuple[str, ...] = ()
    required_datasets: tuple[str, ...] = ()
    required_metrics: tuple[DashboardMetricRef, ...] = ()
    sections: tuple[DashboardSectionSpec, ...] = ()
    components: tuple[VisualisationComponentSpec, ...] = ()
    filters: tuple[DashboardFilterDefinition, ...] = ()
    drilldowns: tuple[DrillDownDefinition, ...] = ()
    reporting_period_requirements: str = "Configurable reporting period"
    refresh_expectation: str = "On-demand batch refresh (no scheduler in RBI-9)"
    quality_requirements: tuple[str, ...] = ()
    known_limitations: tuple[str, ...] = ()
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.name.strip() or not self.description.strip():
            raise ProcessingError(
                "Dashboard name and description must not be empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        _chk(self.version, _SEMVER_RE, "Dashboard version")
        _chk(self.template_version, _SEMVER_RE, "template_version")

    def definition_fingerprint(self) -> str:
        return canonical_sha256(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "dashboard_id": self.dashboard_id.value,
            "name": self.name,
            "description": self.description,
            "category": self.category.value,
            "business_purpose": self.business_purpose,
            "intended_audience": list(self.intended_audience),
            "template_id": self.template_id,
            "template_version": self.template_version,
            "version": self.version,
            "lifecycle_status": self.lifecycle_status.value,
            "readiness_status": self.readiness_status.value,
            "sensitivity": self.sensitivity.value,
            "required_models": list(self.required_models),
            "required_datasets": list(self.required_datasets),
            "required_metrics": [m.to_dict() for m in self.required_metrics],
            "sections": [s.to_dict() for s in self.sections],
            "components": [c.to_dict() for c in self.components],
            "filters": [f.to_dict() for f in self.filters],
            "drilldowns": [d.to_dict() for d in self.drilldowns],
            "reporting_period_requirements": self.reporting_period_requirements,
            "refresh_expectation": self.refresh_expectation,
            "quality_requirements": list(self.quality_requirements),
            "known_limitations": list(self.known_limitations),
        }


@dataclass(frozen=True, slots=True)
class CustomerDashboardConfig:
    """Isolated customer-specific dashboard configuration pinned to exact master version."""

    config_id: DashboardConfigId
    dashboard_id: DashboardId
    dashboard_version: str
    tenant_id: str
    customer_ref: str
    config_version: int = 1
    selected_sections: tuple[str, ...] = ()
    selected_metrics: Mapping[str, str] = field(default_factory=dict)  # name -> exact version
    reporting_period: str = ""
    dimensions: tuple[str, ...] = ()
    filter_values: Mapping[str, Any] = field(default_factory=dict)
    hidden_component_ids: tuple[str, ...] = ()
    sort_overrides: Mapping[str, tuple[str, bool]] = field(default_factory=dict)
    display_currency: str | None = None
    comparison_kinds: tuple[DashboardComparisonKind, ...] = ()
    show_quality_warnings: bool = True
    allowed_access_tags: tuple[str, ...] = ()
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _chk(self.dashboard_version, _SEMVER_RE, "dashboard_version")
        if not self.tenant_id.strip() or not self.customer_ref.strip():
            raise ProcessingError(
                "CustomerDashboardConfig requires tenant_id and customer_ref.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.config_version <= 0:
            raise ProcessingError(
                "config_version must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.display_currency is not None and not _ISO_CUR_RE.fullmatch(
            self.display_currency.upper()
        ):
            raise ProcessingError(
                f"Invalid display_currency: {self.display_currency!r}.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def snapshot_fingerprint(self) -> str:
        return canonical_sha256(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_id": self.config_id.value,
            "dashboard_id": self.dashboard_id.value,
            "dashboard_version": self.dashboard_version,
            "tenant_id": self.tenant_id,
            "customer_ref": self.customer_ref,
            "config_version": self.config_version,
            "selected_sections": list(self.selected_sections),
            "selected_metrics": dict(sorted(self.selected_metrics.items())),
            "reporting_period": self.reporting_period,
            "dimensions": list(self.dimensions),
            "filter_values": dict(sorted(self.filter_values.items())),
            "hidden_component_ids": list(self.hidden_component_ids),
            "sort_overrides": {k: list(v) for k, v in sorted(self.sort_overrides.items())},
            "display_currency": self.display_currency,
            "comparison_kinds": [c.value for c in self.comparison_kinds],
            "show_quality_warnings": self.show_quality_warnings,
            "allowed_access_tags": list(self.allowed_access_tags),
        }


@dataclass(frozen=True, slots=True)
class DashboardDataset:
    """Prepared dashboard-ready dataset preserving Decimal precision, grain & lineage."""

    dataset_id: DashboardDatasetId
    logical_name: str
    dashboard_id: str
    dashboard_version: str
    config_ref: str
    source_dataset_refs: tuple[str, ...]
    model_version: str | None
    metric_versions: Mapping[str, str]
    calculation_execution_refs: tuple[str, ...]
    reporting_period: str
    dimensions: tuple[str, ...]
    measures: tuple[str, ...]
    data_grain: str
    field_types: Mapping[str, str]
    rows: tuple[Mapping[str, Any], ...]
    row_count: int
    data_freshness: str
    quality_status: str
    currency: str | None = None
    is_partial_period: bool = False
    missing_periods: tuple[str, ...] = ()
    created_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        def _ser(v: Any) -> Any:
            if isinstance(v, Decimal):
                return format(v, "f")
            return v

        return {
            "dataset_id": self.dataset_id.value,
            "logical_name": self.logical_name,
            "dashboard_id": self.dashboard_id,
            "dashboard_version": self.dashboard_version,
            "config_ref": self.config_ref,
            "source_dataset_refs": list(self.source_dataset_refs),
            "model_version": self.model_version,
            "metric_versions": dict(sorted(self.metric_versions.items())),
            "calculation_execution_refs": list(self.calculation_execution_refs),
            "reporting_period": self.reporting_period,
            "dimensions": list(self.dimensions),
            "measures": list(self.measures),
            "data_grain": self.data_grain,
            "field_types": dict(sorted(self.field_types.items())),
            "rows": [{k: _ser(v) for k, v in r.items()} for r in self.rows],
            "row_count": self.row_count,
            "data_freshness": self.data_freshness,
            "quality_status": self.quality_status,
            "currency": self.currency,
            "is_partial_period": self.is_partial_period,
            "missing_periods": list(self.missing_periods),
            "created_at": self.created_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class DashboardValidationIssue:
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
class DashboardValidationReport:
    valid: bool
    issues: tuple[DashboardValidationIssue, ...]
    fallback_components: Mapping[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "issues": [i.to_dict() for i in self.issues],
            "fallback_components": dict(sorted(self.fallback_components.items())),
        }


@dataclass(frozen=True, slots=True)
class DashboardPackageResult:
    package_id: DashboardPackageId
    dashboard_id: str
    dashboard_version: str
    config_ref: str
    release_eligibility: ReleaseEligibility
    quality_status: str
    package_dir: str
    file_checksums: Mapping[str, str]
    manifest_sha256: str
    artifact_id: str | None = None
    cache_hit: bool = False
    created_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_id": self.package_id.value,
            "dashboard_id": self.dashboard_id,
            "dashboard_version": self.dashboard_version,
            "config_ref": self.config_ref,
            "release_eligibility": self.release_eligibility.value,
            "quality_status": self.quality_status,
            "package_dir": self.package_dir,
            "file_checksums": dict(sorted(self.file_checksums.items())),
            "manifest_sha256": self.manifest_sha256,
            "artifact_id": self.artifact_id,
            "cache_hit": self.cache_hit,
            "created_at": self.created_at.isoformat(),
        }
