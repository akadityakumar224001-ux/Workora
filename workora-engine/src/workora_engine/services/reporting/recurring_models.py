"""Immutable domain models for RBI-10 Recurring Reporting, Refresh & Execution Management."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.services.reporting.reconciliation_models import ReleaseEligibility
from workora_engine.services.reporting.report_models import DeliveryPolicy, ReportOutputFormat

_DEF_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rdef_[0-9a-f]{32}$")
_SCH_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rsch_[0-9a-f]{32}$")
_EXEC_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rrecx_[0-9a-f]{32}$")
_RFR_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rrfr_[0-9a-f]{32}$")
_TIME_RE: Final[re.Pattern[str]] = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")


def _chk(val: str, pat: re.Pattern[str], label: str) -> str:
    if not isinstance(val, str) or not pat.fullmatch(val):
        raise ProcessingError(f"Invalid {label}: {val!r}", code=ErrorCode.CONFIGURATION_ERROR)
    return val


@dataclass(frozen=True, slots=True)
class RecurringDefinitionId:
    value: str

    def __post_init__(self) -> None:
        _chk(self.value, _DEF_ID_RE, "RecurringDefinitionId")

    @classmethod
    def generate(cls) -> RecurringDefinitionId:
        return cls(f"rdef_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class ScheduleId:
    value: str

    def __post_init__(self) -> None:
        _chk(self.value, _SCH_ID_RE, "ScheduleId")

    @classmethod
    def generate(cls) -> ScheduleId:
        return cls(f"rsch_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class RecurringExecutionId:
    value: str

    def __post_init__(self) -> None:
        _chk(self.value, _EXEC_ID_RE, "RecurringExecutionId")

    @classmethod
    def generate(cls) -> RecurringExecutionId:
        return cls(f"rrecx_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class RefreshId:
    value: str

    def __post_init__(self) -> None:
        _chk(self.value, _RFR_ID_RE, "RefreshId")

    @classmethod
    def generate(cls) -> RefreshId:
        return cls(f"rrfr_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


class RecurrenceType(StrEnum):
    ONCE = "ONCE"
    DAILY = "DAILY"
    WEEKLY = "WEEKLY"
    MONTHLY = "MONTHLY"
    QUARTERLY = "QUARTERLY"
    CUSTOM_DAYS = "CUSTOM_DAYS"


class MissedRunPolicy(StrEnum):
    RUN_MISSED_ONCE = "RUN_MISSED_ONCE"
    SKIP_MISSED = "SKIP_MISSED"
    RUN_LATEST_ONLY = "RUN_LATEST_ONLY"
    REQUIRE_OPERATOR_REVIEW = "REQUIRE_OPERATOR_REVIEW"


class ReportingPeriodPolicy(StrEnum):
    PREVIOUS_DAY = "PREVIOUS_DAY"
    PREVIOUS_COMPLETE_WEEK = "PREVIOUS_COMPLETE_WEEK"
    PREVIOUS_COMPLETE_MONTH = "PREVIOUS_COMPLETE_MONTH"
    PREVIOUS_COMPLETE_QUARTER = "PREVIOUS_COMPLETE_QUARTER"
    PREVIOUS_COMPLETE_YEAR = "PREVIOUS_COMPLETE_YEAR"
    MTD = "MTD"
    QTD = "QTD"
    YTD = "YTD"
    ROLLING_DAYS = "ROLLING_DAYS"
    CUSTOM = "CUSTOM"


class DependencyVersionPolicy(StrEnum):
    PINNED_VERSION = "PINNED_VERSION"
    APPROVED_LATEST_VERSION = "APPROVED_LATEST_VERSION"
    EXPLICIT_UPDATE_REQUIRED = "EXPLICIT_UPDATE_REQUIRED"


class SourceRefreshStatus(StrEnum):
    NEW = "NEW"
    UNCHANGED = "UNCHANGED"
    UPDATED = "UPDATED"
    REPLACED = "REPLACED"
    MISSING = "MISSING"
    INVALID = "INVALID"
    OUTDATED = "OUTDATED"
    INCOMPLETE = "INCOMPLETE"


class RecurringExecutionStatus(StrEnum):
    """All 17 lifecycle states per RBI-10 §11."""

    SCHEDULED = "SCHEDULED"
    DUE = "DUE"
    INITIALISING = "INITIALISING"
    WAITING_FOR_DATA = "WAITING_FOR_DATA"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
    VALIDATING = "VALIDATING"
    READY = "READY"
    RUNNING = "RUNNING"
    PARTIALLY_COMPLETED = "PARTIALLY_COMPLETED"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_WARNINGS = "COMPLETED_WITH_WARNINGS"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    RETRY_PENDING = "RETRY_PENDING"
    CANCELLED = "CANCELLED"
    SKIPPED = "SKIPPED"
    EXPIRED = "EXPIRED"


class RunTriggerKind(StrEnum):
    SCHEDULED = "SCHEDULED"
    MANUAL = "MANUAL"
    HISTORICAL_BACKFILL = "HISTORICAL_BACKFILL"
    CORRECTION = "CORRECTION"
    RETRY = "RETRY"


class ReportRunLabel(StrEnum):
    ORIGINAL_SCHEDULED = "ORIGINAL_SCHEDULED"
    MANUAL_RERUN = "MANUAL_RERUN"
    CORRECTED_REPORT = "CORRECTED_REPORT"
    HISTORICAL_BACKFILL = "HISTORICAL_BACKFILL"
    SUPERSEDED = "SUPERSEDED"


@dataclass(frozen=True, slots=True)
class ScheduleDefinition:
    schedule_id: ScheduleId
    recurrence_type: RecurrenceType
    start_date: date
    execution_time: str = "06:00"  # HH:MM local time
    timezone_name: str = "UTC"
    end_date: date | None = None
    weekdays: tuple[int, ...] = ()  # 0=Mon..6=Sun for WEEKLY
    day_of_month: int = 1  # 1..31 for MONTHLY / QUARTERLY (clamped at month end)
    custom_interval_days: int | None = None
    missed_run_policy: MissedRunPolicy = MissedRunPolicy.RUN_MISSED_ONCE
    enabled: bool = True
    paused: bool = False
    next_run_utc: datetime | None = None
    last_run_utc: datetime | None = None

    def __post_init__(self) -> None:
        _chk(self.execution_time, _TIME_RE, "execution_time (HH:MM)")
        try:
            ZoneInfo(self.timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ProcessingError(
                f"Invalid timezone_name: {self.timezone_name!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            ) from exc
        if self.end_date is not None and self.end_date < self.start_date:
            raise ProcessingError(
                "ScheduleDefinition.end_date must be >= start_date.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not (1 <= self.day_of_month <= 31):
            raise ProcessingError(
                "day_of_month must be in 1..31.", code=ErrorCode.CONFIGURATION_ERROR
            )
        if self.recurrence_type is RecurrenceType.WEEKLY:
            if not self.weekdays or any(d < 0 or d > 6 for d in self.weekdays):
                raise ProcessingError(
                    "WEEKLY schedule requires weekdays in 0..6.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
        if self.recurrence_type is RecurrenceType.CUSTOM_DAYS:
            if self.custom_interval_days is None or self.custom_interval_days <= 0:
                raise ProcessingError(
                    "CUSTOM_DAYS schedule requires positive custom_interval_days.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id.value,
            "recurrence_type": self.recurrence_type.value,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat() if self.end_date else None,
            "execution_time": self.execution_time,
            "timezone_name": self.timezone_name,
            "weekdays": list(self.weekdays),
            "day_of_month": self.day_of_month,
            "custom_interval_days": self.custom_interval_days,
            "missed_run_policy": self.missed_run_policy.value,
            "enabled": self.enabled,
            "paused": self.paused,
            "next_run_utc": self.next_run_utc.isoformat() if self.next_run_utc else None,
            "last_run_utc": self.last_run_utc.isoformat() if self.last_run_utc else None,
        }


@dataclass(frozen=True, slots=True)
class RecurringReportDefinition:
    recurring_id: RecurringDefinitionId
    name: str
    tenant_id: str
    customer_ref: str
    template_id: str
    template_version: str
    config_ref: str
    schedule: ScheduleDefinition
    version: int = 1
    business_unit: str = "default"
    dashboard_id: str | None = None
    dashboard_version: str | None = None
    model_id: str | None = None
    model_version: str | None = None
    metric_versions: Mapping[str, str] = field(default_factory=dict)
    required_sources: tuple[str, ...] = ()
    period_policy: ReportingPeriodPolicy = ReportingPeriodPolicy.PREVIOUS_COMPLETE_MONTH
    fiscal_year_start_month: int = 1
    rolling_days: int = 30
    custom_period_start: date | None = None
    custom_period_end: date | None = None
    dependency_policy: DependencyVersionPolicy = DependencyVersionPolicy.PINNED_VERSION
    requested_formats: tuple[ReportOutputFormat, ...] = (
        ReportOutputFormat.XLSX,
        ReportOutputFormat.PDF,
    )
    delivery_policy: DeliveryPolicy = DeliveryPolicy.APPROVED_WITH_WARNINGS
    min_release_eligibility: ReleaseEligibility = ReleaseEligibility.ELIGIBLE_WITH_WARNINGS
    enabled: bool = True
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.tenant_id.strip() or not self.customer_ref.strip():
            raise ProcessingError(
                "RecurringReportDefinition requires tenant_id and customer_ref.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not (1 <= self.fiscal_year_start_month <= 12):
            raise ProcessingError(
                "fiscal_year_start_month must be in 1..12.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.version <= 0:
            raise ProcessingError("version must be positive.", code=ErrorCode.CONFIGURATION_ERROR)

    def definition_fingerprint(self) -> str:
        return canonical_sha256(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "recurring_id": self.recurring_id.value,
            "name": self.name,
            "version": self.version,
            "tenant_id": self.tenant_id,
            "customer_ref": self.customer_ref,
            "business_unit": self.business_unit,
            "template_id": self.template_id,
            "template_version": self.template_version,
            "dashboard_id": self.dashboard_id,
            "dashboard_version": self.dashboard_version,
            "config_ref": self.config_ref,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "metric_versions": dict(sorted(self.metric_versions.items())),
            "required_sources": list(self.required_sources),
            "period_policy": self.period_policy.value,
            "fiscal_year_start_month": self.fiscal_year_start_month,
            "rolling_days": self.rolling_days,
            "dependency_policy": self.dependency_policy.value,
            "requested_formats": [f.value for f in self.requested_formats],
            "delivery_policy": self.delivery_policy.value,
            "min_release_eligibility": self.min_release_eligibility.value,
            "enabled": self.enabled,
            "schedule": self.schedule.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class ResolvedPeriodWindow:
    label: str
    start_date: date
    end_date: date
    start_utc: datetime
    end_utc: datetime
    timezone_name: str
    is_partial: bool
    fiscal_year_start_month: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "start_utc": self.start_utc.isoformat(),
            "end_utc": self.end_utc.isoformat(),
            "timezone_name": self.timezone_name,
            "is_partial": self.is_partial,
            "fiscal_year_start_month": self.fiscal_year_start_month,
        }


@dataclass(frozen=True, slots=True)
class SourceVersionRecord:
    source_ref: str
    version: int
    sha256: str
    tenant_id: str
    period_label: str = ""
    is_valid: bool = True
    is_complete: bool = True
    replaces_version: int | None = None
    arrived_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class SourceRefreshEntry:
    source_ref: str
    status: SourceRefreshStatus
    previous_version: int | None
    new_version: int | None
    previous_sha256: str | None
    new_sha256: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class RefreshManifest:
    refresh_id: RefreshId
    tenant_id: str
    entries: tuple[SourceRefreshEntry, ...]
    reason: str
    affected_recurring_ids: tuple[str, ...]
    detected_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class ImpactAssessmentResult:
    trigger_kind: str
    trigger_ref: str
    affected_recurring_ids: tuple[str, ...]
    requires_explicit_update: tuple[str, ...]
    reasons: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class OperatorActionRecord:
    timestamp: datetime
    actor: str
    action: str
    reason: str
    recurring_id: str
    execution_id: str | None = None


@dataclass(frozen=True, slots=True)
class RecurringExecutionRecord:
    execution_id: RecurringExecutionId
    occurrence_id: str
    recurring_id: RecurringDefinitionId
    recurring_version: int
    tenant_id: str
    customer_ref: str
    trigger_kind: RunTriggerKind
    run_label: ReportRunLabel
    scheduled_for_utc: datetime
    resolved_period: ResolvedPeriodWindow
    status: RecurringExecutionStatus
    source_versions: Mapping[str, tuple[int, str]] = field(default_factory=dict)
    completed_stages: tuple[str, ...] = ()
    stage_durations_ms: Mapping[str, float] = field(default_factory=dict)
    calculation_refs: tuple[str, ...] = ()
    report_id: str | None = None
    dashboard_package_id: str | None = None
    retry_count: int = 0
    failure_code: str | None = None
    failure_message: str | None = None
    retryable: bool = False
    parent_execution_id: str | None = None
    operator_actions: tuple[OperatorActionRecord, ...] = ()
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "execution_id": self.execution_id.value,
            "occurrence_id": self.occurrence_id,
            "recurring_id": self.recurring_id.value,
            "recurring_version": self.recurring_version,
            "tenant_id": self.tenant_id,
            "customer_ref": self.customer_ref,
            "trigger_kind": self.trigger_kind.value,
            "run_label": self.run_label.value,
            "scheduled_for_utc": self.scheduled_for_utc.isoformat(),
            "resolved_period": self.resolved_period.to_dict(),
            "status": self.status.value,
            "source_versions": {k: list(v) for k, v in sorted(self.source_versions.items())},
            "completed_stages": list(self.completed_stages),
            "stage_durations_ms": {
                k: round(v, 3) for k, v in sorted(self.stage_durations_ms.items())
            },
            "calculation_refs": list(self.calculation_refs),
            "report_id": self.report_id,
            "dashboard_package_id": self.dashboard_package_id,
            "retry_count": self.retry_count,
            "failure_code": self.failure_code,
            "failure_message": self.failure_message,
            "retryable": self.retryable,
            "parent_execution_id": self.parent_execution_id,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }
