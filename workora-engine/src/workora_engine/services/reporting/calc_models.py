"""Immutable domain models for RBI-5 Business Calculations & Analytical Processing Engine."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.services.reporting.metric_models import (
    MetricFilterGroup,
    MetricId,
)
from workora_engine.services.reporting.modelling_models import (
    AnalyticalDatasetId,
    ModelId,
)

_REQ_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rcalc_[0-9a-f]{32}$")
_PLAN_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rplan_[0-9a-f]{32}$")
_RES_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rres_[0-9a-f]{32}$")


def _req_id(val: str, pat: re.Pattern[str], label: str) -> str:
    if not isinstance(val, str) or not pat.fullmatch(val):
        raise ProcessingError(f"Invalid {label} format.", code=ErrorCode.CONFIGURATION_ERROR)
    return val


@dataclass(frozen=True, slots=True)
class CalculationRequestId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _REQ_ID_RE, "CalculationRequestId")

    @classmethod
    def generate(cls) -> CalculationRequestId:
        return cls(f"rcalc_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class CalculationPlanId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _PLAN_ID_RE, "CalculationPlanId")

    @classmethod
    def generate(cls) -> CalculationPlanId:
        return cls(f"rplan_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class CalculationResultId:
    value: str

    def __post_init__(self) -> None:
        _req_id(self.value, _RES_ID_RE, "CalculationResultId")

    @classmethod
    def generate(cls) -> CalculationResultId:
        return cls(f"rres_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


class CalculationResultStatus(StrEnum):
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_WARNINGS = "COMPLETED_WITH_WARNINGS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    PARTIALLY_COMPLETED = "PARTIALLY_COMPLETED"


class ValueStatus(StrEnum):
    VALID = "VALID"
    ACTUAL_ZERO = "ACTUAL_ZERO"
    NULL_MISSING = "NULL_MISSING"
    INVALID_VALUE = "INVALID_VALUE"
    UNDEFINED_ZERO_DENOM = "UNDEFINED_ZERO_DENOM"
    SIGN_CHANGE_BASE = "SIGN_CHANGE_BASE"
    MISSING_PERIOD = "MISSING_PERIOD"
    PARTIAL_PERIOD = "PARTIAL_PERIOD"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class TimeBucketGranularity(StrEnum):
    DAY = "DAY"
    WEEK = "WEEK"
    MONTH = "MONTH"
    QUARTER = "QUARTER"
    YEAR = "YEAR"
    FISCAL_YEAR = "FISCAL_YEAR"


@dataclass(frozen=True, slots=True)
class CalculationConfig:
    max_groups: int = 50_000
    max_output_cells: int = 100_000
    timeout_seconds: int = 300
    enable_cache: bool = True
    verify_grouped_reconciliation: bool = True
    reconciliation_tolerance: Decimal = Decimal("0.0001")

    def __post_init__(self) -> None:
        if self.max_groups <= 0 or self.max_output_cells <= 0 or self.timeout_seconds <= 0:
            raise ProcessingError(
                "CalculationConfig limits must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def fingerprint(self) -> str:
        return canonical_sha256(
            {
                "max_groups": self.max_groups,
                "max_output_cells": self.max_output_cells,
                "timeout_seconds": self.timeout_seconds,
                "verify_grouped_reconciliation": self.verify_grouped_reconciliation,
                "reconciliation_tolerance": str(self.reconciliation_tolerance),
            }
        )


@dataclass(frozen=True, slots=True)
class PeriodWindow:
    label: str
    start_date: date
    end_date: date
    is_partial: bool = False

    def __post_init__(self) -> None:
        if self.end_date < self.start_date:
            raise ProcessingError(
                "PeriodWindow.end_date must be >= start_date.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "is_partial": self.is_partial,
        }


@dataclass(frozen=True, slots=True)
class CalculationRequest:
    request_id: CalculationRequestId
    metric_id: MetricId
    metric_version: str
    tenant_id: str | None = None
    model_id: ModelId | None = None
    model_version: str | None = None
    dataset_refs: tuple[AnalyticalDatasetId, ...] = ()
    reporting_period: PeriodWindow | None = None
    comparison_period: PeriodWindow | None = None
    dimensions: tuple[str, ...] = ()
    extra_filters: MetricFilterGroup | None = None
    config: CalculationConfig = field(default_factory=CalculationConfig)
    currency_column: str | None = None
    reporting_currency: str | None = None
    fx_rates: Mapping[tuple[str, str], Decimal] = field(default_factory=dict)
    timezone_name: str = "UTC"
    execution_id: ExecutionId = field(default_factory=ExecutionId.generate)
    job_id: JobId = field(default_factory=JobId.generate)
    requested_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True, slots=True)
class CalculationPlan:
    plan_id: CalculationPlanId
    request_id: CalculationRequestId
    metric_id: MetricId
    metric_name: str
    metric_version: str
    execution_order: tuple[str, ...]  # topological order of name@version
    required_fields: tuple[str, ...]
    required_datasets: tuple[str, ...]
    required_joins: tuple[str, ...]
    dimensions: tuple[str, ...]
    estimated_dependency_count: int
    warnings: tuple[str, ...]
    plan_fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id.value,
            "request_id": self.request_id.value,
            "metric_id": self.metric_id.value,
            "metric_name": self.metric_name,
            "metric_version": self.metric_version,
            "execution_order": list(self.execution_order),
            "required_fields": list(self.required_fields),
            "required_datasets": list(self.required_datasets),
            "required_joins": list(self.required_joins),
            "dimensions": list(self.dimensions),
            "estimated_dependency_count": self.estimated_dependency_count,
            "warnings": list(self.warnings),
            "plan_fingerprint": self.plan_fingerprint,
        }


@dataclass(frozen=True, slots=True)
class CalculatedValueCell:
    group_key: dict[str, str]
    raw_value: Decimal | None
    formatted_value: str | None
    currency: str | None
    status: ValueStatus
    source_row_count: int
    excluded_row_count: int
    invalid_value_count: int
    null_value_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_key": dict(self.group_key),
            "raw_value": str(self.raw_value) if self.raw_value is not None else None,
            "formatted_value": self.formatted_value,
            "currency": self.currency,
            "status": self.status.value,
            "source_row_count": self.source_row_count,
            "excluded_row_count": self.excluded_row_count,
            "invalid_value_count": self.invalid_value_count,
            "null_value_count": self.null_value_count,
        }


@dataclass(frozen=True, slots=True)
class PeriodComparisonResult:
    label: str
    current_value: Decimal | None
    comparison_value: Decimal | None
    absolute_change: Decimal | None
    percentage_change: Decimal | None
    status: ValueStatus
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "current_value": str(self.current_value) if self.current_value is not None else None,
            "comparison_value": (
                str(self.comparison_value) if self.comparison_value is not None else None
            ),
            "absolute_change": (
                str(self.absolute_change) if self.absolute_change is not None else None
            ),
            "percentage_change": (
                str(self.percentage_change) if self.percentage_change is not None else None
            ),
            "status": self.status.value,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class CalculationLineage:
    source_versions: tuple[tuple[str, int, str], ...]
    model_id: str | None
    model_version: str | None
    metric_id: str
    metric_version: str
    formula_version: str
    plan_fingerprint: str
    config_fingerprint: str
    timezone_name: str
    reporting_currency: str | None
    engine_version: str = "rbi5-1.0.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_versions": [
                {"source_id": s, "version": v, "sha256": h} for s, v, h in self.source_versions
            ],
            "model_id": self.model_id,
            "model_version": self.model_version,
            "metric_id": self.metric_id,
            "metric_version": self.metric_version,
            "formula_version": self.formula_version,
            "plan_fingerprint": self.plan_fingerprint,
            "config_fingerprint": self.config_fingerprint,
            "timezone_name": self.timezone_name,
            "reporting_currency": self.reporting_currency,
            "engine_version": self.engine_version,
        }


@dataclass(frozen=True, slots=True)
class CalculationResult:
    result_id: CalculationResultId
    request_id: CalculationRequestId
    execution_id: ExecutionId
    metric_id: MetricId
    metric_name: str
    metric_version: str
    status: CalculationResultStatus
    cells: tuple[CalculatedValueCell, ...]
    overall_value: Decimal | None
    overall_formatted: str | None
    currency: str | None
    precision_scale: int
    dimensions: tuple[str, ...]
    reporting_period: PeriodWindow | None
    comparison_period: PeriodWindow | None
    comparison: PeriodComparisonResult | None
    reconciliation_passed: bool | None
    reconciliation_note: str
    warnings: tuple[str, ...]
    exceptions: tuple[str, ...]
    rows_input: int
    rows_after_filter: int
    lineage: CalculationLineage
    cache_hit: bool = False
    duration_ms: int = 0
    created_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "result_id": self.result_id.value,
            "request_id": self.request_id.value,
            "execution_id": self.execution_id.value,
            "metric_id": self.metric_id.value,
            "metric_name": self.metric_name,
            "metric_version": self.metric_version,
            "status": self.status.value,
            "cells": [c.to_dict() for c in self.cells],
            "overall_value": str(self.overall_value) if self.overall_value is not None else None,
            "overall_formatted": self.overall_formatted,
            "currency": self.currency,
            "precision_scale": self.precision_scale,
            "dimensions": list(self.dimensions),
            "reporting_period": self.reporting_period.to_dict() if self.reporting_period else None,
            "comparison_period": (
                self.comparison_period.to_dict() if self.comparison_period else None
            ),
            "comparison": self.comparison.to_dict() if self.comparison else None,
            "reconciliation_passed": self.reconciliation_passed,
            "reconciliation_note": self.reconciliation_note,
            "warnings": list(self.warnings),
            "exceptions": list(self.exceptions),
            "rows_input": self.rows_input,
            "rows_after_filter": self.rows_after_filter,
            "lineage": self.lineage.to_dict(),
            "cache_hit": self.cache_hit,
            "duration_ms": self.duration_ms,
            "created_at": self.created_at.isoformat(),
        }
