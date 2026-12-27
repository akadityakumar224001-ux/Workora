"""Immutable, type-safe models for Milestone E5 standardisation and consolidation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from workora_engine.core.exceptions import ErrorCode
from workora_engine.core.models import (
    ExecutionId,
    ExecutionManifest,
    FileId,
    JobId,
    OutputArtifactRef,
    canonical_sha256,
)
from workora_engine.core.status import ExceptionSeverity, QualityStatus
from workora_engine.ingestion.models import FileMetadata
from workora_engine.schema.models import (
    DEFAULT_NULL_TOKENS,
    DatasetSchema,
    InferredDataType,
    MappingReport,
)


class ProcessingMode(StrEnum):
    """Strictness policy when transforming and standardising records."""

    STRICT = "STRICT"
    PERMISSIVE = "PERMISSIVE"


class UnmappedColumnPolicy(StrEnum):
    """How columns not mapped to canonical fields are handled."""

    RETAIN_SEPARATE = "RETAIN_SEPARATE"
    INCLUDE_WITH_PREFIX = "INCLUDE_WITH_PREFIX"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    REJECT = "REJECT"


class TextCaseMode(StrEnum):
    """Optional explicit text case normalisation (NONE preserves business meaning)."""

    NONE = "NONE"
    LOWER = "LOWER"
    UPPER = "UPPER"
    TITLE = "TITLE"


class RoundingMode(StrEnum):
    """Explicit decimal rounding policy (NONE never silently rounds financial values)."""

    NONE = "NONE"
    HALF_UP = "HALF_UP"
    HALF_EVEN = "HALF_EVEN"
    DOWN = "DOWN"
    UP = "UP"


class RecordOutcome(StrEnum):
    """Per-record standardisation outcome."""

    ACCEPTED = "ACCEPTED"
    ACCEPTED_WITH_WARNINGS = "ACCEPTED_WITH_WARNINGS"
    REJECTED = "REJECTED"


class OutputFormat(StrEnum):
    """Supported/requested consolidated deliverable formats."""

    CSV = "CSV"
    XLSX = "XLSX"
    PARQUET = "PARQUET"


class RuleOperation(StrEnum):
    """Declarative transformation operations (no arbitrary code execution)."""

    TRIM_TEXT = "TRIM_TEXT"
    NORMALISE_WHITESPACE = "NORMALISE_WHITESPACE"
    CASE_NORMALISE = "CASE_NORMALISE"
    UNICODE_NORMALISE = "UNICODE_NORMALISE"
    STANDARDISE_NULLS = "STANDARDISE_NULLS"
    PARSE_DATE = "PARSE_DATE"
    PARSE_DATETIME = "PARSE_DATETIME"
    PARSE_INTEGER = "PARSE_INTEGER"
    PARSE_DECIMAL = "PARSE_DECIMAL"
    PARSE_CURRENCY = "PARSE_CURRENCY"
    PARSE_PERCENTAGE = "PARSE_PERCENTAGE"
    PARSE_BOOLEAN = "PARSE_BOOLEAN"
    PRESERVE_IDENTIFIER = "PRESERVE_IDENTIFIER"
    VALUE_MAP = "VALUE_MAP"
    DERIVE_DECIMAL_EXPR = "DERIVE_DECIMAL_EXPR"
    REQUIRE_NON_NULL = "REQUIRE_NON_NULL"


class RuleErrorMode(StrEnum):
    """Action taken when a transformation rule fails for a record."""

    REJECT_RECORD = "REJECT_RECORD"
    WARN_KEEP_ORIGINAL = "WARN_KEEP_ORIGINAL"
    FAIL_JOB = "FAIL_JOB"


@dataclass(frozen=True, slots=True)
class FieldStandardisationConfig:
    """Per-field deterministic standardisation rules."""

    field_name: str
    target_type: InferredDataType = InferredDataType.TEXT
    required: bool = False
    allow_null: bool = True
    trim_text: bool = True
    normalise_whitespace: bool = False
    case_mode: TextCaseMode = TextCaseMode.NONE
    unicode_form: str = "NFKC"
    input_date_formats: tuple[str, ...] = ()
    output_date_format: str = "%Y-%m-%d"
    assume_timezone: str | None = None
    output_timezone: str | None = None
    decimal_separator: str = "."
    thousands_separator: str = ","
    rounding_mode: RoundingMode = RoundingMode.NONE
    decimal_places: int | None = None
    default_currency: str | None = None
    require_currency: bool = False
    preserve_leading_zeros: bool = True
    max_length: int | None = None
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "target_type": self.target_type.value,
            "required": self.required,
            "allow_null": self.allow_null,
            "trim_text": self.trim_text,
            "normalise_whitespace": self.normalise_whitespace,
            "case_mode": self.case_mode.value,
            "unicode_form": self.unicode_form,
            "input_date_formats": list(self.input_date_formats),
            "output_date_format": self.output_date_format,
            "assume_timezone": self.assume_timezone,
            "output_timezone": self.output_timezone,
            "decimal_separator": self.decimal_separator,
            "thousands_separator": self.thousands_separator,
            "rounding_mode": self.rounding_mode.value,
            "decimal_places": self.decimal_places,
            "default_currency": self.default_currency,
            "require_currency": self.require_currency,
            "preserve_leading_zeros": self.preserve_leading_zeros,
            "max_length": self.max_length,
            "null_tokens": list(self.null_tokens),
        }


@dataclass(frozen=True, slots=True)
class TransformationRule:
    """Declarative, validated transformation rule (zero arbitrary Python eval)."""

    rule_id: str
    input_field: str
    output_field: str
    operation: RuleOperation
    params: Mapping[str, Any] = field(default_factory=dict)
    required: bool = False
    error_mode: RuleErrorMode = RuleErrorMode.REJECT_RECORD

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "input_field": self.input_field,
            "output_field": self.output_field,
            "operation": self.operation.value,
            "params": dict(sorted(self.params.items())),
            "required": self.required,
            "error_mode": self.error_mode.value,
        }


@dataclass(frozen=True, slots=True)
class ConsolidationSource:
    """One accepted E3 file + E4 schema + E4 mapping report ready for consolidation."""

    file_metadata: FileMetadata
    schema: DatasetSchema
    mapping_report: MappingReport
    priority: int = 100
    worksheet_name: str | None = None


@dataclass(frozen=True, slots=True)
class ConsolidationConfig:
    """Validated configuration governing standardisation, consolidation, and outputs."""

    canonical_column_order: tuple[str, ...]
    field_configs: Mapping[str, FieldStandardisationConfig]
    config_version: str = "1.0.0"
    pipeline_version: str = "0.5.0"
    mode: ProcessingMode = ProcessingMode.PERMISSIVE
    transformation_rules: tuple[TransformationRule, ...] = ()
    unmapped_policy: UnmappedColumnPolicy = UnmappedColumnPolicy.RETAIN_SEPARATE
    include_lineage_columns: bool = True
    include_source_filename_in_output: bool = False
    max_rejection_rate_percent: float = 5.0
    halt_on_rejection_threshold: bool = True
    output_formats: tuple[OutputFormat, ...] = (OutputFormat.CSV,)
    sanitize_formula_injection: bool = True
    csv_chunk_size_rows: int = 10_000
    excel_max_rows: int = 1_048_576
    execution_timeout_seconds: int = 1800
    max_temp_storage_bytes: int = 1_073_741_824
    max_exception_records_in_memory: int = 10_000
    expose_original_values_in_reports: bool = False
    enforce_idempotency: bool = True
    verify_source_hashes: bool = True
    null_output_value: str = ""

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "config_version": self.config_version,
            "pipeline_version": self.pipeline_version,
            "mode": self.mode.value,
            "canonical_column_order": list(self.canonical_column_order),
            "field_configs": {
                k: self.field_configs[k].to_canonical_dict()
                for k in sorted(self.field_configs.keys())
            },
            "transformation_rules": [r.to_canonical_dict() for r in self.transformation_rules],
            "unmapped_policy": self.unmapped_policy.value,
            "include_lineage_columns": self.include_lineage_columns,
            "include_source_filename_in_output": self.include_source_filename_in_output,
            "max_rejection_rate_percent": self.max_rejection_rate_percent,
            "halt_on_rejection_threshold": self.halt_on_rejection_threshold,
            "output_formats": [f.value for f in self.output_formats],
            "sanitize_formula_injection": self.sanitize_formula_injection,
            "null_output_value": self.null_output_value,
        }

    def config_fingerprint(self) -> str:
        return canonical_sha256(self.to_canonical_dict())


@dataclass(frozen=True, slots=True)
class RecordIssue:
    """Structured exception or warning linked to one source record and field."""

    source_file_id: str
    source_worksheet: str
    source_row_number: int
    field: str
    original_value: str | None
    transformation_attempted: str
    error_code: ErrorCode
    severity: ExceptionSeverity
    explanation: str
    recommended_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_file_id": self.source_file_id,
            "source_worksheet": self.source_worksheet,
            "source_row_number": self.source_row_number,
            "field": self.field,
            "original_value": self.original_value,
            "transformation_attempted": self.transformation_attempted,
            "error_code": self.error_code.value,
            "severity": self.severity.value,
            "explanation": self.explanation,
            "recommended_action": self.recommended_action,
        }


@dataclass(frozen=True, slots=True)
class FieldLineageEntry:
    """Tracks source column -> canonical field mapping and applied rules."""

    source_file_id: str
    source_worksheet: str | None
    source_column: str
    normalised_column: str
    canonical_field: str | None
    mapping_method: str
    rules_applied: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_file_id": self.source_file_id,
            "source_worksheet": self.source_worksheet,
            "source_column": self.source_column,
            "normalised_column": self.normalised_column,
            "canonical_field": self.canonical_field,
            "mapping_method": self.mapping_method,
            "rules_applied": list(self.rules_applied),
        }


@dataclass(frozen=True, slots=True)
class TransformationExecutionSummary:
    """Aggregate execution statistics for one transformation rule."""

    rule_id: str
    operation: str
    input_field: str
    output_field: str
    invocations: int
    changed_count: int
    warning_count: int
    rejected_count: int
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "operation": self.operation,
            "input_field": self.input_field,
            "output_field": self.output_field,
            "invocations": self.invocations,
            "changed_count": self.changed_count,
            "warning_count": self.warning_count,
            "rejected_count": self.rejected_count,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class ConsolidationResult:
    """Verified outcome of a multi-file standardisation and consolidation run."""

    job_id: JobId
    execution_id: ExecutionId
    idempotency_fingerprint: str
    config_version: str
    config_fingerprint: str
    pipeline_version: str
    input_file_count: int
    input_record_count: int
    accepted_record_count: int
    warning_record_count: int
    rejected_record_count: int
    output_record_count: int
    unmapped_columns_retained: tuple[str, ...]
    output_artifacts: tuple[OutputArtifactRef, ...]
    manifest: ExecutionManifest
    quality_status: QualityStatus
    transformation_summaries: tuple[TransformationExecutionSummary, ...]
    field_lineage: tuple[FieldLineageEntry, ...]
    duration_ms: int
    peak_memory_bytes: int | None
    reconciliation_ok: bool
    skipped_duplicate_execution: bool = False
    recommended_delivery_formats: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def source_file_ids(self) -> tuple[FileId, ...]:
        seen: dict[str, FileId] = {}
        for entry in self.field_lineage:
            if entry.source_file_id not in seen:
                seen[entry.source_file_id] = FileId(entry.source_file_id)
        return tuple(seen.values())

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "idempotency_fingerprint": self.idempotency_fingerprint,
            "config_version": self.config_version,
            "config_fingerprint": self.config_fingerprint,
            "pipeline_version": self.pipeline_version,
            "input_file_count": self.input_file_count,
            "input_record_count": self.input_record_count,
            "accepted_record_count": self.accepted_record_count,
            "warning_record_count": self.warning_record_count,
            "rejected_record_count": self.rejected_record_count,
            "output_record_count": self.output_record_count,
            "reconciliation_ok": self.reconciliation_ok,
            "quality_status": self.quality_status.value,
            "skipped_duplicate_execution": self.skipped_duplicate_execution,
            "unmapped_columns_retained": list(self.unmapped_columns_retained),
            "recommended_delivery_formats": list(self.recommended_delivery_formats),
            "output_artifacts": [
                {
                    "artifact_id": a.artifact_id,
                    "storage_key": a.storage_key,
                    "format": a.format,
                    "size_bytes": a.size_bytes,
                    "sha256": a.sha256,
                    "record_count": a.record_count,
                }
                for a in self.output_artifacts
            ],
            "duration_ms": self.duration_ms,
            "peak_memory_bytes": self.peak_memory_bytes,
            "warnings": list(self.warnings),
            "errors": list(self.errors),
        }
