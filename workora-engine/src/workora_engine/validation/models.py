"""Immutable models for Milestone E7 data quality rules, scoring, and reports."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from workora_engine.core.models import (
    ExecutionId,
    ExecutionManifest,
    JobId,
    OutputArtifactRef,
    canonical_sha256,
)
from workora_engine.core.status import ExceptionSeverity, QualityStatus
from workora_engine.exceptions.manager import PrioritisationConfig
from workora_engine.exceptions.models import (
    CorrectionSuggestion,
    DataQualityException,
    QualityDimension,
)
from workora_engine.services.data_processing.models import OutputFormat

DEFAULT_DIMENSION_WEIGHTS: dict[QualityDimension, float] = {
    QualityDimension.COMPLETENESS: 0.25,
    QualityDimension.VALIDITY: 0.25,
    QualityDimension.CONSISTENCY: 0.15,
    QualityDimension.UNIQUENESS: 0.15,
    QualityDimension.ACCURACY_INDICATOR: 0.10,
    QualityDimension.INTEGRITY: 0.10,
}


class RuleType(StrEnum):
    """Supported declarative quality rule types per Milestone E7 §4."""

    NOT_NULL = "NOT_NULL"
    NOT_EMPTY = "NOT_EMPTY"
    UNIQUE = "UNIQUE"
    REGEX = "REGEX"
    DATA_TYPE = "DATA_TYPE"
    DATE_RANGE = "DATE_RANGE"
    NUMERIC_RANGE = "NUMERIC_RANGE"
    ALLOWED_VALUES = "ALLOWED_VALUES"
    CROSS_FIELD_VALIDATION = "CROSS_FIELD_VALIDATION"
    CONDITIONAL_REQUIRED = "CONDITIONAL_REQUIRED"
    REFERENTIAL_INTEGRITY = "REFERENTIAL_INTEGRITY"
    CUSTOM_BUSINESS_RULE = "CUSTOM_BUSINESS_RULE"


@dataclass(frozen=True, slots=True)
class QualityRule:
    """Versioned, validated quality rule configuration (zero arbitrary code eval)."""

    rule_id: str
    name: str
    description: str
    target_dataset: str
    target_columns: tuple[str, ...]
    rule_type: RuleType
    dimension: QualityDimension
    severity: ExceptionSeverity = ExceptionSeverity.ERROR
    condition: Mapping[str, Any] = field(default_factory=dict)
    params: Mapping[str, Any] = field(default_factory=dict)
    rule_version: str = "1.0.0"
    enabled: bool = True
    suggested_action: str = ""

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "name": self.name,
            "target_dataset": self.target_dataset,
            "target_columns": list(self.target_columns),
            "rule_type": self.rule_type.value,
            "dimension": self.dimension.value,
            "severity": self.severity.value,
            "condition": dict(sorted(self.condition.items())),
            "params": dict(sorted(self.params.items())),
            "rule_version": self.rule_version,
            "enabled": self.enabled,
        }


@dataclass(frozen=True, slots=True)
class DimensionScore:
    """Score and coverage metrics for one quality dimension."""

    dimension: QualityDimension
    applicable: bool
    sufficient_coverage: bool
    assessed_checks: int
    passed_checks: int
    failed_checks: int
    score: float | None
    weight: float
    critical_failures: int
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension.value,
            "applicable": self.applicable,
            "sufficient_coverage": self.sufficient_coverage,
            "assessed_checks": self.assessed_checks,
            "passed_checks": self.passed_checks,
            "failed_checks": self.failed_checks,
            "score": None if self.score is None else round(self.score, 2),
            "weight": round(self.weight, 4),
            "critical_failures": self.critical_failures,
            "notes": self.notes,
        }


@dataclass(frozen=True, slots=True)
class ColumnQualityStats:
    """Column-level quality statistics across evaluated rules."""

    column: str
    total_records: int
    assessed_checks: int
    passed_checks: int
    failed_checks: int
    null_count: int
    empty_count: int
    issue_count: int
    critical_count: int
    pass_rate_percent: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "column": self.column,
            "total_records": self.total_records,
            "assessed_checks": self.assessed_checks,
            "passed_checks": self.passed_checks,
            "failed_checks": self.failed_checks,
            "null_count": self.null_count,
            "empty_count": self.empty_count,
            "issue_count": self.issue_count,
            "critical_count": self.critical_count,
            "pass_rate_percent": (
                None if self.pass_rate_percent is None else round(self.pass_rate_percent, 2)
            ),
        }


@dataclass(frozen=True, slots=True)
class RuleExecutionStats:
    """Execution pass/fail counts for one rule."""

    rule_id: str
    rule_name: str
    rule_type: str
    dimension: str
    severity: str
    enabled: bool
    evaluated_count: int
    passed_count: int
    failed_count: int
    skipped_count: int
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_name": self.rule_name,
            "rule_type": self.rule_type,
            "dimension": self.dimension,
            "severity": self.severity,
            "enabled": self.enabled,
            "evaluated_count": self.evaluated_count,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "skipped_count": self.skipped_count,
            "status": self.status,
        }


@dataclass(frozen=True, slots=True)
class QualityScorecard:
    """Reproducible weighted scorecard with explicit coverage and critical-error guards."""

    overall_score: float | None
    scoring_formula: str
    weights_used: Mapping[str, float]
    dimension_scores: tuple[DimensionScore, ...]
    has_critical_errors: bool
    quality_status: QualityStatus
    unassessed_dimensions: tuple[str, ...]
    insufficient_coverage_dimensions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_score": None if self.overall_score is None else round(self.overall_score, 2),
            "scoring_formula": self.scoring_formula,
            "weights_used": {k: round(v, 4) for k, v in self.weights_used.items()},
            "has_critical_errors": self.has_critical_errors,
            "quality_status": self.quality_status.value,
            "unassessed_dimensions": list(self.unassessed_dimensions),
            "insufficient_coverage_dimensions": list(self.insufficient_coverage_dimensions),
            "dimensions": [d.to_dict() for d in self.dimension_scores],
        }


@dataclass(frozen=True, slots=True)
class IntegritySummary:
    """Source-to-output record count and cross-stage integrity verification."""

    source_input_records: int | None
    e5_accepted_records: int | None
    e5_warning_records: int | None
    e5_rejected_records: int | None
    e5_output_records: int | None
    e6_retained_records: int | None
    e6_excluded_records: int | None
    e6_reconciled_groups: int | None
    count_reconciled: bool
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_input_records": self.source_input_records,
            "e5_accepted_records": self.e5_accepted_records,
            "e5_warning_records": self.e5_warning_records,
            "e5_rejected_records": self.e5_rejected_records,
            "e5_output_records": self.e5_output_records,
            "e6_retained_records": self.e6_retained_records,
            "e6_excluded_records": self.e6_excluded_records,
            "e6_reconciled_groups": self.e6_reconciled_groups,
            "count_reconciled": self.count_reconciled,
            "notes": list(self.notes),
        }


@dataclass(frozen=True, slots=True)
class QualityAssessmentConfig:
    """Validated configuration governing E7 rule assessment, scoring, and reporting."""

    rules: tuple[QualityRule, ...] = ()
    dimension_weights: Mapping[QualityDimension, float] = field(
        default_factory=lambda: dict(DEFAULT_DIMENSION_WEIGHTS)
    )
    min_coverage_checks: int = 1
    pass_score_threshold: float = 95.0
    warning_score_threshold: float = 80.0
    expose_actual_values: bool = False
    max_exceptions_emitted: int = 50_000
    mandatory_fields: frozenset[str] = frozenset()
    downstream_dependent_fields: frozenset[str] = frozenset()
    prioritisation: PrioritisationConfig = field(default_factory=PrioritisationConfig)
    output_formats: tuple[OutputFormat, ...] = (OutputFormat.CSV,)
    sanitize_formula_injection: bool = True
    excel_max_rows: int = 1_048_576
    max_temp_storage_bytes: int = 1_073_741_824
    execution_timeout_seconds: int = 1800
    pipeline_version: str = "0.7.0"
    config_version: str = "1.0.0"

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "config_version": self.config_version,
            "pipeline_version": self.pipeline_version,
            "rules": [r.to_canonical_dict() for r in self.rules],
            "dimension_weights": {
                d.value: self.dimension_weights[d]
                for d in sorted(self.dimension_weights.keys(), key=lambda x: x.value)
            },
            "min_coverage_checks": self.min_coverage_checks,
            "pass_score_threshold": self.pass_score_threshold,
            "warning_score_threshold": self.warning_score_threshold,
            "expose_actual_values": self.expose_actual_values,
            "mandatory_fields": sorted(self.mandatory_fields),
            "downstream_dependent_fields": sorted(self.downstream_dependent_fields),
            "output_formats": [f.value for f in self.output_formats],
        }

    def config_fingerprint(self) -> str:
        return canonical_sha256(self.to_canonical_dict())


@dataclass(frozen=True, slots=True)
class QualityAssessmentReport:
    """Complete immutable output of Milestone E7 quality assessment."""

    job_id: JobId
    execution_id: ExecutionId
    dataset_id: str
    config_fingerprint: str
    pipeline_version: str
    total_records_assessed: int
    valid_records: int
    invalid_records: int
    review_required_records: int
    rejected_records: int
    total_issues: int
    issues_by_severity: Mapping[str, int]
    issues_by_dimension: Mapping[str, int]
    issues_by_category: Mapping[str, int]
    scorecard: QualityScorecard
    column_stats: tuple[ColumnQualityStats, ...]
    rule_stats: tuple[RuleExecutionStats, ...]
    exceptions: tuple[DataQualityException, ...]
    correction_suggestions: tuple[CorrectionSuggestion, ...]
    integrity: IntegritySummary
    duration_ms: int
    peak_memory_bytes: int | None
    exceptions_truncated: bool = False
    output_artifacts: tuple[OutputArtifactRef, ...] = ()
    manifest: ExecutionManifest | None = None

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "dataset_id": self.dataset_id,
            "config_fingerprint": self.config_fingerprint,
            "pipeline_version": self.pipeline_version,
            "total_records_assessed": self.total_records_assessed,
            "valid_records": self.valid_records,
            "invalid_records": self.invalid_records,
            "review_required_records": self.review_required_records,
            "rejected_records": self.rejected_records,
            "total_issues": self.total_issues,
            "exceptions_truncated": self.exceptions_truncated,
            "issues_by_severity": dict(self.issues_by_severity),
            "issues_by_dimension": dict(self.issues_by_dimension),
            "issues_by_category": dict(self.issues_by_category),
            "overall_score": (
                None
                if self.scorecard.overall_score is None
                else round(self.scorecard.overall_score, 2)
            ),
            "has_critical_errors": self.scorecard.has_critical_errors,
            "quality_status": self.scorecard.quality_status.value,
            "integrity": self.integrity.to_dict(),
            "duration_ms": self.duration_ms,
            "peak_memory_bytes": self.peak_memory_bytes,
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
        }
