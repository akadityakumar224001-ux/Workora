"""Immutable domain models, config, and output contracts for RBI-2 profiling & preparation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.core.status import ExceptionSeverity
from workora_engine.schema.models import (
    DEFAULT_NULL_TOKENS,
    DEFAULT_SENSITIVE_COLUMN_PATTERNS,
    DatasetSchema,
    EvidenceLevel,
    InferredDataType,
    StatisticMode,
)
from workora_engine.services.data_processing.models import RoundingMode, TextCaseMode
from workora_engine.services.reporting.models import DatasetId, SourceFormat, SourceId

_PROFILE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rprof_[0-9a-f]{32}$")
_REC_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rrec_[0-9a-f]{32}$")
_PREP_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rprep_[0-9a-f]{32}$")
_CMP_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rcmp_[0-9a-f]{32}$")
_SAFE_COL_KEY_MAX: Final[int] = 256


def _req_id(val: str, pat: re.Pattern[str], label: str) -> str:
    if not isinstance(val, str) or not pat.fullmatch(val):
        raise ProcessingError(
            f"Invalid {label} format.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"label": label},
        )
    return val


@dataclass(frozen=True, slots=True)
class ProfileId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _PROFILE_ID_RE, "ProfileId")

    @classmethod
    def generate(cls) -> ProfileId:
        return cls(f"rprof_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class RecommendationId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _REC_ID_RE, "RecommendationId")

    @classmethod
    def generate(cls) -> RecommendationId:
        return cls(f"rrec_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class PreparedDatasetId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _PREP_ID_RE, "PreparedDatasetId")

    @classmethod
    def generate(cls) -> PreparedDatasetId:
        return cls(f"rprep_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class ComparisonId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _CMP_ID_RE, "ComparisonId")

    @classmethod
    def generate(cls) -> ComparisonId:
        return cls(f"rcmp_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


class MeasurementBasis(StrEnum):
    """Explicit transparency tag required for every RBI-2 statistic."""

    FULL_SCAN = "FULL_SCAN"
    SAMPLE_BASED = "SAMPLE_BASED"
    ESTIMATED = "ESTIMATED"
    NOT_ASSESSED = "NOT_ASSESSED"


def measurement_to_e4_mode(basis: MeasurementBasis) -> StatisticMode:
    if basis is MeasurementBasis.FULL_SCAN:
        return StatisticMode.EXACT
    if basis is MeasurementBasis.SAMPLE_BASED:
        return StatisticMode.SAMPLED
    return StatisticMode.APPROXIMATE


class ProfilingMode(StrEnum):
    FAST_SAMPLE = "FAST_SAMPLE"
    FULL = "FULL"
    SCHEMA_ONLY = "SCHEMA_ONLY"


class SamplingStrategy(StrEnum):
    HEAD = "HEAD"
    STRIDE = "STRIDE"
    RESERVOIR = "RESERVOIR"


class DistinctCountStrategy(StrEnum):
    EXACT_BOUNDED = "EXACT_BOUNDED"
    SKIP = "SKIP"


class OutlierMethod(StrEnum):
    NONE = "NONE"
    IQR = "IQR"
    Z_SCORE = "Z_SCORE"


class ColumnProfilingDepth(StrEnum):
    BASIC = "BASIC"
    STANDARD = "STANDARD"
    EXTENDED = "EXTENDED"


class RecommendationStatus(StrEnum):
    SUGGESTED = "SUGGESTED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    APPLIED = "APPLIED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class PreparationOperation(StrEnum):
    TRIM_WHITESPACE = "TRIM_WHITESPACE"
    NORMALISE_WHITESPACE = "NORMALISE_WHITESPACE"
    NORMALISE_HEADERS = "NORMALISE_HEADERS"
    REMOVE_BLANK_ROWS = "REMOVE_BLANK_ROWS"
    REMOVE_BLANK_COLUMNS = "REMOVE_BLANK_COLUMNS"
    STANDARDISE_DATE = "STANDARDISE_DATE"
    STANDARDISE_NUMERIC = "STANDARDISE_NUMERIC"
    STANDARDISE_BOOLEAN = "STANDARDISE_BOOLEAN"
    MAP_CATEGORIES = "MAP_CATEGORIES"
    NORMALISE_NULL_TOKENS = "NORMALISE_NULL_TOKENS"
    APPLY_COLUMN_MAPPING = "APPLY_COLUMN_MAPPING"
    CASE_NORMALISE = "CASE_NORMALISE"


@dataclass(frozen=True, slots=True)
class RbiProfilingConfig:
    """Versioned, validated profiling & safety configuration for RBI-2."""

    config_version: str = "1.0.0"
    mode: ProfilingMode = ProfilingMode.FULL
    sampling_strategy: SamplingStrategy = SamplingStrategy.RESERVOIR
    sample_size: int = 10_000
    random_seed: int = 42
    full_scan_row_limit: int = 2_000_000
    max_columns: int = 1_024
    column_depth: ColumnProfilingDepth = ColumnProfilingDepth.EXTENDED
    distinct_strategy: DistinctCountStrategy = DistinctCountStrategy.EXACT_BOUNDED
    max_distinct_tracked: int = 50_000
    max_duplicate_row_hashes: int = 250_000
    quantile_reservoir_size: int = 10_000
    top_values_limit: int = 10
    rare_category_threshold_pct: float = 1.0
    max_sample_examples: int = 5
    min_evidence_rows: int = 5
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS
    outlier_method: OutlierMethod = OutlierMethod.IQR
    iqr_multiplier: float = 1.5
    z_score_threshold: float = 3.5
    numeric_expected_min: str | None = None
    numeric_expected_max: str | None = None
    date_min_year: int = 1900
    date_max_year: int = 2100
    sensitive_column_patterns: tuple[str, ...] = DEFAULT_SENSITIVE_COLUMN_PATTERNS
    redact_sensitive_samples: bool = True
    expose_sample_values: bool = True
    rename_similarity_threshold: float = 0.48
    distribution_mean_shift_pct_threshold: float = 25.0
    null_rate_drift_pct_threshold: float = 10.0
    chunk_size_rows: int = 10_000
    timeout_seconds: int = 300
    max_artifact_bytes: int = 512 * 1024 * 1024

    def __post_init__(self) -> None:
        if self.sample_size <= 0 or self.full_scan_row_limit <= 0 or self.max_columns <= 0:
            raise ProcessingError(
                "Row and column profiling limits must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_distinct_tracked <= 0 or self.max_duplicate_row_hashes <= 0:
            raise ProcessingError(
                "Distinct and duplicate tracking bounds must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.quantile_reservoir_size < 16:
            raise ProcessingError(
                "quantile_reservoir_size must be >= 16.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.rare_category_threshold_pct < 0.0 or self.rare_category_threshold_pct > 100.0:
            raise ProcessingError(
                "rare_category_threshold_pct must be between 0 and 100.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.iqr_multiplier <= 0.0 or self.z_score_threshold <= 0.0:
            raise ProcessingError(
                "Outlier multipliers must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.date_min_year > self.date_max_year:
            raise ProcessingError(
                "date_min_year must be <= date_max_year.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not (0.0 < self.rename_similarity_threshold <= 1.0):
            raise ProcessingError(
                "rename_similarity_threshold must be in (0, 1].",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.chunk_size_rows <= 0 or self.timeout_seconds <= 0 or self.max_artifact_bytes <= 0:
            raise ProcessingError(
                "chunk_size_rows, timeout_seconds, and max_artifact_bytes must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        normalised_tokens = tuple(t.strip().casefold() for t in self.null_tokens)
        object.__setattr__(self, "null_tokens", normalised_tokens)

    def fingerprint(self) -> str:
        return canonical_sha256(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_version": self.config_version,
            "mode": self.mode.value,
            "sampling_strategy": self.sampling_strategy.value,
            "sample_size": self.sample_size,
            "random_seed": self.random_seed,
            "full_scan_row_limit": self.full_scan_row_limit,
            "max_columns": self.max_columns,
            "column_depth": self.column_depth.value,
            "distinct_strategy": self.distinct_strategy.value,
            "max_distinct_tracked": self.max_distinct_tracked,
            "max_duplicate_row_hashes": self.max_duplicate_row_hashes,
            "quantile_reservoir_size": self.quantile_reservoir_size,
            "top_values_limit": self.top_values_limit,
            "rare_category_threshold_pct": self.rare_category_threshold_pct,
            "max_sample_examples": self.max_sample_examples,
            "min_evidence_rows": self.min_evidence_rows,
            "null_tokens": list(self.null_tokens),
            "outlier_method": self.outlier_method.value,
            "iqr_multiplier": self.iqr_multiplier,
            "z_score_threshold": self.z_score_threshold,
            "numeric_expected_min": self.numeric_expected_min,
            "numeric_expected_max": self.numeric_expected_max,
            "date_min_year": self.date_min_year,
            "date_max_year": self.date_max_year,
            "redact_sensitive_samples": self.redact_sensitive_samples,
            "expose_sample_values": self.expose_sample_values,
            "rename_similarity_threshold": self.rename_similarity_threshold,
            "distribution_mean_shift_pct_threshold": self.distribution_mean_shift_pct_threshold,
            "null_rate_drift_pct_threshold": self.null_rate_drift_pct_threshold,
            "chunk_size_rows": self.chunk_size_rows,
            "timeout_seconds": self.timeout_seconds,
            "max_artifact_bytes": self.max_artifact_bytes,
        }


@dataclass(frozen=True, slots=True)
class ValueFrequencyEntry:
    value: str
    count: int
    percentage: float

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "count": self.count, "percentage": round(self.percentage, 4)}


@dataclass(frozen=True, slots=True)
class NumericDistributionProfile:
    valid_count: int
    invalid_count: int
    zero_count: int
    negative_count: int
    minimum: str | None
    maximum: str | None
    sum_exact: str | None
    mean: str | None
    median: str | None
    std_dev: float | None
    percentiles: dict[str, str]
    decimal_precision_patterns: tuple[tuple[int, int], ...]
    outlier_method: OutlierMethod
    outlier_count: int
    out_of_range_count: int
    measurement_basis: MeasurementBasis
    quantile_basis: MeasurementBasis

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid_count": self.valid_count,
            "invalid_count": self.invalid_count,
            "zero_count": self.zero_count,
            "negative_count": self.negative_count,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "sum_exact": self.sum_exact,
            "mean": self.mean,
            "median": self.median,
            "std_dev": round(self.std_dev, 6) if self.std_dev is not None else None,
            "percentiles": dict(self.percentiles),
            "decimal_precision_patterns": [
                {"scale": s, "count": c} for s, c in self.decimal_precision_patterns
            ],
            "outlier_method": self.outlier_method.value,
            "outlier_count": self.outlier_count,
            "out_of_range_count": self.out_of_range_count,
            "measurement_basis": self.measurement_basis.value,
            "quantile_basis": self.quantile_basis.value,
        }


@dataclass(frozen=True, slots=True)
class DateColumnProfile:
    valid_count: int
    invalid_count: int
    min_date: str | None
    max_date: str | None
    recognised_patterns: tuple[str, ...]
    ambiguous_count: int
    out_of_range_count: int
    has_potential_ambiguity: bool
    measurement_basis: MeasurementBasis

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid_count": self.valid_count,
            "invalid_count": self.invalid_count,
            "min_date": self.min_date,
            "max_date": self.max_date,
            "recognised_patterns": list(self.recognised_patterns),
            "ambiguous_count": self.ambiguous_count,
            "out_of_range_count": self.out_of_range_count,
            "has_potential_ambiguity": self.has_potential_ambiguity,
            "measurement_basis": self.measurement_basis.value,
        }


@dataclass(frozen=True, slots=True)
class BooleanColumnProfile:
    true_count: int
    false_count: int
    invalid_count: int
    measurement_basis: MeasurementBasis

    def to_dict(self) -> dict[str, Any]:
        return {
            "true_count": self.true_count,
            "false_count": self.false_count,
            "invalid_count": self.invalid_count,
            "measurement_basis": self.measurement_basis.value,
        }


@dataclass(frozen=True, slots=True)
class CategoricalColumnProfile:
    distinct_categories: int
    top_values: tuple[ValueFrequencyEntry, ...]
    rare_category_count: int
    rare_categories_sample: tuple[str, ...]
    unexpected_case_variants: int
    measurement_basis: MeasurementBasis

    def to_dict(self) -> dict[str, Any]:
        return {
            "distinct_categories": self.distinct_categories,
            "top_values": [v.to_dict() for v in self.top_values],
            "rare_category_count": self.rare_category_count,
            "rare_categories_sample": list(self.rare_categories_sample),
            "unexpected_case_variants": self.unexpected_case_variants,
            "measurement_basis": self.measurement_basis.value,
        }


@dataclass(frozen=True, slots=True)
class TypeInferenceEvidence:
    inferred_type: InferredDataType
    evidence_level: EvidenceLevel
    confidence_method: str
    heuristic_score: float
    detection_method: str
    supporting_evidence: tuple[str, ...]
    conflicting_evidence: tuple[str, ...]
    detected_currencies: tuple[str, ...]
    detected_date_formats: tuple[str, ...]
    has_leading_zeros: bool
    manual_confirmation_recommended: bool
    sample_size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "inferred_type": self.inferred_type.value,
            "evidence_level": self.evidence_level.value,
            "confidence_method": self.confidence_method,
            "heuristic_score": round(self.heuristic_score, 4),
            "detection_method": self.detection_method,
            "supporting_evidence": list(self.supporting_evidence),
            "conflicting_evidence": list(self.conflicting_evidence),
            "detected_currencies": list(self.detected_currencies),
            "detected_date_formats": list(self.detected_date_formats),
            "has_leading_zeros": self.has_leading_zeros,
            "manual_confirmation_recommended": self.manual_confirmation_recommended,
            "sample_size": self.sample_size,
        }


@dataclass(frozen=True, slots=True)
class ColumnProfilingReport:
    position: int
    original_name: str
    normalised_name: str
    was_blank_header: bool
    collision_resolved: bool
    type_inference: TypeInferenceEvidence
    rows_evaluated: int
    non_null_count: int
    null_token_count: int
    empty_string_count: int
    whitespace_only_count: int
    literal_null_token_count: int
    distinct_count: int | None
    unique_value_count: int | None
    duplicate_value_count: int | None
    distinct_measurement_basis: MeasurementBasis
    min_value: str | None
    max_value: str | None
    min_length: int | None
    max_length: int | None
    avg_length: float | None
    invalid_parse_count: int
    is_mixed_type: bool
    is_constant: bool
    is_completely_blank: bool
    is_sensitive: bool
    candidate_identifier: bool
    unexpected_format_count: int
    example_values: tuple[str, ...]
    top_values: tuple[ValueFrequencyEntry, ...]
    numeric_profile: NumericDistributionProfile | None
    date_profile: DateColumnProfile | None
    boolean_profile: BooleanColumnProfile | None
    categorical_profile: CategoricalColumnProfile | None
    measurement_basis: MeasurementBasis

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "original_name": self.original_name,
            "normalised_name": self.normalised_name,
            "was_blank_header": self.was_blank_header,
            "collision_resolved": self.collision_resolved,
            "type_inference": self.type_inference.to_dict(),
            "rows_evaluated": self.rows_evaluated,
            "non_null_count": self.non_null_count,
            "null_token_count": self.null_token_count,
            "empty_string_count": self.empty_string_count,
            "whitespace_only_count": self.whitespace_only_count,
            "literal_null_token_count": self.literal_null_token_count,
            "distinct_count": self.distinct_count,
            "unique_value_count": self.unique_value_count,
            "duplicate_value_count": self.duplicate_value_count,
            "distinct_measurement_basis": self.distinct_measurement_basis.value,
            "min_value": self.min_value,
            "max_value": self.max_value,
            "min_length": self.min_length,
            "max_length": self.max_length,
            "avg_length": round(self.avg_length, 3) if self.avg_length is not None else None,
            "invalid_parse_count": self.invalid_parse_count,
            "is_mixed_type": self.is_mixed_type,
            "is_constant": self.is_constant,
            "is_completely_blank": self.is_completely_blank,
            "is_sensitive": self.is_sensitive,
            "candidate_identifier": self.candidate_identifier,
            "unexpected_format_count": self.unexpected_format_count,
            "example_values": list(self.example_values),
            "top_values": [v.to_dict() for v in self.top_values],
            "numeric_profile": self.numeric_profile.to_dict() if self.numeric_profile else None,
            "date_profile": self.date_profile.to_dict() if self.date_profile else None,
            "boolean_profile": self.boolean_profile.to_dict() if self.boolean_profile else None,
            "categorical_profile": (
                self.categorical_profile.to_dict() if self.categorical_profile else None
            ),
            "measurement_basis": self.measurement_basis.value,
        }


@dataclass(frozen=True, slots=True)
class QualityDimensionObservation:
    """Profiling observation (distinct from formal E7 business-rule failures)."""

    dimension: str  # COMPLETENESS / VALIDITY / CONSISTENCY / UNIQUENESS / INTEGRITY_INDICATOR
    severity: ExceptionSeverity
    column_name: str | None
    code: str
    message: str
    metric_value: float | int | str | None
    measurement_basis: MeasurementBasis
    is_business_failure: bool = False  # Always False for profiling observations

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "severity": self.severity.value,
            "column_name": self.column_name,
            "code": self.code,
            "message": self.message,
            "metric_value": self.metric_value,
            "measurement_basis": self.measurement_basis.value,
            "is_business_failure": self.is_business_failure,
        }


@dataclass(frozen=True, slots=True)
class DatasetProfilingReport:
    profile_id: ProfileId
    source_id: SourceId
    dataset_id: DatasetId | None
    source_version: int
    source_sha256: str
    detected_format: SourceFormat
    sheet_name: str | None
    config_version: str
    config_fingerprint: str
    profiled_at: datetime
    profiling_mode: ProfilingMode
    row_measurement_basis: MeasurementBasis
    total_rows_seen: int
    total_rows_profiled: int
    total_columns: int
    is_empty: bool
    blank_row_count: int
    blank_column_count: int
    duplicate_row_count: int | None
    distinct_row_count: int | None
    duplicate_row_basis: MeasurementBasis
    estimated_footprint_bytes: int
    encoding: str | None
    delimiter: str | None
    schema_fingerprint: str
    order_insensitive_fingerprint: str
    columns: tuple[ColumnProfilingReport, ...]
    quality_observations: tuple[QualityDimensionObservation, ...]
    duration_ms: int
    peak_memory_bytes: int | None
    dataset_schema: DatasetSchema

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id.value,
            "source_id": self.source_id.value,
            "dataset_id": self.dataset_id.value if self.dataset_id else None,
            "source_version": self.source_version,
            "source_sha256": self.source_sha256,
            "detected_format": self.detected_format.value,
            "sheet_name": self.sheet_name,
            "config_version": self.config_version,
            "config_fingerprint": self.config_fingerprint,
            "profiled_at": self.profiled_at.isoformat(),
            "profiling_mode": self.profiling_mode.value,
            "row_measurement_basis": self.row_measurement_basis.value,
            "total_rows_seen": self.total_rows_seen,
            "total_rows_profiled": self.total_rows_profiled,
            "total_columns": self.total_columns,
            "is_empty": self.is_empty,
            "blank_row_count": self.blank_row_count,
            "blank_column_count": self.blank_column_count,
            "duplicate_row_count": self.duplicate_row_count,
            "distinct_row_count": self.distinct_row_count,
            "duplicate_row_basis": self.duplicate_row_basis.value,
            "estimated_footprint_bytes": self.estimated_footprint_bytes,
            "encoding": self.encoding,
            "delimiter": self.delimiter,
            "schema_fingerprint": self.schema_fingerprint,
            "order_insensitive_fingerprint": self.order_insensitive_fingerprint,
            "columns": [c.to_dict() for c in self.columns],
            "quality_observations": [q.to_dict() for q in self.quality_observations],
            "duration_ms": self.duration_ms,
            "peak_memory_bytes": self.peak_memory_bytes,
        }


@dataclass(frozen=True, slots=True)
class DistributionShiftFinding:
    column_name: str
    finding_type: str  # NULL_RATE_DRIFT / MEAN_SHIFT / DATE_PATTERN_DRIFT / CATEGORY_DRIFT
    left_value: str
    right_value: str
    severity: ExceptionSeverity
    details: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "column_name": self.column_name,
            "finding_type": self.finding_type,
            "left_value": self.left_value,
            "right_value": self.right_value,
            "severity": self.severity.value,
            "details": self.details,
        }


@dataclass(frozen=True, slots=True)
class CrossFileComparisonReport:
    comparison_id: ComparisonId
    left_profile_id: ProfileId
    right_profile_id: ProfileId
    left_source_id: SourceId
    right_source_id: SourceId
    compatibility_status: str
    exact_match: bool
    order_insensitive_match: bool
    common_columns: tuple[str, ...]
    missing_in_right: tuple[str, ...]
    extra_in_right: tuple[str, ...]
    rename_candidates: tuple[tuple[str, str], ...]  # Always suggestions requiring approval
    type_conflicts: tuple[tuple[str, str, str], ...]
    distribution_shifts: tuple[DistributionShiftFinding, ...]
    schema_drift_detected: bool
    compared_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "comparison_id": self.comparison_id.value,
            "left_profile_id": self.left_profile_id.value,
            "right_profile_id": self.right_profile_id.value,
            "left_source_id": self.left_source_id.value,
            "right_source_id": self.right_source_id.value,
            "compatibility_status": self.compatibility_status,
            "exact_match": self.exact_match,
            "order_insensitive_match": self.order_insensitive_match,
            "common_columns": list(self.common_columns),
            "missing_in_right": list(self.missing_in_right),
            "extra_in_right": list(self.extra_in_right),
            "rename_candidates": [
                {"left": a, "right": b, "status": RecommendationStatus.SUGGESTED.value}
                for a, b in self.rename_candidates
            ],
            "type_conflicts": [
                {"column": c, "left_type": lt, "right_type": rt}
                for c, lt, rt in self.type_conflicts
            ],
            "distribution_shifts": [d.to_dict() for d in self.distribution_shifts],
            "schema_drift_detected": self.schema_drift_detected,
            "compared_at": self.compared_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class PreparationRecommendation:
    recommendation_id: RecommendationId
    profile_id: ProfileId
    source_id: SourceId
    dataset_id: DatasetId | None
    column_name: str | None
    reason: str
    supporting_evidence: str
    suggested_action: str
    impact_risk: str  # LOW / MEDIUM / HIGH
    approval_required: bool
    status: RecommendationStatus
    suggested_operation: PreparationOperation | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "recommendation_id": self.recommendation_id.value,
            "profile_id": self.profile_id.value,
            "source_id": self.source_id.value,
            "dataset_id": self.dataset_id.value if self.dataset_id else None,
            "column_name": self.column_name,
            "reason": self.reason,
            "supporting_evidence": self.supporting_evidence,
            "suggested_action": self.suggested_action,
            "impact_risk": self.impact_risk,
            "approval_required": self.approval_required,
            "status": self.status.value,
            "suggested_operation": (
                self.suggested_operation.value if self.suggested_operation else None
            ),
        }


@dataclass(frozen=True, slots=True)
class PreparationRule:
    """Explicitly authorised declarative transformation rule (zero eval/SQL)."""

    rule_id: str
    operation: PreparationOperation
    column_name: str | None = None
    approved: bool = False
    approved_by: str | None = None
    params: Mapping[str, Any] = field(default_factory=dict)
    case_mode: TextCaseMode = TextCaseMode.NONE
    rounding_mode: RoundingMode = RoundingMode.NONE
    decimal_places: int | None = None
    input_date_formats: tuple[str, ...] = ()
    output_date_format: str = "%Y-%m-%d"
    decimal_separator: str = "."
    thousands_separator: str = ","
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS
    category_mapping: tuple[tuple[str, str], ...] = ()
    column_mapping: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.rule_id.strip():
            raise ProcessingError("rule_id must not be empty.", code=ErrorCode.CONFIGURATION_ERROR)
        if self.column_name is not None and len(self.column_name) > _SAFE_COL_KEY_MAX:
            raise SecurityError(
                "column_name exceeds safe length limit.",
                code=ErrorCode.UNSAFE_CONFIGURATION,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "operation": self.operation.value,
            "column_name": self.column_name,
            "approved": self.approved,
            "approved_by": self.approved_by,
            "params": dict(self.params),
            "case_mode": self.case_mode.value,
            "rounding_mode": self.rounding_mode.value,
            "decimal_places": self.decimal_places,
            "input_date_formats": list(self.input_date_formats),
            "output_date_format": self.output_date_format,
            "decimal_separator": self.decimal_separator,
            "thousands_separator": self.thousands_separator,
            "null_tokens": list(self.null_tokens),
            "category_mapping": dict(self.category_mapping),
            "column_mapping": dict(self.column_mapping),
        }


@dataclass(frozen=True, slots=True)
class PreparationPlan:
    plan_id: str
    rules: tuple[PreparationRule, ...]
    allow_remove_blank_rows: bool = False
    allow_remove_blank_columns: bool = False

    def config_fingerprint(self) -> str:
        return canonical_sha256(
            {
                "plan_id": self.plan_id,
                "rules": [r.to_dict() for r in self.rules],
                "allow_remove_blank_rows": self.allow_remove_blank_rows,
                "allow_remove_blank_columns": self.allow_remove_blank_columns,
            }
        )


@dataclass(frozen=True, slots=True)
class TransformationStepRecord:
    rule_id: str
    operation: PreparationOperation
    column_name: str | None
    status: RecommendationStatus
    approved_by: str | None
    cells_changed: int
    cells_failed: int
    rows_removed: int
    columns_removed: int
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "operation": self.operation.value,
            "column_name": self.column_name,
            "status": self.status.value,
            "approved_by": self.approved_by,
            "cells_changed": self.cells_changed,
            "cells_failed": self.cells_failed,
            "rows_removed": self.rows_removed,
            "columns_removed": self.columns_removed,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class PreparedDatasetRecord:
    prepared_id: PreparedDatasetId
    execution_id: ExecutionId
    job_id: JobId
    source_id: SourceId
    dataset_id: DatasetId | None
    source_sha256: str
    profile_id: ProfileId
    profiling_config_version: str
    plan_id: str
    plan_fingerprint: str
    original_columns: tuple[str, ...]
    prepared_columns: tuple[str, ...]
    row_count_before: int
    row_count_after: int
    removed_blank_rows: int
    removed_blank_columns: tuple[str, ...]
    output_storage_key: str
    output_sha256: str
    output_size_bytes: int
    created_at: datetime
    steps: tuple[TransformationStepRecord, ...]
    exceptions: tuple[dict[str, Any], ...]

    def to_public_dict(self) -> dict[str, Any]:
        """Public lineage contract without exposing internal filesystem paths/keys."""
        return {
            "prepared_id": self.prepared_id.value,
            "execution_id": self.execution_id.value,
            "job_id": self.job_id.value,
            "source_id": self.source_id.value,
            "dataset_id": self.dataset_id.value if self.dataset_id else None,
            "source_sha256": self.source_sha256,
            "profile_id": self.profile_id.value,
            "profiling_config_version": self.profiling_config_version,
            "plan_id": self.plan_id,
            "plan_fingerprint": self.plan_fingerprint,
            "original_columns": list(self.original_columns),
            "prepared_columns": list(self.prepared_columns),
            "row_count_before": self.row_count_before,
            "row_count_after": self.row_count_after,
            "removed_blank_rows": self.removed_blank_rows,
            "removed_blank_columns": list(self.removed_blank_columns),
            "output_sha256": self.output_sha256,
            "output_size_bytes": self.output_size_bytes,
            "created_at": self.created_at.isoformat(),
            "steps": [s.to_dict() for s in self.steps],
            "exceptions_count": len(self.exceptions),
        }

    def to_storage_dict(self) -> dict[str, Any]:
        payload = self.to_public_dict()
        payload["output_storage_key"] = self.output_storage_key
        payload["exceptions"] = list(self.exceptions)
        return payload


@dataclass(frozen=True, slots=True)
class ProfilingExecutionBundle:
    """Complete machine-readable output contract for RBI-2 and downstream RBI-3."""

    execution_id: ExecutionId
    job_id: JobId
    profile: DatasetProfilingReport
    recommendations: tuple[PreparationRecommendation, ...]
    comparisons: tuple[CrossFileComparisonReport, ...]
    prepared: PreparedDatasetRecord | None
    artifact_ids: tuple[str, ...]
    manifest_sha256: str
    reused_from_execution_id: ExecutionId | None = None
    created_at: datetime = field(default_factory=utc_now)

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "execution_id": self.execution_id.value,
            "job_id": self.job_id.value,
            "profile_id": self.profile.profile_id.value,
            "source_id": self.profile.source_id.value,
            "dataset_id": self.profile.dataset_id.value if self.profile.dataset_id else None,
            "source_sha256": self.profile.source_sha256,
            "config_version": self.profile.config_version,
            "config_fingerprint": self.profile.config_fingerprint,
            "profiling_mode": self.profile.profiling_mode.value,
            "row_measurement_basis": self.profile.row_measurement_basis.value,
            "recommendations_count": len(self.recommendations),
            "comparisons_count": len(self.comparisons),
            "prepared_id": self.prepared.prepared_id.value if self.prepared else None,
            "artifact_ids": list(self.artifact_ids),
            "manifest_sha256": self.manifest_sha256,
            "reused_from_execution_id": (
                self.reused_from_execution_id.value if self.reused_from_execution_id else None
            ),
            "created_at": self.created_at.isoformat(),
        }
