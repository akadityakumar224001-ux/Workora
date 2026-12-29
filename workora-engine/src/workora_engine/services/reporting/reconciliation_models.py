"""Immutable domain models for RBI-6 Data Reconciliation, QA & Analytical Verification."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.core.status import ExceptionSeverity
from workora_engine.exceptions.models import ExceptionStatus
from workora_engine.services.data_processing.dedup_models import NullPolicy
from workora_engine.services.data_processing.models import RoundingMode
from workora_engine.services.reporting.modelling_models import (
    ApprovalStatus,
    RelationshipCardinality,
)

_REC_DEF_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rrec_[0-9a-f]{32}$")
_REC_EXEC_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rrex_[0-9a-f]{32}$")
_REC_EXC_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rexc_[0-9a-f]{32}$")
_REC_RES_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rrres_[0-9a-f]{32}$")


def _validate_id(val: str, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(val, str) or not pattern.fullmatch(val):
        raise ProcessingError(f"Invalid {label} format.", code=ErrorCode.CONFIGURATION_ERROR)
    return val


@dataclass(frozen=True, slots=True)
class ReconciliationConfigId:
    value: str

    def __post_init__(self) -> None:
        _validate_id(self.value, _REC_DEF_ID_RE, "ReconciliationConfigId")

    @classmethod
    def generate(cls) -> ReconciliationConfigId:
        return cls(f"rrec_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class ReconciliationExecutionId:
    value: str

    def __post_init__(self) -> None:
        _validate_id(self.value, _REC_EXEC_ID_RE, "ReconciliationExecutionId")

    @classmethod
    def generate(cls) -> ReconciliationExecutionId:
        return cls(f"rrex_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class ReconciliationExceptionId:
    value: str

    def __post_init__(self) -> None:
        _validate_id(self.value, _REC_EXC_ID_RE, "ReconciliationExceptionId")

    @classmethod
    def generate(cls) -> ReconciliationExceptionId:
        return cls(f"rexc_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class ReconciliationResultId:
    value: str

    def __post_init__(self) -> None:
        _validate_id(self.value, _REC_RES_ID_RE, "ReconciliationResultId")

    @classmethod
    def generate(cls) -> ReconciliationResultId:
        return cls(f"rrres_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


class ReconciliationMatchStatus(StrEnum):
    """Record-level reconciliation classifications per RBI-6 §6."""

    EXACT_MATCH = "EXACT_MATCH"
    MATCHED_WITH_VARIANCE = "MATCHED_WITH_VARIANCE"
    PARTIAL_MATCH = "PARTIAL_MATCH"
    UNMATCHED_SOURCE = "UNMATCHED_SOURCE"
    UNMATCHED_TARGET = "UNMATCHED_TARGET"
    DUPLICATE_SOURCE = "DUPLICATE_SOURCE"
    DUPLICATE_TARGET = "DUPLICATE_TARGET"
    CONFLICTING_RECORD = "CONFLICTING_RECORD"
    AMBIGUOUS_MATCH = "AMBIGUOUS_MATCH"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    INVALID_RECORD = "INVALID_RECORD"


class ReconciliationOutcomeStatus(StrEnum):
    """Overall reconciliation execution outcomes per RBI-6 §15."""

    RECONCILED = "RECONCILED"
    RECONCILED_WITH_WARNINGS = "RECONCILED_WITH_WARNINGS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    NOT_RECONCILED = "NOT_RECONCILED"
    FAILED = "FAILED"
    PARTIALLY_RECONCILED = "PARTIALLY_RECONCILED"


class ReleaseEligibility(StrEnum):
    """Separate downstream reporting release decision per RBI-6 §16."""

    ELIGIBLE = "ELIGIBLE"
    ELIGIBLE_WITH_WARNINGS = "ELIGIBLE_WITH_WARNINGS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    BLOCKED = "BLOCKED"


class MatchingStrategy(StrEnum):
    """Deterministic record matching strategies per RBI-6 §5."""

    EXACT_KEY = "EXACT_KEY"
    COMPOSITE_KEY = "COMPOSITE_KEY"
    NORMALISED_KEY = "NORMALISED_KEY"
    ALIAS_KEY = "ALIAS_KEY"
    DATE_TOLERANT = "DATE_TOLERANT"
    NUMERIC_TOLERANT = "NUMERIC_TOLERANT"


class ToleranceUnit(StrEnum):
    """Explicit unit for tolerance thresholds per RBI-6 §13."""

    ABSOLUTE = "ABSOLUTE"
    PERCENT = "PERCENT"
    DAYS = "DAYS"
    ROWS = "ROWS"


class FieldComparisonMode(StrEnum):
    """Supported field-level comparison modes per RBI-6 §7."""

    EXACT_TEXT = "EXACT_TEXT"
    CASE_NORMALISED = "CASE_NORMALISED"
    WHITESPACE_NORMALISED = "WHITESPACE_NORMALISED"
    DATE = "DATE"
    NUMERIC = "NUMERIC"
    DECIMAL_FINANCIAL = "DECIMAL_FINANCIAL"
    PERCENTAGE = "PERCENTAGE"
    CATEGORY = "CATEGORY"


class AggregateOp(StrEnum):
    """Aggregate control-total operations per RBI-6 §9."""

    SUM = "SUM"
    COUNT = "COUNT"
    COUNT_DISTINCT = "COUNT_DISTINCT"
    MIN = "MIN"
    MAX = "MAX"


class PeriodCompletenessStatus(StrEnum):
    """Distinguishes missing/empty/zero/partial/failed periods per RBI-6 §12."""

    COMPLETE = "COMPLETE"
    ZERO_ACTIVITY = "ZERO_ACTIVITY"
    NO_DATA = "NO_DATA"
    MISSING_SOURCE = "MISSING_SOURCE"
    INCOMPLETE_SOURCE = "INCOMPLETE_SOURCE"
    PARTIAL_PERIOD = "PARTIAL_PERIOD"
    DUPLICATE_PERIOD = "DUPLICATE_PERIOD"
    UNEXPECTED_GAP = "UNEXPECTED_GAP"
    LATE_ARRIVING = "LATE_ARRIVING"
    PROCESSING_FAILURE = "PROCESSING_FAILURE"


@dataclass(frozen=True, slots=True)
class ToleranceRule:
    """Explicit, non-wildcard tolerance definition per RBI-6 §13."""

    field_or_metric: str
    unit: ToleranceUnit
    threshold: Decimal
    comparison_method: str = "abs_diff"
    rounding_mode: RoundingMode = RoundingMode.HALF_UP
    currency: str | None = None
    approval_status: ApprovalStatus = ApprovalStatus.APPROVED

    def __post_init__(self) -> None:
        if not self.field_or_metric.strip() or self.field_or_metric.strip() == "*":
            raise SecurityError(
                "ToleranceRule must target a specific field or metric (no '*' wildcard).",
                code=ErrorCode.UNSAFE_CONFIGURATION,
            )
        if not self.threshold.is_finite() or self.threshold < 0:
            raise ProcessingError(
                "ToleranceRule.threshold must be finite and non-negative.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_or_metric": self.field_or_metric,
            "unit": self.unit.value,
            "threshold": str(self.threshold),
            "comparison_method": self.comparison_method,
            "rounding_mode": self.rounding_mode.value,
            "currency": self.currency,
            "approval_status": self.approval_status.value,
        }


@dataclass(frozen=True, slots=True)
class FieldComparisonRule:
    """Field comparison instruction preserving original values."""

    source_field: str
    target_field: str
    mode: FieldComparisonMode
    tolerance: ToleranceRule | None = None
    case_sensitive: bool = False
    trim_whitespace: bool = True
    category_aliases: Mapping[str, str] = field(default_factory=dict)
    allow_null_match: bool = False
    respect_sign: bool = True
    rounding_scale: int | None = None
    rounding_mode: RoundingMode = RoundingMode.HALF_UP

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_field": self.source_field,
            "target_field": self.target_field,
            "mode": self.mode.value,
            "tolerance": self.tolerance.to_dict() if self.tolerance else None,
            "case_sensitive": self.case_sensitive,
            "trim_whitespace": self.trim_whitespace,
            "category_aliases": dict(sorted(self.category_aliases.items())),
            "allow_null_match": self.allow_null_match,
            "respect_sign": self.respect_sign,
            "rounding_scale": self.rounding_scale,
            "rounding_mode": self.rounding_mode.value,
        }


@dataclass(frozen=True, slots=True)
class CurrencyRule:
    """Explicit currency separation rule (never performs implicit conversion)."""

    source_currency_field: str | None = None
    target_currency_field: str | None = None
    expected_currency: str | None = None
    require_matching_currency: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_currency_field": self.source_currency_field,
            "target_currency_field": self.target_currency_field,
            "expected_currency": self.expected_currency,
            "require_matching_currency": self.require_matching_currency,
        }


@dataclass(frozen=True, slots=True)
class PeriodExpectationRule:
    """Configurable period completeness expectations (never assumes monthly)."""

    date_field: str
    expected_periods: tuple[str, ...] = ()
    period_granularity: str = "MONTH"
    expected_sources_per_period: int = 1
    allow_partial_periods: bool = False
    allow_zero_activity: bool = True
    volume_drop_warn_pct: Decimal = Decimal("50")
    volume_spike_warn_pct: Decimal = Decimal("100")
    cutoff_date: date | None = None
    historical_checksums: Mapping[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "date_field": self.date_field,
            "expected_periods": list(self.expected_periods),
            "period_granularity": self.period_granularity,
            "expected_sources_per_period": self.expected_sources_per_period,
            "allow_partial_periods": self.allow_partial_periods,
            "allow_zero_activity": self.allow_zero_activity,
            "volume_drop_warn_pct": str(self.volume_drop_warn_pct),
            "volume_spike_warn_pct": str(self.volume_spike_warn_pct),
            "cutoff_date": self.cutoff_date.isoformat() if self.cutoff_date else None,
            "historical_checksums": dict(sorted(self.historical_checksums.items())),
        }


@dataclass(frozen=True, slots=True)
class AggregateCheckSpec:
    """Specification for an aggregate/control-total reconciliation check."""

    name: str
    op: AggregateOp
    source_field: str
    target_field: str
    group_by_source: tuple[str, ...] = ()
    group_by_target: tuple[str, ...] = ()
    tolerance: ToleranceRule | None = None
    currency_field: str | None = None
    verify_grouped_exhaustiveness: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "op": self.op.value,
            "source_field": self.source_field,
            "target_field": self.target_field,
            "group_by_source": list(self.group_by_source),
            "group_by_target": list(self.group_by_target),
            "tolerance": self.tolerance.to_dict() if self.tolerance else None,
            "currency_field": self.currency_field,
            "verify_grouped_exhaustiveness": self.verify_grouped_exhaustiveness,
        }


@dataclass(frozen=True, slots=True)
class ReleasePolicyConfig:
    """Configurable downstream release gating policy per RBI-6 §16."""

    block_on_critical: bool = True
    block_on_unapproved_config: bool = True
    block_on_missing_source: bool = True
    block_on_failed_checks: bool = True
    block_on_incomplete_period: bool = True
    financial_variance_block_threshold: Decimal | None = Decimal("0.01")
    warn_on_tolerance_variance: bool = True

    def fingerprint(self) -> str:
        return canonical_sha256(
            {
                "block_on_critical": self.block_on_critical,
                "block_on_unapproved_config": self.block_on_unapproved_config,
                "block_on_missing_source": self.block_on_missing_source,
                "block_on_failed_checks": self.block_on_failed_checks,
                "block_on_incomplete_period": self.block_on_incomplete_period,
                "financial_variance_block_threshold": (
                    str(self.financial_variance_block_threshold)
                    if self.financial_variance_block_threshold is not None
                    else None
                ),
                "warn_on_tolerance_variance": self.warn_on_tolerance_variance,
            }
        )


@dataclass(frozen=True, slots=True)
class ReconciliationDefinition:
    """Versioned, reusable reconciliation definition per RBI-6 §4."""

    reconciliation_id: ReconciliationConfigId
    name: str
    description: str
    version: str
    source_dataset_ref: str
    target_dataset_ref: str
    source_keys: tuple[str, ...]
    target_keys: tuple[str, ...]
    source_version: str = "1"
    target_version: str = "1"
    tenant_id: str | None = None
    matching_strategy: MatchingStrategy = MatchingStrategy.EXACT_KEY
    key_aliases: Mapping[str, str] = field(default_factory=dict)
    date_match_tolerance_days: int = 0
    numeric_match_tolerance: Decimal = Decimal("0")
    comparison_rules: tuple[FieldComparisonRule, ...] = ()
    tolerances: tuple[ToleranceRule, ...] = ()
    aggregate_checks: tuple[AggregateCheckSpec, ...] = ()
    currency_rule: CurrencyRule = field(default_factory=CurrencyRule)
    period_rule: PeriodExpectationRule | None = None
    null_policy: NullPolicy = NullPolicy.EXCLUDE_FROM_MATCH
    case_sensitive_keys: bool = False
    trim_keys: bool = True
    flag_duplicates: bool = True
    expected_cardinality: RelationshipCardinality = RelationshipCardinality.ONE_TO_ONE
    allow_many_to_many: bool = False
    scope_label: str = "FULL"
    max_records: int = 1_500_000
    max_exceptions: int = 50_000
    timeout_seconds: int = 300
    approval_status: ApprovalStatus = ApprovalStatus.PENDING_REVIEW
    approved_by: str | None = None
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.name.strip() or not self.version.strip():
            raise ProcessingError(
                "ReconciliationDefinition name and version must not be empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not self.source_keys or not self.target_keys:
            raise ProcessingError(
                "ReconciliationDefinition requires source_keys and target_keys.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if len(self.source_keys) != len(self.target_keys):
            raise ProcessingError(
                "source_keys and target_keys must have identical length.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if (
            self.expected_cardinality is RelationshipCardinality.MANY_TO_MANY
            and not self.allow_many_to_many
        ):
            raise SecurityError(
                "MANY_TO_MANY reconciliation requires allow_many_to_many=True explicitly.",
                code=ErrorCode.UNSAFE_CONFIGURATION,
            )
        if self.date_match_tolerance_days < 0 or self.numeric_match_tolerance < 0:
            raise ProcessingError(
                "Match tolerances must be non-negative.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_records <= 0 or self.max_exceptions <= 0 or self.timeout_seconds <= 0:
            raise ProcessingError(
                "Resource limits must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def config_fingerprint(self) -> str:
        return canonical_sha256(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "reconciliation_id": self.reconciliation_id.value,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "tenant_id": self.tenant_id,
            "source_dataset_ref": self.source_dataset_ref,
            "target_dataset_ref": self.target_dataset_ref,
            "source_version": self.source_version,
            "target_version": self.target_version,
            "source_keys": list(self.source_keys),
            "target_keys": list(self.target_keys),
            "matching_strategy": self.matching_strategy.value,
            "key_aliases": dict(sorted(self.key_aliases.items())),
            "date_match_tolerance_days": self.date_match_tolerance_days,
            "numeric_match_tolerance": str(self.numeric_match_tolerance),
            "comparison_rules": [r.to_dict() for r in self.comparison_rules],
            "tolerances": [t.to_dict() for t in self.tolerances],
            "aggregate_checks": [a.to_dict() for a in self.aggregate_checks],
            "currency_rule": self.currency_rule.to_dict(),
            "period_rule": self.period_rule.to_dict() if self.period_rule else None,
            "null_policy": self.null_policy.value,
            "case_sensitive_keys": self.case_sensitive_keys,
            "trim_keys": self.trim_keys,
            "flag_duplicates": self.flag_duplicates,
            "expected_cardinality": self.expected_cardinality.value,
            "allow_many_to_many": self.allow_many_to_many,
            "scope_label": self.scope_label,
            "max_records": self.max_records,
            "max_exceptions": self.max_exceptions,
            "timeout_seconds": self.timeout_seconds,
            "approval_status": self.approval_status.value,
            "approved_by": self.approved_by,
        }


@dataclass(frozen=True, slots=True)
class FieldComparisonOutcome:
    """Field-level comparison preserving original values & applied tolerance."""

    source_field: str
    target_field: str
    original_source_value: Any
    original_target_value: Any
    normalised_source_value: str | None
    normalised_target_value: str | None
    difference: str | None
    applied_rule: FieldComparisonMode
    tolerance_applied: str | None
    exact_match: bool
    within_tolerance: bool
    is_missing_difference: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_field": self.source_field,
            "target_field": self.target_field,
            "original_source_value": (
                None if self.original_source_value is None else str(self.original_source_value)
            ),
            "original_target_value": (
                None if self.original_target_value is None else str(self.original_target_value)
            ),
            "normalised_source_value": self.normalised_source_value,
            "normalised_target_value": self.normalised_target_value,
            "difference": self.difference,
            "applied_rule": self.applied_rule.value,
            "tolerance_applied": self.tolerance_applied,
            "exact_match": self.exact_match,
            "within_tolerance": self.within_tolerance,
            "is_missing_difference": self.is_missing_difference,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class RecordMatchEntry:
    """One record-level reconciliation outcome preserving full evidence."""

    source_refs: tuple[str, ...]
    target_refs: tuple[str, ...]
    candidate_refs: tuple[str, ...]
    matching_keys: tuple[str, ...]
    matching_method: MatchingStrategy
    status: ReconciliationMatchStatus
    field_outcomes: tuple[FieldComparisonOutcome, ...] = ()
    evidence: str = ""
    tolerance_applied: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_refs": list(self.source_refs),
            "target_refs": list(self.target_refs),
            "candidate_refs": list(self.candidate_refs),
            "matching_keys": list(self.matching_keys),
            "matching_method": self.matching_method.value,
            "status": self.status.value,
            "field_outcomes": [f.to_dict() for f in self.field_outcomes],
            "evidence": self.evidence,
            "tolerance_applied": self.tolerance_applied,
        }


@dataclass(frozen=True, slots=True)
class AggregateCheckResult:
    """Result of one aggregate / control-total reconciliation check."""

    name: str
    op: AggregateOp
    group_key: dict[str, str]
    source_aggregate: Decimal | None
    target_aggregate: Decimal | None
    absolute_variance: Decimal | None
    percentage_variance: Decimal | None
    tolerance_applied: str | None
    source_record_count: int
    target_record_count: int
    passed: bool
    within_tolerance: bool
    currency: str | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "op": self.op.value,
            "group_key": dict(self.group_key),
            "source_aggregate": (
                str(self.source_aggregate) if self.source_aggregate is not None else None
            ),
            "target_aggregate": (
                str(self.target_aggregate) if self.target_aggregate is not None else None
            ),
            "absolute_variance": (
                str(self.absolute_variance) if self.absolute_variance is not None else None
            ),
            "percentage_variance": (
                str(self.percentage_variance) if self.percentage_variance is not None else None
            ),
            "tolerance_applied": self.tolerance_applied,
            "source_record_count": self.source_record_count,
            "target_record_count": self.target_record_count,
            "passed": self.passed,
            "within_tolerance": self.within_tolerance,
            "currency": self.currency,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class AnalyticalVerificationResult:
    """Independent verification outcome for an RBI-5 calculation output."""

    check_name: str
    verification_method: str
    expected_value: Decimal | None
    observed_value: Decimal | None
    difference: Decimal | None
    passed: bool
    status: str
    lineage_ref: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_name": self.check_name,
            "verification_method": self.verification_method,
            "expected_value": (
                str(self.expected_value) if self.expected_value is not None else None
            ),
            "observed_value": (
                str(self.observed_value) if self.observed_value is not None else None
            ),
            "difference": str(self.difference) if self.difference is not None else None,
            "passed": self.passed,
            "status": self.status,
            "lineage_ref": self.lineage_ref,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class PeriodCompletenessFinding:
    """Finding distinguishing no-data, zero-activity, missing, partial & failed periods."""

    period_label: str
    status: PeriodCompletenessStatus
    expected_sources: int
    observed_sources: int
    row_count: int
    late_record_count: int = 0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "period_label": self.period_label,
            "status": self.status.value,
            "expected_sources": self.expected_sources,
            "observed_sources": self.observed_sources,
            "row_count": self.row_count,
            "late_record_count": self.late_record_count,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class ReconciliationExceptionAuditEvent:
    timestamp: datetime
    actor: str
    action: str
    from_status: ExceptionStatus
    to_status: ExceptionStatus
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp.isoformat(),
            "actor": self.actor,
            "action": self.action,
            "from_status": self.from_status.value,
            "to_status": self.to_status.value,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ReconciliationException:
    """Structured, auditable reconciliation exception per RBI-6 §14."""

    exception_id: ReconciliationExceptionId
    reconciliation_id: ReconciliationConfigId
    execution_id: ReconciliationExecutionId
    source_ref: str
    target_ref: str
    record_refs: tuple[str, ...]
    field_refs: tuple[str, ...]
    exception_category: str
    severity: ExceptionSeverity
    description: str
    evidence: str
    variance: str | None
    applied_tolerance: str | None
    recommended_investigation: str
    status: ExceptionStatus = ExceptionStatus.OPEN
    waiver_reason: str | None = None
    audit_events: tuple[ReconciliationExceptionAuditEvent, ...] = ()
    created_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exception_id": self.exception_id.value,
            "reconciliation_id": self.reconciliation_id.value,
            "execution_id": self.execution_id.value,
            "source_ref": self.source_ref,
            "target_ref": self.target_ref,
            "record_refs": list(self.record_refs),
            "field_refs": list(self.field_refs),
            "exception_category": self.exception_category,
            "severity": self.severity.value,
            "description": self.description,
            "evidence": self.evidence,
            "variance": self.variance,
            "applied_tolerance": self.applied_tolerance,
            "recommended_investigation": self.recommended_investigation,
            "status": self.status.value,
            "waiver_reason": self.waiver_reason,
            "audit_events": [e.to_dict() for e in self.audit_events],
            "created_at": self.created_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class QualityScoreBreakdown:
    """Transparent quality score; never masks critical failures or unassessed checks."""

    overall_score: Decimal | None
    formula: str
    component_scores: Mapping[str, Decimal | None]
    unassessed_checks: tuple[str, ...]
    has_critical_failures: bool
    caveat: str = "A high quality score does not prove business or accounting accuracy."

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_score": str(self.overall_score) if self.overall_score is not None else None,
            "formula": self.formula,
            "component_scores": {
                k: (str(v) if v is not None else None)
                for k, v in sorted(self.component_scores.items())
            },
            "unassessed_checks": list(self.unassessed_checks),
            "has_critical_failures": self.has_critical_failures,
            "caveat": self.caveat,
        }


@dataclass(frozen=True, slots=True)
class ReconciliationSummary:
    """Transparent summary counts and totals per RBI-6 §15."""

    total_source_records: int
    total_target_records: int
    matched_records: int
    exact_matches: int
    variance_matches: int
    partial_matches: int
    unmatched_source: int
    unmatched_target: int
    duplicate_source: int
    duplicate_target: int
    conflicting_records: int
    ambiguous_matches: int
    invalid_records: int
    exceptions_by_severity: Mapping[str, int]
    reconciled_totals: Mapping[str, str]
    unreconciled_totals: Mapping[str, str]
    completeness_summary: Mapping[str, int]
    warnings: tuple[str, ...]
    quality_score: QualityScoreBreakdown
    outcome_status: ReconciliationOutcomeStatus

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_source_records": self.total_source_records,
            "total_target_records": self.total_target_records,
            "matched_records": self.matched_records,
            "exact_matches": self.exact_matches,
            "variance_matches": self.variance_matches,
            "partial_matches": self.partial_matches,
            "unmatched_source": self.unmatched_source,
            "unmatched_target": self.unmatched_target,
            "duplicate_source": self.duplicate_source,
            "duplicate_target": self.duplicate_target,
            "conflicting_records": self.conflicting_records,
            "ambiguous_matches": self.ambiguous_matches,
            "invalid_records": self.invalid_records,
            "exceptions_by_severity": dict(sorted(self.exceptions_by_severity.items())),
            "reconciled_totals": dict(sorted(self.reconciled_totals.items())),
            "unreconciled_totals": dict(sorted(self.unreconciled_totals.items())),
            "completeness_summary": dict(sorted(self.completeness_summary.items())),
            "warnings": list(self.warnings),
            "quality_score": self.quality_score.to_dict(),
            "outcome_status": self.outcome_status.value,
        }


@dataclass(frozen=True, slots=True)
class ReleaseEligibilityAssessment:
    """Separate release eligibility decision per RBI-6 §16."""

    eligibility: ReleaseEligibility
    blocking_reasons: tuple[str, ...]
    warning_reasons: tuple[str, ...]
    policy_fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "eligibility": self.eligibility.value,
            "blocking_reasons": list(self.blocking_reasons),
            "warning_reasons": list(self.warning_reasons),
            "policy_fingerprint": self.policy_fingerprint,
        }


@dataclass(frozen=True, slots=True)
class ReconciliationLineage:
    reconciliation_id: str
    reconciliation_version: str
    config_fingerprint: str
    source_dataset_ref: str
    source_version: str
    source_sha256: str | None
    target_dataset_ref: str
    target_version: str
    target_sha256: str | None
    model_id: str | None = None
    model_version: str | None = None
    metric_id: str | None = None
    metric_version: str | None = None
    calculation_execution_id: str | None = None
    engine_version: str = "rbi6-1.0.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "reconciliation_id": self.reconciliation_id,
            "reconciliation_version": self.reconciliation_version,
            "config_fingerprint": self.config_fingerprint,
            "source_dataset_ref": self.source_dataset_ref,
            "source_version": self.source_version,
            "source_sha256": self.source_sha256,
            "target_dataset_ref": self.target_dataset_ref,
            "target_version": self.target_version,
            "target_sha256": self.target_sha256,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "metric_id": self.metric_id,
            "metric_version": self.metric_version,
            "calculation_execution_id": self.calculation_execution_id,
            "engine_version": self.engine_version,
        }


@dataclass(frozen=True, slots=True)
class ReconciliationExecutionResult:
    """Immutable versioned reconciliation & verification result."""

    result_id: ReconciliationResultId
    reconciliation_id: ReconciliationConfigId
    execution_id: ReconciliationExecutionId
    job_id: JobId
    core_execution_id: ExecutionId
    result_version: int
    summary: ReconciliationSummary
    release_assessment: ReleaseEligibilityAssessment
    match_entries: tuple[RecordMatchEntry, ...]
    aggregate_results: tuple[AggregateCheckResult, ...]
    analytical_verifications: tuple[AnalyticalVerificationResult, ...]
    completeness_findings: tuple[PeriodCompletenessFinding, ...]
    exceptions: tuple[ReconciliationException, ...]
    lineage: ReconciliationLineage
    timings_ms: Mapping[str, float] = field(default_factory=dict)
    cache_hit: bool = False
    created_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "result_id": self.result_id.value,
            "reconciliation_id": self.reconciliation_id.value,
            "execution_id": self.execution_id.value,
            "job_id": self.job_id.value,
            "core_execution_id": self.core_execution_id.value,
            "result_version": self.result_version,
            "summary": self.summary.to_dict(),
            "release_assessment": self.release_assessment.to_dict(),
            "match_entries": [m.to_dict() for m in self.match_entries],
            "aggregate_results": [a.to_dict() for a in self.aggregate_results],
            "analytical_verifications": [v.to_dict() for v in self.analytical_verifications],
            "completeness_findings": [c.to_dict() for c in self.completeness_findings],
            "exceptions": [e.to_dict() for e in self.exceptions],
            "lineage": self.lineage.to_dict(),
            "timings_ms": {k: round(v, 3) for k, v in sorted(self.timings_ms.items())},
            "cache_hit": self.cache_hit,
            "created_at": self.created_at.isoformat(),
        }
