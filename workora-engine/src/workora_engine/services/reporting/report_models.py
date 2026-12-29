"""Immutable request, content, configuration & result models for RBI-8 Report Generation."""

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
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.services.reporting.reconciliation_models import ReleaseEligibility
from workora_engine.services.reporting.template_models import (
    SectionType,
    TemplateId,
    TemplateInstanceId,
)

_REPORT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rrep_[0-9a-f]{32}$")


@dataclass(frozen=True, slots=True)
class ReportGenerationId:
    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not _REPORT_ID_RE.fullmatch(self.value):
            raise ProcessingError(
                "Invalid ReportGenerationId format.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    @classmethod
    def generate(cls) -> ReportGenerationId:
        return cls(f"rrep_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


class ReportOutputFormat(StrEnum):
    XLSX = "XLSX"
    CSV = "CSV"
    PDF = "PDF"


class DeliveryPolicy(StrEnum):
    """Explicit delivery gating policies per RBI-8 §10."""

    APPROVED_ONLY = "APPROVED_ONLY"
    APPROVED_WITH_WARNINGS = "APPROVED_WITH_WARNINGS"
    REVIEW_EXPORT = "REVIEW_EXPORT"
    DIAGNOSTIC_EXPORT = "DIAGNOSTIC_EXPORT"


class ReportDeliveryStatus(StrEnum):
    """Distinct publication/delivery outcomes per RBI-8 §10."""

    APPROVED = "APPROVED"
    APPROVED_WITH_WARNINGS = "APPROVED_WITH_WARNINGS"
    REVIEW_ONLY = "REVIEW_ONLY"
    DIAGNOSTIC = "DIAGNOSTIC"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True, slots=True)
class ReportExportConfig:
    csv_delimiter: str = ","
    csv_include_bom: bool = False
    csv_null_representation: str = ""
    xlsx_max_rows_per_sheet: int = 100_000
    pdf_max_detail_rows_per_table: int = 50
    sanitize_spreadsheet_formulas: bool = True
    max_output_bytes: int = 512 * 1024 * 1024
    timeout_seconds: int = 300

    def __post_init__(self) -> None:
        if len(self.csv_delimiter) != 1:
            raise ProcessingError(
                "csv_delimiter must be a single character.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if (
            self.xlsx_max_rows_per_sheet < 2
            or self.pdf_max_detail_rows_per_table <= 0
            or self.max_output_bytes <= 0
            or self.timeout_seconds <= 0
        ):
            raise ProcessingError(
                "ReportExportConfig limits must be positive (xlsx_max_rows_per_sheet >= 2).",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def fingerprint(self) -> str:
        return canonical_sha256(
            {
                "csv_delimiter": self.csv_delimiter,
                "csv_include_bom": self.csv_include_bom,
                "csv_null_representation": self.csv_null_representation,
                "xlsx_max_rows_per_sheet": self.xlsx_max_rows_per_sheet,
                "pdf_max_detail_rows_per_table": self.pdf_max_detail_rows_per_table,
                "sanitize_spreadsheet_formulas": self.sanitize_spreadsheet_formulas,
                "max_output_bytes": self.max_output_bytes,
            }
        )


@dataclass(frozen=True, slots=True)
class ReportGenerationRequest:
    """Validated exact-version report generation request per RBI-8 §4."""

    report_id: ReportGenerationId
    tenant_id: str
    customer_ref: str
    template_id: TemplateId
    template_version: str
    instance_id: TemplateInstanceId
    config_version: int
    reporting_period: str
    requested_formats: tuple[ReportOutputFormat, ...]
    delivery_policy: DeliveryPolicy = DeliveryPolicy.APPROVED_WITH_WARNINGS
    model_version: str | None = None
    metric_versions: Mapping[str, str] = field(default_factory=dict)
    calculation_execution_ids: tuple[str, ...] = ()
    quality_assessment_refs: tuple[str, ...] = ()
    reconciliation_refs: tuple[str, ...] = ()
    optional_sections: tuple[str, ...] = ()
    requesting_actor: str = "system"
    report_version: int = 1
    parent_report_id: str | None = None
    export_config: ReportExportConfig = field(default_factory=ReportExportConfig)
    job_id: JobId = field(default_factory=JobId.generate)
    execution_id: ExecutionId = field(default_factory=ExecutionId.generate)
    requested_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.tenant_id.strip() or not self.customer_ref.strip():
            raise ProcessingError(
                "ReportGenerationRequest requires non-empty tenant_id and customer_ref.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not self.requested_formats:
            raise ProcessingError(
                "requested_formats must include at least one output format.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.config_version <= 0 or self.report_version <= 0:
            raise ProcessingError(
                "config_version and report_version must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )


@dataclass(frozen=True, slots=True)
class ReportColumnSpec:
    name: str
    data_type: str = "TEXT"  # TEXT | DECIMAL | INTEGER | DATE | PERCENTAGE | IDENTIFIER
    is_numeric: bool = False
    format_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "data_type": self.data_type,
            "is_numeric": self.is_numeric,
            "format_hint": self.format_hint,
        }


@dataclass(frozen=True, slots=True)
class ReportTable:
    """Format-independent table payload (never calculates values during rendering)."""

    table_id: str
    title: str
    columns: tuple[ReportColumnSpec, ...]
    rows: tuple[Mapping[str, str], ...]
    dataset_kind: str = "detail"  # summary | detail | kpi | exceptions | reconciliation
    totals: Mapping[str, str] = field(default_factory=dict)
    source_lineage: str = ""

    @property
    def numeric_columns(self) -> frozenset[str]:
        return frozenset(c.name for c in self.columns if c.is_numeric)

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)


@dataclass(frozen=True, slots=True)
class ReportKpiItem:
    metric_name: str
    display_name: str
    metric_id: str
    metric_version: str
    raw_value: Decimal | None
    formatted_value: str
    currency_or_unit: str
    reporting_period: str
    comparison_period: str = ""
    variance_value: str = ""
    quality_status: str = "VALID"
    lineage_ref: str = ""


@dataclass(frozen=True, slots=True)
class ReportSection:
    section_id: str
    section_type: SectionType
    title: str
    summary_lines: tuple[str, ...] = ()
    kpis: tuple[ReportKpiItem, ...] = ()
    tables: tuple[ReportTable, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReportMethodology:
    metric_definitions: tuple[str, ...]
    filters: tuple[str, ...]
    reporting_period: str
    currency_rules: tuple[str, ...]
    rounding_rules: tuple[str, ...]
    source_datasets: tuple[str, ...]
    known_limitations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReportMetadata:
    report_id: str
    report_version: int
    title: str
    subtitle: str
    customer_ref: str
    reporting_period: str
    generated_at: str
    template_id: str
    template_name: str
    template_version: str
    data_freshness: str
    delivery_status: ReportDeliveryStatus
    reconciliation_status: str
    release_eligibility: ReleaseEligibility
    warnings: tuple[str, ...] = ()
    parent_report_id: str | None = None


@dataclass(frozen=True, slots=True)
class ReportContent:
    """Format-independent validated report content consumed by XLSX, CSV & PDF renderers."""

    metadata: ReportMetadata
    executive_findings: tuple[str, ...]
    kpis: tuple[ReportKpiItem, ...]
    sections: tuple[ReportSection, ...]
    quality_rows: tuple[Mapping[str, str], ...]
    exception_rows: tuple[Mapping[str, str], ...]
    reconciliation_rows: tuple[Mapping[str, str], ...]
    methodology: ReportMethodology
    lineage: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class GeneratedReportArtifact:
    output_format: ReportOutputFormat
    relative_name: str
    file_format: str
    mime_type: str
    size_bytes: int
    sha256: str
    record_count: int
    validated: bool
    validation_notes: str = ""
    artifact_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_format": self.output_format.value,
            "relative_name": self.relative_name,
            "file_format": self.file_format,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "record_count": self.record_count,
            "validated": self.validated,
            "validation_notes": self.validation_notes,
            "artifact_id": self.artifact_id,
        }


@dataclass(frozen=True, slots=True)
class ReportGenerationResult:
    """Complete auditable outcome of an RBI-8 report generation run."""

    report_id: ReportGenerationId
    report_version: int
    parent_report_id: str | None
    job_id: JobId
    execution_id: ExecutionId
    delivery_status: ReportDeliveryStatus
    release_eligibility: ReleaseEligibility
    artifacts: tuple[GeneratedReportArtifact, ...]
    warnings: tuple[str, ...]
    errors: tuple[str, ...]
    lineage: Mapping[str, Any]
    cache_hit: bool = False
    created_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id.value,
            "report_version": self.report_version,
            "parent_report_id": self.parent_report_id,
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "delivery_status": self.delivery_status.value,
            "release_eligibility": self.release_eligibility.value,
            "artifacts": [a.to_dict() for a in self.artifacts],
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "lineage": dict(self.lineage),
            "cache_hit": self.cache_hit,
            "created_at": self.created_at.isoformat(),
        }
