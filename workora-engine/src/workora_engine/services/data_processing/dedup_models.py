"""Immutable type-safe models for Milestone E6 deduplication and reconciliation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from workora_engine.core.exceptions import ErrorCode
from workora_engine.core.models import (
    ExecutionId,
    ExecutionManifest,
    JobId,
    OutputArtifactRef,
    canonical_sha256,
)
from workora_engine.core.status import ExceptionSeverity, QualityStatus
from workora_engine.services.data_processing.models import OutputFormat

DEFAULT_LINEAGE_IGNORE_FIELDS: tuple[str, ...] = (
    "_source_file_id",
    "_source_worksheet",
    "_source_row_number",
    "_execution_id",
    "_source_filename",
)


class DuplicateClassification(StrEnum):
    """Duplicate classification categories per Milestone E6 §4."""

    EXACT_DUPLICATE = "EXACT_DUPLICATE"
    BUSINESS_KEY_DUPLICATE = "BUSINESS_KEY_DUPLICATE"
    PROBABLE_DUPLICATE = "PROBABLE_DUPLICATE"
    CONFLICTING_DUPLICATE = "CONFLICTING_DUPLICATE"
    LEGITIMATE_REPEAT = "LEGITIMATE_REPEAT"
    AMBIGUOUS = "AMBIGUOUS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class Disposition(StrEnum):
    """Auditable disposition actions per Milestone E6 §5."""

    RETAIN = "RETAIN"
    EXCLUDE = "EXCLUDE"
    MERGE = "MERGE"
    REVIEW = "REVIEW"


class ReviewStatus(StrEnum):
    """Review lifecycle status for a duplicate or reconciliation group."""

    AUTO_CLASSIFIED = "AUTO_CLASSIFIED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    APPROVED = "APPROVED"
    OVERRIDDEN = "OVERRIDDEN"


class NullPolicy(StrEnum):
    """How null/blank values participate in key/row comparison."""

    DISTINCT = "DISTINCT"
    EQUAL = "EQUAL"
    EXCLUDE_FROM_MATCH = "EXCLUDE_FROM_MATCH"


class SurvivorshipCriterion(StrEnum):
    """Explicitly approved criteria for selecting a surviving record."""

    SOURCE_PRIORITY = "SOURCE_PRIORITY"
    LATEST_TIMESTAMP = "LATEST_TIMESTAMP"
    COMPLETENESS = "COMPLETENESS"
    DATA_QUALITY = "DATA_QUALITY"
    EXPLICIT_BUSINESS_PRIORITY = "EXPLICIT_BUSINESS_PRIORITY"


class MatchStatus(StrEnum):
    """Reconciliation match statuses per Milestone E6 §6."""

    EXACT_MATCH = "EXACT_MATCH"
    MATCHED_WITH_VARIANCE = "MATCHED_WITH_VARIANCE"
    PARTIAL_MATCH = "PARTIAL_MATCH"
    UNMATCHED_SOURCE_A = "UNMATCHED_SOURCE_A"
    UNMATCHED_SOURCE_B = "UNMATCHED_SOURCE_B"
    AMBIGUOUS_MATCH = "AMBIGUOUS_MATCH"
    CONFLICT = "CONFLICT"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class RelationshipType(StrEnum):
    """Allowed cardinality constraints for reconciliation."""

    ONE_TO_ONE = "ONE_TO_ONE"
    ONE_TO_MANY = "ONE_TO_MANY"
    MANY_TO_ONE = "MANY_TO_ONE"
    MANY_TO_MANY = "MANY_TO_MANY"


class ReconciliationStrategy(StrEnum):
    """Configured matching strategy for reconciliation."""

    EXACT_SINGLE_FIELD = "EXACT_SINGLE_FIELD"
    COMPOSITE_KEY = "COMPOSITE_KEY"
    NORMALISED_KEY = "NORMALISED_KEY"
    MULTI_FIELD = "MULTI_FIELD"
    TOLERANCE_MATCH = "TOLERANCE_MATCH"


class ToleranceMode(StrEnum):
    """How numeric tolerance is interpreted."""

    ABSOLUTE = "ABSOLUTE"
    PERCENT = "PERCENT"


@dataclass(frozen=True, slots=True)
class SourceRecord:
    """One immutable business record carrying full E5 source lineage."""

    record_id: str
    source_dataset_id: str
    source_file_id: str
    source_worksheet: str
    source_row_number: int
    values: Mapping[str, str]
    lineage_execution_id: str = ""
    quality_score: int = 0


@dataclass(frozen=True, slots=True)
class SurvivorshipRule:
    """Explicitly approved survivorship configuration (never arbitrary picks)."""

    criteria: tuple[SurvivorshipCriterion, ...] = ()
    source_priority_map: Mapping[str, int] = field(default_factory=dict)
    timestamp_field: str | None = None
    business_priority_field: str | None = None
    business_priority_order: tuple[str, ...] = ()
    require_review_on_tie: bool = True

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "criteria": [c.value for c in self.criteria],
            "source_priority_map": dict(sorted(self.source_priority_map.items())),
            "timestamp_field": self.timestamp_field,
            "business_priority_field": self.business_priority_field,
            "business_priority_order": list(self.business_priority_order),
            "require_review_on_tie": self.require_review_on_tie,
        }


@dataclass(frozen=True, slots=True)
class DeduplicationConfig:
    """Versioned, validated configuration for Milestone E6 duplicate detection."""

    rule_id: str = "dedup_default"
    rule_version: str = "1.0.0"
    pipeline_version: str = "0.6.0"
    exact_match_enabled: bool = True
    exact_match_columns: tuple[str, ...] = ()
    ignore_columns: tuple[str, ...] = DEFAULT_LINEAGE_IGNORE_FIELDS
    case_sensitive: bool = False
    trim_whitespace: bool = True
    collapse_whitespace: bool = False
    null_policy: NullPolicy = NullPolicy.EXCLUDE_FROM_MATCH
    numeric_fields: tuple[str, ...] = ()
    date_fields: tuple[str, ...] = ()
    identifier_fields: tuple[str, ...] = ()
    business_key_fields: tuple[str, ...] = ()
    conflict_check_fields: tuple[str, ...] = ()
    legitimate_repeat_fields: tuple[str, ...] = ()
    fuzzy_enabled: bool = False
    fuzzy_fields: tuple[str, ...] = ()
    blocking_fields: tuple[str, ...] = ()
    blocking_prefix_length: int = 3
    fuzzy_similarity_threshold: float = 0.85
    max_candidate_group_size: int = 200
    allow_auto_exclude_exact: bool = False
    allow_auto_merge_exact: bool = False
    survivorship: SurvivorshipRule = field(default_factory=SurvivorshipRule)
    output_formats: tuple[OutputFormat, ...] = (OutputFormat.CSV,)
    sanitize_formula_injection: bool = True
    max_temp_storage_bytes: int = 1_073_741_824
    excel_max_rows: int = 1_048_576
    execution_timeout_seconds: int = 1800
    enforce_idempotency: bool = True

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "pipeline_version": self.pipeline_version,
            "exact_match_enabled": self.exact_match_enabled,
            "exact_match_columns": list(self.exact_match_columns),
            "ignore_columns": list(self.ignore_columns),
            "case_sensitive": self.case_sensitive,
            "trim_whitespace": self.trim_whitespace,
            "collapse_whitespace": self.collapse_whitespace,
            "null_policy": self.null_policy.value,
            "numeric_fields": list(self.numeric_fields),
            "date_fields": list(self.date_fields),
            "identifier_fields": list(self.identifier_fields),
            "business_key_fields": list(self.business_key_fields),
            "conflict_check_fields": list(self.conflict_check_fields),
            "legitimate_repeat_fields": list(self.legitimate_repeat_fields),
            "fuzzy_enabled": self.fuzzy_enabled,
            "fuzzy_fields": list(self.fuzzy_fields),
            "blocking_fields": list(self.blocking_fields),
            "blocking_prefix_length": self.blocking_prefix_length,
            "fuzzy_similarity_threshold": self.fuzzy_similarity_threshold,
            "max_candidate_group_size": self.max_candidate_group_size,
            "allow_auto_exclude_exact": self.allow_auto_exclude_exact,
            "allow_auto_merge_exact": self.allow_auto_merge_exact,
            "survivorship": self.survivorship.to_canonical_dict(),
            "output_formats": [f.value for f in self.output_formats],
        }

    def config_fingerprint(self) -> str:
        return canonical_sha256(self.to_canonical_dict())


@dataclass(frozen=True, slots=True)
class DuplicateGroup:
    """Explainable duplicate group preserving links to every participating record."""

    group_id: str
    classification: DuplicateClassification
    record_ids: tuple[str, ...]
    source_references: tuple[str, ...]
    detection_method: str
    matching_fields: tuple[str, ...]
    differing_fields: tuple[str, ...]
    evidence: tuple[str, ...]
    heuristic_similarity_score: float | None
    rule_id: str
    rule_version: str
    disposition: Disposition
    disposition_reason: str
    review_status: ReviewStatus
    surviving_record_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "classification": self.classification.value,
            "record_ids": list(self.record_ids),
            "source_references": list(self.source_references),
            "detection_method": self.detection_method,
            "matching_fields": list(self.matching_fields),
            "differing_fields": list(self.differing_fields),
            "evidence": list(self.evidence),
            "heuristic_similarity_score": self.heuristic_similarity_score,
            "score_note": (
                "heuristic_similarity_score is NOT a calibrated probability."
                if self.heuristic_similarity_score is not None
                else None
            ),
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "disposition": self.disposition.value,
            "disposition_reason": self.disposition_reason,
            "review_status": self.review_status.value,
            "surviving_record_id": self.surviving_record_id,
        }


@dataclass(frozen=True, slots=True)
class DerivedMergedRecord:
    """Traceable merged record derived from an authorised EXACT_DUPLICATE group."""

    merged_record_id: str
    group_id: str
    surviving_record_id: str
    contributing_record_ids: tuple[str, ...]
    values: Mapping[str, str]
    rule_id: str
    rule_version: str


@dataclass(frozen=True, slots=True)
class E6ExceptionRecord:
    """Structured exception record emitted during E6 deduplication or reconciliation."""

    source_reference: str
    group_id: str | None
    error_code: ErrorCode
    severity: ExceptionSeverity
    message: str
    recommended_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_reference": self.source_reference,
            "group_id": self.group_id or "",
            "error_code": self.error_code.value,
            "severity": self.severity.value,
            "message": self.message,
            "recommended_action": self.recommended_action,
        }


@dataclass(frozen=True, slots=True)
class DeduplicationResult:
    """Complete auditable outcome of a Milestone E6 deduplication execution."""

    job_id: JobId
    execution_id: ExecutionId
    idempotency_fingerprint: str
    config_fingerprint: str
    rule_id: str
    rule_version: str
    input_record_count: int
    retained_records: tuple[SourceRecord, ...]
    excluded_records: tuple[SourceRecord, ...]
    merged_records: tuple[DerivedMergedRecord, ...]
    groups: tuple[DuplicateGroup, ...]
    exceptions: tuple[E6ExceptionRecord, ...]
    quality_status: QualityStatus
    reconciliation_ok: bool
    duration_ms: int
    peak_memory_bytes: int | None
    skipped_duplicate_execution: bool = False
    output_artifacts: tuple[OutputArtifactRef, ...] = ()
    manifest: ExecutionManifest | None = None

    def count_by_classification(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for grp in self.groups:
            key = grp.classification.value
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items()))

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "idempotency_fingerprint": self.idempotency_fingerprint,
            "config_fingerprint": self.config_fingerprint,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "input_record_count": self.input_record_count,
            "retained_record_count": len(self.retained_records),
            "excluded_record_count": len(self.excluded_records),
            "merged_record_count": len(self.merged_records),
            "group_count": len(self.groups),
            "groups_by_classification": self.count_by_classification(),
            "exceptions_count": len(self.exceptions),
            "quality_status": self.quality_status.value,
            "reconciliation_ok": self.reconciliation_ok,
            "skipped_duplicate_execution": self.skipped_duplicate_execution,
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


@dataclass(frozen=True, slots=True)
class FxRatePolicy:
    """Explicit approved FX conversion policy (never implicit conversion)."""

    target_currency: str
    rate_date: str
    source: str
    rates_to_target: Mapping[str, Decimal]

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "target_currency": self.target_currency,
            "rate_date": self.rate_date,
            "source": self.source,
            "rates_to_target": {
                k: format(self.rates_to_target[k], "f")
                for k in sorted(self.rates_to_target.keys())
            },
        }


@dataclass(frozen=True, slots=True)
class ReconciliationConfig:
    """Versioned, validated configuration for cross-dataset reconciliation."""

    rule_id: str = "recon_default"
    rule_version: str = "1.0.0"
    pipeline_version: str = "0.6.0"
    source_a_id: str = "source_a"
    source_b_id: str = "source_b"
    strategy: ReconciliationStrategy = ReconciliationStrategy.COMPOSITE_KEY
    relationship_type: RelationshipType = RelationshipType.ONE_TO_ONE
    match_fields_a: tuple[str, ...] = ()
    match_fields_b: tuple[str, ...] = ()
    case_sensitive: bool = False
    trim_whitespace: bool = True
    collapse_whitespace: bool = False
    normalise_keys: bool = True
    null_policy: NullPolicy = NullPolicy.EXCLUDE_FROM_MATCH
    identifier_fields: tuple[str, ...] = ()
    amount_field_a: str | None = None
    amount_field_b: str | None = None
    currency_field_a: str | None = None
    currency_field_b: str | None = None
    default_currency_a: str | None = None
    default_currency_b: str | None = None
    fx_policy: FxRatePolicy | None = None
    numeric_tolerance: Decimal = Decimal("0.00")
    tolerance_mode: ToleranceMode = ToleranceMode.ABSOLUTE
    date_field_a: str | None = None
    date_field_b: str | None = None
    date_tolerance_days: int = 0
    partial_match_min_fields: int | None = None
    allow_many_to_many: bool = False
    max_group_size: int = 200
    output_formats: tuple[OutputFormat, ...] = (OutputFormat.CSV,)
    sanitize_formula_injection: bool = True
    max_temp_storage_bytes: int = 1_073_741_824
    excel_max_rows: int = 1_048_576
    execution_timeout_seconds: int = 1800
    enforce_idempotency: bool = True

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "pipeline_version": self.pipeline_version,
            "source_a_id": self.source_a_id,
            "source_b_id": self.source_b_id,
            "strategy": self.strategy.value,
            "relationship_type": self.relationship_type.value,
            "match_fields_a": list(self.match_fields_a),
            "match_fields_b": list(self.match_fields_b),
            "case_sensitive": self.case_sensitive,
            "trim_whitespace": self.trim_whitespace,
            "collapse_whitespace": self.collapse_whitespace,
            "normalise_keys": self.normalise_keys,
            "null_policy": self.null_policy.value,
            "amount_field_a": self.amount_field_a,
            "amount_field_b": self.amount_field_b,
            "currency_field_a": self.currency_field_a,
            "currency_field_b": self.currency_field_b,
            "default_currency_a": self.default_currency_a,
            "default_currency_b": self.default_currency_b,
            "fx_policy": self.fx_policy.to_canonical_dict() if self.fx_policy is not None else None,
            "numeric_tolerance": format(self.numeric_tolerance, "f"),
            "tolerance_mode": self.tolerance_mode.value,
            "date_field_a": self.date_field_a,
            "date_field_b": self.date_field_b,
            "date_tolerance_days": self.date_tolerance_days,
            "partial_match_min_fields": self.partial_match_min_fields,
            "allow_many_to_many": self.allow_many_to_many,
            "max_group_size": self.max_group_size,
            "output_formats": [f.value for f in self.output_formats],
        }

    def config_fingerprint(self) -> str:
        return canonical_sha256(self.to_canonical_dict())


@dataclass(frozen=True, slots=True)
class ReconciliationGroup:
    """One explainable reconciliation match group across Source A and Source B."""

    group_id: str
    status: MatchStatus
    relationship_type: RelationshipType
    source_a_record_ids: tuple[str, ...]
    source_b_record_ids: tuple[str, ...]
    matched_fields: tuple[str, ...]
    total_a: str | None
    total_b: str | None
    variance: str | None
    currency_a: str | None
    currency_b: str | None
    fx_applied: bool
    date_delta_days: int | None
    evidence: tuple[str, ...]
    rule_id: str
    rule_version: str
    review_status: ReviewStatus

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "status": self.status.value,
            "relationship_type": self.relationship_type.value,
            "source_a_record_ids": list(self.source_a_record_ids),
            "source_b_record_ids": list(self.source_b_record_ids),
            "matched_fields": list(self.matched_fields),
            "total_a": self.total_a,
            "total_b": self.total_b,
            "variance": self.variance,
            "currency_a": self.currency_a,
            "currency_b": self.currency_b,
            "fx_applied": self.fx_applied,
            "date_delta_days": self.date_delta_days,
            "evidence": list(self.evidence),
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "review_status": self.review_status.value,
        }


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    """Complete auditable outcome of a Milestone E6 reconciliation execution."""

    job_id: JobId
    execution_id: ExecutionId
    idempotency_fingerprint: str
    config_fingerprint: str
    rule_id: str
    rule_version: str
    source_a_count: int
    source_b_count: int
    groups: tuple[ReconciliationGroup, ...]
    unmatched_source_a: tuple[SourceRecord, ...]
    unmatched_source_b: tuple[SourceRecord, ...]
    exceptions: tuple[E6ExceptionRecord, ...]
    quality_status: QualityStatus
    reconciliation_ok: bool
    duration_ms: int
    peak_memory_bytes: int | None
    skipped_duplicate_execution: bool = False
    output_artifacts: tuple[OutputArtifactRef, ...] = ()
    manifest: ExecutionManifest | None = None

    def count_by_status(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for grp in self.groups:
            key = grp.status.value
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items()))

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "idempotency_fingerprint": self.idempotency_fingerprint,
            "config_fingerprint": self.config_fingerprint,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "source_a_count": self.source_a_count,
            "source_b_count": self.source_b_count,
            "group_count": len(self.groups),
            "groups_by_status": self.count_by_status(),
            "unmatched_source_a_count": len(self.unmatched_source_a),
            "unmatched_source_b_count": len(self.unmatched_source_b),
            "exceptions_count": len(self.exceptions),
            "quality_status": self.quality_status.value,
            "reconciliation_ok": self.reconciliation_ok,
            "skipped_duplicate_execution": self.skipped_duplicate_execution,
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
