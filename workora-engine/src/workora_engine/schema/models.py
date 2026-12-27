"""Immutable type-safe models for Milestone E4 schema discovery, profiling, and mapping."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode
from workora_engine.core.models import FileId, utc_now
from workora_engine.core.status import ExceptionSeverity

DEFAULT_NULL_TOKENS: Final[tuple[str, ...]] = ("", "null", "n/a", "na", "none", "nil", "-")
DEFAULT_SENSITIVE_COLUMN_PATTERNS: Final[tuple[str, ...]] = (
    "email",
    "phone",
    "tel",
    "mobile",
    "ssn",
    "social_security",
    "tax_id",
    "pan",
    "aadhaar",
    "gstin",
    "iban",
    "account",
    "bank",
    "card",
    "cvv",
    "password",
    "secret",
    "token",
    "api_key",
    "salary",
    "dob",
    "birth",
    "address",
    "passport",
)


class InferredDataType(StrEnum):
    """Supported inferred column data types per Milestone E4 §3."""

    TEXT = "TEXT"
    INTEGER = "INTEGER"
    DECIMAL = "DECIMAL"
    BOOLEAN = "BOOLEAN"
    DATE = "DATE"
    DATETIME = "DATETIME"
    TIME = "TIME"
    CURRENCY = "CURRENCY"
    PERCENTAGE = "PERCENTAGE"
    IDENTIFIER = "IDENTIFIER"
    MIXED = "MIXED"
    UNKNOWN = "UNKNOWN"


class EvidenceLevel(StrEnum):
    """Heuristic evidence strength (NOT a statistically calibrated probability)."""

    STRONG = "STRONG"
    MODERATE = "MODERATE"
    WEAK = "WEAK"
    NONE = "NONE"


class StatisticMode(StrEnum):
    """Whether profiling statistics represent the entire dataset, a sample, or an approximation."""

    EXACT = "EXACT"
    SAMPLED = "SAMPLED"
    APPROXIMATE = "APPROXIMATE"


class ProfilingDepth(StrEnum):
    """Configurable profiling depth."""

    SCHEMA_ONLY = "SCHEMA_ONLY"
    SAMPLE = "SAMPLE"
    FULL = "FULL"


class MappingMethod(StrEnum):
    """Explainable method used to propose or assign a column mapping."""

    MANUAL_OVERRIDE = "MANUAL_OVERRIDE"
    EXACT = "EXACT"
    NORMALISED = "NORMALISED"
    CONFIGURED_ALIAS = "CONFIGURED_ALIAS"
    TOKEN_SIMILARITY = "TOKEN_SIMILARITY"
    SEMANTIC_SIMILARITY = "SEMANTIC_SIMILARITY"
    NONE = "NONE"


class MappingConfidence(StrEnum):
    """Heuristic mapping confidence category."""

    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    NONE = "NONE"


class MappingOutcome(StrEnum):
    """Mapping safety decision per Milestone E4 §7."""

    AUTO_APPROVED = "AUTO_APPROVED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    UNMAPPED = "UNMAPPED"


class DriftSeverity(StrEnum):
    """Schema drift classification per Milestone E4 §10."""

    INFORMATIONAL = "INFORMATIONAL"
    WARNING = "WARNING"
    BREAKING = "BREAKING"


class SchemaCompatibilityStatus(StrEnum):
    """Pairwise schema comparison classification."""

    EXACT_MATCH = "EXACT_MATCH"
    REORDERED_EQUIVALENT = "REORDERED_EQUIVALENT"
    SIMILAR_RENAMED = "SIMILAR_RENAMED"
    TYPE_CONFLICT = "TYPE_CONFLICT"
    MISSING_OR_EXTRA_COLUMNS = "MISSING_OR_EXTRA_COLUMNS"
    INCOMPATIBLE = "INCOMPATIBLE"


def generate_schema_id() -> str:
    return f"sch_{uuid4().hex}"


def generate_override_id() -> str:
    return f"ovr_{uuid4().hex}"


@dataclass(frozen=True, slots=True)
class SchemaIssue:
    """Structured error/warning emitted by schema discovery, profiling, mapping, or drift."""

    error_code: ErrorCode
    component: str
    source_reference: str
    severity: ExceptionSeverity
    message: str
    technical_diagnostic: str
    processing_impact: str

    def to_customer_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code.value,
            "component": self.component,
            "source_reference": self.source_reference,
            "severity": self.severity.value,
            "message": self.message,
            "processing_impact": self.processing_impact,
        }

    def to_diagnostic_dict(self) -> dict[str, Any]:
        payload = self.to_customer_dict()
        payload["technical_diagnostic"] = self.technical_diagnostic
        return payload


@dataclass(frozen=True, slots=True)
class NormalisedColumn:
    """Preserves both original and deterministically normalised column names."""

    position: int
    original_name: str
    normalised_name: str
    collision_resolved: bool = False
    was_blank: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "original_name": self.original_name,
            "normalised_name": self.normalised_name,
            "collision_resolved": self.collision_resolved,
            "was_blank": self.was_blank,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class TypeInferenceResult:
    """Heuristic data-type inference result with explicit ambiguity indicators."""

    inferred_type: InferredDataType
    evidence_level: EvidenceLevel
    detection_method: str
    sample_size: int
    non_null_sample_size: int
    ambiguity_indicators: tuple[str, ...] = ()
    detected_date_formats: tuple[str, ...] = ()
    detected_currencies: tuple[str, ...] = ()
    type_counts: Mapping[str, int] = field(default_factory=dict)
    has_leading_zeros: bool = False
    numeric_pattern_notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "inferred_type": self.inferred_type.value,
            "evidence_level": self.evidence_level.value,
            "detection_method": self.detection_method,
            "sample_size": self.sample_size,
            "non_null_sample_size": self.non_null_sample_size,
            "ambiguity_indicators": list(self.ambiguity_indicators),
            "detected_date_formats": list(self.detected_date_formats),
            "detected_currencies": list(self.detected_currencies),
            "type_counts": dict(self.type_counts),
            "has_leading_zeros": self.has_leading_zeros,
            "numeric_pattern_notes": list(self.numeric_pattern_notes),
        }


@dataclass(frozen=True, slots=True)
class ValueFrequency:
    """Common value frequency entry (value may be redacted for privacy)."""

    value: str
    count: int

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "count": self.count}


@dataclass(frozen=True, slots=True)
class NumericSummary:
    """Exact Decimal sum/min/max and online mean/population-stddev summary."""

    count: int
    minimum: str
    maximum: str
    total: str
    mean: str
    stddev: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "total": self.total,
            "mean": self.mean,
            "stddev": self.stddev,
        }


@dataclass(frozen=True, slots=True)
class ColumnProfile:
    """Complete profiling and type-inference metadata for one column."""

    position: int
    original_name: str
    normalised_name: str
    inferred_type: TypeInferenceResult
    statistic_mode: StatisticMode
    total_records: int
    non_null_records: int
    null_records: int
    null_percentage: float
    distinct_count: int
    distinct_is_approximate: bool
    duplicate_frequency: int
    is_empty: bool
    is_constant: bool
    is_identifier_candidate: bool
    is_primary_key_candidate: bool
    min_value: str | None = None
    max_value: str | None = None
    numeric_summary: NumericSummary | None = None
    date_range: tuple[str, str] | None = None
    common_values: tuple[ValueFrequency, ...] = ()
    sample_values: tuple[str, ...] = ()
    sample_values_suppressed_reason: str | None = None
    invalid_pattern_count: int = 0
    mixed_type_count: int = 0
    collision_resolved: bool = False
    was_blank_header: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "original_name": self.original_name,
            "normalised_name": self.normalised_name,
            "inferred_type": self.inferred_type.to_dict(),
            "statistic_mode": self.statistic_mode.value,
            "total_records": self.total_records,
            "non_null_records": self.non_null_records,
            "null_records": self.null_records,
            "null_percentage": round(self.null_percentage, 4),
            "distinct_count": self.distinct_count,
            "distinct_is_approximate": self.distinct_is_approximate,
            "duplicate_frequency": self.duplicate_frequency,
            "is_empty": self.is_empty,
            "is_constant": self.is_constant,
            "is_identifier_candidate": self.is_identifier_candidate,
            "is_primary_key_candidate": self.is_primary_key_candidate,
            "min_value": self.min_value,
            "max_value": self.max_value,
            "numeric_summary": (
                self.numeric_summary.to_dict() if self.numeric_summary is not None else None
            ),
            "date_range": list(self.date_range) if self.date_range is not None else None,
            "common_values": [item.to_dict() for item in self.common_values],
            "sample_values": list(self.sample_values),
            "sample_values_suppressed_reason": self.sample_values_suppressed_reason,
            "invalid_pattern_count": self.invalid_pattern_count,
            "mixed_type_count": self.mixed_type_count,
            "collision_resolved": self.collision_resolved,
            "was_blank_header": self.was_blank_header,
        }


@dataclass(frozen=True, slots=True)
class DatasetSchema:
    """Discovered schema, profiling statistics, and fingerprints for one table/sheet."""

    schema_id: str
    source_file_id: FileId | None
    source_filename: str
    source_format: str
    worksheet_name: str | None
    schema_version: str
    fingerprint: str
    order_insensitive_fingerprint: str
    columns: tuple[ColumnProfile, ...]
    duplicate_original_columns: tuple[str, ...]
    normalisation_collisions: tuple[str, ...]
    primary_key_candidates: tuple[str, ...]
    rows_inspected: int
    total_rows_known: int | None
    statistic_mode: StatisticMode
    profiling_depth: ProfilingDepth
    duration_ms: int
    peak_memory_bytes: int | None
    issues: tuple[SchemaIssue, ...] = ()
    discovered_at: datetime = field(default_factory=utc_now)

    def to_dict(self, *, include_diagnostics: bool = False) -> dict[str, Any]:
        issues_payload = [
            issue.to_diagnostic_dict() if include_diagnostics else issue.to_customer_dict()
            for issue in self.issues
        ]
        return {
            "schema_id": self.schema_id,
            "source_file_id": (
                self.source_file_id.value if self.source_file_id is not None else None
            ),
            "source_filename": self.source_filename,
            "source_format": self.source_format,
            "worksheet_name": self.worksheet_name,
            "schema_version": self.schema_version,
            "fingerprint": self.fingerprint,
            "order_insensitive_fingerprint": self.order_insensitive_fingerprint,
            "column_count": len(self.columns),
            "columns": [col.to_dict() for col in self.columns],
            "duplicate_original_columns": list(self.duplicate_original_columns),
            "normalisation_collisions": list(self.normalisation_collisions),
            "primary_key_candidates": list(self.primary_key_candidates),
            "rows_inspected": self.rows_inspected,
            "total_rows_known": self.total_rows_known,
            "statistic_mode": self.statistic_mode.value,
            "profiling_depth": self.profiling_depth.value,
            "duration_ms": self.duration_ms,
            "peak_memory_bytes": self.peak_memory_bytes,
            "issues": issues_payload,
            "discovered_at": self.discovered_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class ProfilingConfig:
    """Validated configuration controlling schema discovery and privacy-safe profiling."""

    depth: ProfilingDepth = ProfilingDepth.SAMPLE
    sample_row_limit: int = 10_000
    max_distinct_tracked: int = 50_000
    max_columns: int = 500
    max_sample_values: int = 5
    max_common_values: int = 5
    expose_sample_values: bool = False
    redact_sample_patterns: bool = True
    min_evidence_rows: int = 5
    max_profiling_seconds: int = 300
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS
    schema_version: str = "1.0.0"
    sensitive_column_patterns: tuple[str, ...] = DEFAULT_SENSITIVE_COLUMN_PATTERNS

    def __post_init__(self) -> None:
        if self.sample_row_limit <= 0:
            raise ValueError("sample_row_limit must be positive.")
        if self.max_distinct_tracked <= 0:
            raise ValueError("max_distinct_tracked must be positive.")
        if self.max_columns <= 0:
            raise ValueError("max_columns must be positive.")
        if self.max_sample_values < 0 or self.max_common_values < 0:
            raise ValueError("sample/common value counts must be non-negative.")
        if self.min_evidence_rows <= 0:
            raise ValueError("min_evidence_rows must be positive.")
        if self.max_profiling_seconds <= 0:
            raise ValueError("max_profiling_seconds must be positive.")
        if not self.schema_version.strip():
            raise ValueError("schema_version must not be empty.")


@dataclass(frozen=True, slots=True)
class CanonicalFieldSpec:
    """Definition of one target canonical business field for column mapping."""

    name: str
    expected_type: InferredDataType
    required: bool = False
    aliases: tuple[str, ...] = ()
    forbidden_conflicts: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True, slots=True)
class ManualOverrideRecord:
    """Immutable audit record capturing a human mapping override."""

    override_id: str
    source_file: str
    worksheet_name: str | None
    original_column: str
    normalised_column: str
    previous_canonical_field: str | None
    override_canonical_field: str | None
    reason: str
    approved_by: str
    recorded_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "override_id": self.override_id,
            "source_file": self.source_file,
            "worksheet_name": self.worksheet_name,
            "original_column": self.original_column,
            "normalised_column": self.normalised_column,
            "previous_canonical_field": self.previous_canonical_field,
            "override_canonical_field": self.override_canonical_field,
            "reason": self.reason,
            "approved_by": self.approved_by,
            "recorded_at": self.recorded_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class MappingPolicy:
    """Configurable column mapping rules and approval thresholds."""

    schema_version: str
    canonical_fields: tuple[CanonicalFieldSpec, ...]
    auto_approve_exact: bool = True
    auto_approve_normalised: bool = True
    auto_approve_configured_alias: bool = True
    review_token_similarity_threshold: float = 0.50
    min_semantic_similarity_threshold: float = 0.60
    allow_auto_approve_with_type_mismatch: bool = False
    manual_overrides: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ColumnMapping:
    """Explainable mapping suggestion or decision for one source column."""

    source_file: str
    worksheet_name: str | None
    original_column: str
    normalised_column: str
    proposed_canonical_field: str | None
    method: MappingMethod
    evidence: tuple[str, ...]
    confidence: MappingConfidence
    type_compatible: bool | None
    conflict_warnings: tuple[str, ...]
    outcome: MappingOutcome
    manual_override: ManualOverrideRecord | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "worksheet_name": self.worksheet_name,
            "original_column": self.original_column,
            "normalised_column": self.normalised_column,
            "proposed_canonical_field": self.proposed_canonical_field,
            "method": self.method.value,
            "evidence": list(self.evidence),
            "confidence": self.confidence.value,
            "type_compatible": self.type_compatible,
            "conflict_warnings": list(self.conflict_warnings),
            "outcome": self.outcome.value,
            "manual_override": (
                self.manual_override.to_dict() if self.manual_override is not None else None
            ),
        }


@dataclass(frozen=True, slots=True)
class MappingReport:
    """Structured mapping outcome for one discovered dataset schema."""

    source_file: str
    worksheet_name: str | None
    schema_version: str
    mappings: tuple[ColumnMapping, ...]
    required_fields_unmapped: tuple[str, ...]
    conflicts: tuple[str, ...]
    manual_overrides: tuple[ManualOverrideRecord, ...]
    issues: tuple[SchemaIssue, ...] = ()

    @property
    def auto_approved(self) -> tuple[ColumnMapping, ...]:
        return tuple(m for m in self.mappings if m.outcome is MappingOutcome.AUTO_APPROVED)

    @property
    def review_required(self) -> tuple[ColumnMapping, ...]:
        return tuple(m for m in self.mappings if m.outcome is MappingOutcome.REVIEW_REQUIRED)

    @property
    def unmapped(self) -> tuple[ColumnMapping, ...]:
        return tuple(m for m in self.mappings if m.outcome is MappingOutcome.UNMAPPED)

    @property
    def can_auto_proceed(self) -> bool:
        """Return True only when zero conflicts, review items, or missing required fields exist."""
        return (
            len(self.required_fields_unmapped) == 0
            and len(self.conflicts) == 0
            and len(self.review_required) == 0
        )

    def to_dict(self, *, include_diagnostics: bool = False) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "worksheet_name": self.worksheet_name,
            "schema_version": self.schema_version,
            "can_auto_proceed": self.can_auto_proceed,
            "auto_approved_count": len(self.auto_approved),
            "review_required_count": len(self.review_required),
            "unmapped_count": len(self.unmapped),
            "required_fields_unmapped": list(self.required_fields_unmapped),
            "conflicts": list(self.conflicts),
            "mappings": [m.to_dict() for m in self.mappings],
            "manual_overrides": [o.to_dict() for o in self.manual_overrides],
            "issues": [
                i.to_diagnostic_dict() if include_diagnostics else i.to_customer_dict()
                for i in self.issues
            ],
        }


@dataclass(frozen=True, slots=True)
class ApprovedColumnSpec:
    """Versioned baseline column entry for drift detection."""

    normalised_name: str
    original_name: str
    expected_type: InferredDataType
    position: int
    baseline_null_percentage: float = 0.0
    required: bool = False


@dataclass(frozen=True, slots=True)
class ApprovedSchemaDefinition:
    """Immutable approved baseline schema snapshot (never silently mutated)."""

    schema_version: str
    approved_by: str
    columns: tuple[ApprovedColumnSpec, ...]
    fingerprint: str
    order_insensitive_fingerprint: str
    approved_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class SchemaComparisonResult:
    """Pairwise comparison between two DatasetSchema instances."""

    left_source: str
    right_source: str
    compatibility: SchemaCompatibilityStatus
    exact_match: bool
    order_insensitive_match: bool
    equivalent_columns: tuple[str, ...]
    renamed_candidates: tuple[tuple[str, str], ...]
    missing_in_right: tuple[str, ...]
    extra_in_right: tuple[str, ...]
    type_conflicts: tuple[tuple[str, str, str], ...]
    reordered_columns: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "left_source": self.left_source,
            "right_source": self.right_source,
            "compatibility": self.compatibility.value,
            "exact_match": self.exact_match,
            "order_insensitive_match": self.order_insensitive_match,
            "equivalent_columns": list(self.equivalent_columns),
            "renamed_candidates": [list(pair) for pair in self.renamed_candidates],
            "missing_in_right": list(self.missing_in_right),
            "extra_in_right": list(self.extra_in_right),
            "type_conflicts": [list(item) for item in self.type_conflicts],
            "reordered_columns": list(self.reordered_columns),
        }


@dataclass(frozen=True, slots=True)
class CrossFileSchemaReport:
    """Consolidated cross-file schema comparison report."""

    sources: tuple[str, ...]
    all_fields_union: tuple[str, ...]
    common_fields_intersection: tuple[str, ...]
    missing_by_source: Mapping[str, tuple[str, ...]]
    extra_by_source: Mapping[str, tuple[str, ...]]
    type_conflicts: Mapping[str, tuple[str, ...]]
    naming_variations: Mapping[str, tuple[str, ...]]
    pairwise_comparisons: tuple[SchemaComparisonResult, ...]
    unresolved_required_mappings: tuple[str, ...]
    compatible_for_consolidation: bool
    issues: tuple[SchemaIssue, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "sources": list(self.sources),
            "all_fields_union": list(self.all_fields_union),
            "common_fields_intersection": list(self.common_fields_intersection),
            "missing_by_source": {k: list(v) for k, v in self.missing_by_source.items()},
            "extra_by_source": {k: list(v) for k, v in self.extra_by_source.items()},
            "type_conflicts": {k: list(v) for k, v in self.type_conflicts.items()},
            "naming_variations": {k: list(v) for k, v in self.naming_variations.items()},
            "pairwise_comparisons": [p.to_dict() for p in self.pairwise_comparisons],
            "unresolved_required_mappings": list(self.unresolved_required_mappings),
            "compatible_for_consolidation": self.compatible_for_consolidation,
            "issues": [i.to_customer_dict() for i in self.issues],
        }


@dataclass(frozen=True, slots=True)
class SchemaDriftItem:
    """Single detected schema drift event."""

    drift_type: str
    column: str
    severity: DriftSeverity
    detail: str
    previous_value: str | None = None
    current_value: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "drift_type": self.drift_type,
            "column": self.column,
            "severity": self.severity.value,
            "detail": self.detail,
            "previous_value": self.previous_value,
            "current_value": self.current_value,
        }


@dataclass(frozen=True, slots=True)
class SchemaDriftReport:
    """Comparison of a discovered schema against a versioned approved baseline."""

    baseline_version: str
    current_source: str
    baseline_fingerprint: str
    current_fingerprint: str
    added_columns: tuple[str, ...]
    removed_columns: tuple[str, ...]
    renamed_columns: tuple[tuple[str, str], ...]
    type_changes: tuple[tuple[str, str, str], ...]
    reordered_columns: tuple[str, ...]
    null_pattern_changes: tuple[tuple[str, float, float], ...]
    items: tuple[SchemaDriftItem, ...]
    highest_severity: DriftSeverity | None
    has_breaking_drift: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_version": self.baseline_version,
            "current_source": self.current_source,
            "baseline_fingerprint": self.baseline_fingerprint,
            "current_fingerprint": self.current_fingerprint,
            "added_columns": list(self.added_columns),
            "removed_columns": list(self.removed_columns),
            "renamed_columns": [list(p) for p in self.renamed_columns],
            "type_changes": [list(t) for t in self.type_changes],
            "reordered_columns": list(self.reordered_columns),
            "null_pattern_changes": [list(n) for n in self.null_pattern_changes],
            "items": [i.to_dict() for i in self.items],
            "highest_severity": (
                self.highest_severity.value if self.highest_severity is not None else None
            ),
            "has_breaking_drift": self.has_breaking_drift,
        }
