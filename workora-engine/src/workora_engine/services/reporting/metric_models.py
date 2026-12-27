"""Immutable domain models for RBI-4 Metric & KPI Definition Engine."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.core.status import ExceptionSeverity
from workora_engine.schema.models import InferredDataType
from workora_engine.services.data_processing.models import RoundingMode
from workora_engine.services.reporting.modelling_models import (
    AdditivityClass,
    AnalyticalDatasetId,
    ModelId,
    RelationshipCardinality,
)

_METRIC_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rmet_[0-9a-f]{32}$")
_SEMVER_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_CURRENCY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True, slots=True)
class MetricId:
    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not _METRIC_ID_RE.fullmatch(self.value):
            raise ProcessingError(
                "Invalid MetricId format.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    @classmethod
    def generate(cls) -> MetricId:
        return cls(f"rmet_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


class MetricCategory(StrEnum):
    FINANCIAL = "FINANCIAL"
    SALES = "SALES"
    CUSTOMER = "CUSTOMER"
    OPERATIONAL = "OPERATIONAL"
    WORKFORCE = "WORKFORCE"
    INVENTORY = "INVENTORY"
    PROCUREMENT = "PROCUREMENT"
    MANAGEMENT = "MANAGEMENT"
    CUSTOM = "CUSTOM"


class MetricScope(StrEnum):
    GLOBAL = "GLOBAL"
    TENANT = "TENANT"


class MetricStatus(StrEnum):
    DRAFT = "DRAFT"
    VALIDATING = "VALIDATING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    DEPRECATED = "DEPRECATED"
    ARCHIVED = "ARCHIVED"


class AggregationMethod(StrEnum):
    SUM = "SUM"
    COUNT = "COUNT"
    COUNT_DISTINCT = "COUNT_DISTINCT"
    MIN = "MIN"
    MAX = "MAX"
    AVERAGE = "AVERAGE"
    RATIO = "RATIO"
    DERIVED_METRIC = "DERIVED_METRIC"


class NullHandlingPolicy(StrEnum):
    EXCLUDE = "EXCLUDE"
    TREAT_AS_ZERO = "TREAT_AS_ZERO"
    ERROR = "ERROR"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    PROPAGATE_NULL = "PROPAGATE_NULL"


class ZeroDenominatorPolicy(StrEnum):
    PROPAGATE_NULL = "PROPAGATE_NULL"
    TREAT_AS_ZERO = "TREAT_AS_ZERO"
    ERROR = "ERROR"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class CurrencyPolicyMode(StrEnum):
    UNITLESS = "UNITLESS"
    SOURCE_CURRENCY = "SOURCE_CURRENCY"
    SINGLE_CURRENCY_ASSERTED = "SINGLE_CURRENCY_ASSERTED"
    PER_CURRENCY_GROUP = "PER_CURRENCY_GROUP"
    CONVERT_VIA_FX_SOURCE = "CONVERT_VIA_FX_SOURCE"


class TaxTreatment(StrEnum):
    NOT_APPLICABLE = "NOT_APPLICABLE"
    TAX_EXCLUSIVE = "TAX_EXCLUSIVE"
    TAX_INCLUSIVE = "TAX_INCLUSIVE"


class SignConvention(StrEnum):
    STANDARD = "STANDARD"
    EXPENSE_POSITIVE = "EXPENSE_POSITIVE"
    CREDIT_NEGATIVE = "CREDIT_NEGATIVE"
    HIGHER_IS_BETTER = "HIGHER_IS_BETTER"
    LOWER_IS_BETTER = "LOWER_IS_BETTER"


class TimePeriodKind(StrEnum):
    ALL_TIME = "ALL_TIME"
    CALENDAR_MONTH = "CALENDAR_MONTH"
    CALENDAR_QUARTER = "CALENDAR_QUARTER"
    CALENDAR_YEAR = "CALENDAR_YEAR"
    FINANCIAL_MONTH = "FINANCIAL_MONTH"
    FINANCIAL_QUARTER = "FINANCIAL_QUARTER"
    FINANCIAL_YEAR = "FINANCIAL_YEAR"
    ROLLING_30_DAYS = "ROLLING_30_DAYS"
    ROLLING_90_DAYS = "ROLLING_90_DAYS"
    YTD = "YTD"
    QTD = "QTD"
    MTD = "MTD"
    PREVIOUS_PERIOD = "PREVIOUS_PERIOD"
    SAME_PERIOD_PREVIOUS_YEAR = "SAME_PERIOD_PREVIOUS_YEAR"


class BoundaryRule(StrEnum):
    INCLUSIVE_INCLUSIVE = "INCLUSIVE_INCLUSIVE"
    INCLUSIVE_EXCLUSIVE = "INCLUSIVE_EXCLUSIVE"


class IncompletePeriodPolicy(StrEnum):
    FLAG_PARTIAL = "FLAG_PARTIAL"
    EXCLUDE_PARTIAL = "EXCLUDE_PARTIAL"
    ALLOW_PROVISIONAL = "ALLOW_PROVISIONAL"
    ERROR = "ERROR"


class MetricValidationOutcome(StrEnum):
    VALID = "VALID"
    WARNING = "WARNING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    INVALID = "INVALID"


class FilterOperator(StrEnum):
    EQUAL = "EQUAL"
    NOT_EQUAL = "NOT_EQUAL"
    GREATER_THAN = "GREATER_THAN"
    LESS_THAN = "LESS_THAN"
    GREATER_OR_EQUAL = "GREATER_OR_EQUAL"
    LESS_OR_EQUAL = "LESS_OR_EQUAL"
    IN = "IN"
    NOT_IN = "NOT_IN"
    IS_NULL = "IS_NULL"
    IS_NOT_NULL = "IS_NOT_NULL"


class LogicalCombinator(StrEnum):
    AND = "AND"
    OR = "OR"
    NOT = "NOT"


@dataclass(frozen=True, slots=True)
class FormulaComplexityLimits:
    max_formula_length: int = 2048
    max_ast_depth: int = 16
    max_operators: int = 64
    max_filter_depth: int = 6
    max_dependency_depth: int = 12
    max_metric_references: int = 16


@dataclass(frozen=True, slots=True)
class MetricInputBinding:
    dataset_name: str
    field_name: str
    analytical_dataset_id: AnalyticalDatasetId | None = None
    expected_type: InferredDataType | None = None
    role: str = "MEASURE"  # MEASURE / IDENTIFIER / FILTER / DATE / CURRENCY / WEIGHT

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_name": self.dataset_name,
            "field_name": self.field_name,
            "analytical_dataset_id": (
                self.analytical_dataset_id.value if self.analytical_dataset_id else None
            ),
            "expected_type": self.expected_type.value if self.expected_type else None,
            "role": self.role,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MetricInputBinding:
        ad_id = raw.get("analytical_dataset_id")
        et = raw.get("expected_type")
        return cls(
            dataset_name=str(raw["dataset_name"]),
            field_name=str(raw["field_name"]),
            analytical_dataset_id=AnalyticalDatasetId(str(ad_id)) if ad_id else None,
            expected_type=InferredDataType(str(et)) if et else None,
            role=str(raw.get("role", "MEASURE")),
        )


@dataclass(frozen=True, slots=True)
class MetricFilterCondition:
    field_name: str
    operator: FilterOperator
    value: Any = None
    dataset_name: str | None = None
    expected_type: InferredDataType | None = None
    null_policy: NullHandlingPolicy = NullHandlingPolicy.EXCLUDE

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "condition",
            "field_name": self.field_name,
            "operator": self.operator.value,
            "value": self.value,
            "dataset_name": self.dataset_name,
            "expected_type": self.expected_type.value if self.expected_type else None,
            "null_policy": self.null_policy.value,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MetricFilterCondition:
        et = raw.get("expected_type")
        return cls(
            field_name=str(raw["field_name"]),
            operator=FilterOperator(str(raw["operator"])),
            value=raw.get("value"),
            dataset_name=str(raw["dataset_name"]) if raw.get("dataset_name") else None,
            expected_type=InferredDataType(str(et)) if et else None,
            null_policy=NullHandlingPolicy(
                str(raw.get("null_policy", NullHandlingPolicy.EXCLUDE.value))
            ),
        )


@dataclass(frozen=True, slots=True)
class MetricFilterGroup:
    combinator: LogicalCombinator
    items: tuple[MetricFilterCondition | MetricFilterGroup, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "group",
            "combinator": self.combinator.value,
            "items": [i.to_dict() for i in self.items],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MetricFilterGroup:
        parsed_items: list[MetricFilterCondition | MetricFilterGroup] = []
        for item in raw.get("items", ()):
            if not isinstance(item, Mapping):
                raise DataError(
                    "Invalid filter item.", code=ErrorCode.METRIC_FORMULA_INVALID
                )
            if item.get("kind") == "group":
                parsed_items.append(MetricFilterGroup.from_dict(item))
            else:
                parsed_items.append(MetricFilterCondition.from_dict(item))
        return cls(
            combinator=LogicalCombinator(str(raw["combinator"])),
            items=tuple(parsed_items),
        )


@dataclass(frozen=True, slots=True)
class MetricTimeSemantics:
    period_kind: TimePeriodKind = TimePeriodKind.ALL_TIME
    date_field: str | None = None
    timezone_name: str = "UTC"
    fiscal_year_start_month: int = 1
    boundary_rule: BoundaryRule = BoundaryRule.INCLUSIVE_INCLUSIVE
    incomplete_period_policy: IncompletePeriodPolicy = IncompletePeriodPolicy.FLAG_PARTIAL

    def __post_init__(self) -> None:
        if not (1 <= self.fiscal_year_start_month <= 12):
            raise ProcessingError(
                "fiscal_year_start_month must be in 1..12.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "period_kind": self.period_kind.value,
            "date_field": self.date_field,
            "timezone_name": self.timezone_name,
            "fiscal_year_start_month": self.fiscal_year_start_month,
            "boundary_rule": self.boundary_rule.value,
            "incomplete_period_policy": self.incomplete_period_policy.value,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MetricTimeSemantics:
        return cls(
            period_kind=TimePeriodKind(str(raw.get("period_kind", TimePeriodKind.ALL_TIME.value))),
            date_field=str(raw["date_field"]) if raw.get("date_field") else None,
            timezone_name=str(raw.get("timezone_name", "UTC")),
            fiscal_year_start_month=int(raw.get("fiscal_year_start_month", 1)),
            boundary_rule=BoundaryRule(
                str(raw.get("boundary_rule", BoundaryRule.INCLUSIVE_INCLUSIVE.value))
            ),
            incomplete_period_policy=IncompletePeriodPolicy(
                str(
                    raw.get(
                        "incomplete_period_policy", IncompletePeriodPolicy.FLAG_PARTIAL.value
                    )
                )
            ),
        )


@dataclass(frozen=True, slots=True)
class MetricCurrencySemantics:
    mode: CurrencyPolicyMode = CurrencyPolicyMode.UNITLESS
    source_currency: str | None = None
    reporting_currency: str | None = None
    fx_source_ref: str | None = None
    conversion_policy: str | None = None
    tax_treatment: TaxTreatment = TaxTreatment.NOT_APPLICABLE
    sign_convention: SignConvention = SignConvention.STANDARD
    includes_refunds: bool | None = None
    includes_discounts: bool | None = None
    includes_shipping: bool | None = None

    def __post_init__(self) -> None:
        for attr, val in (
            ("source_currency", self.source_currency),
            ("reporting_currency", self.reporting_currency),
        ):
            if val is not None and not _CURRENCY_RE.fullmatch(val):
                raise ProcessingError(
                    f"{attr} must be a 3-letter uppercase ISO-4217 code.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "source_currency": self.source_currency,
            "reporting_currency": self.reporting_currency,
            "fx_source_ref": self.fx_source_ref,
            "conversion_policy": self.conversion_policy,
            "tax_treatment": self.tax_treatment.value,
            "sign_convention": self.sign_convention.value,
            "includes_refunds": self.includes_refunds,
            "includes_discounts": self.includes_discounts,
            "includes_shipping": self.includes_shipping,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MetricCurrencySemantics:
        return cls(
            mode=CurrencyPolicyMode(str(raw.get("mode", CurrencyPolicyMode.UNITLESS.value))),
            source_currency=str(raw["source_currency"]) if raw.get("source_currency") else None,
            reporting_currency=(
                str(raw["reporting_currency"]) if raw.get("reporting_currency") else None
            ),
            fx_source_ref=str(raw["fx_source_ref"]) if raw.get("fx_source_ref") else None,
            conversion_policy=(
                str(raw["conversion_policy"]) if raw.get("conversion_policy") else None
            ),
            tax_treatment=TaxTreatment(
                str(raw.get("tax_treatment", TaxTreatment.NOT_APPLICABLE.value))
            ),
            sign_convention=SignConvention(
                str(raw.get("sign_convention", SignConvention.STANDARD.value))
            ),
            includes_refunds=raw.get("includes_refunds"),
            includes_discounts=raw.get("includes_discounts"),
            includes_shipping=raw.get("includes_shipping"),
        )


@dataclass(frozen=True, slots=True)
class MetricPrecisionConfig:
    intermediate_precision: int = 28
    presentation_scale: int = 2
    rounding_mode: RoundingMode = RoundingMode.HALF_UP
    is_percentage: bool = False
    unit_label: str = ""

    def __post_init__(self) -> None:
        if self.intermediate_precision < 6 or self.intermediate_precision > 60:
            raise ProcessingError(
                "intermediate_precision must be in 6..60.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.presentation_scale < 0 or self.presentation_scale > 12:
            raise ProcessingError(
                "presentation_scale must be in 0..12.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "intermediate_precision": self.intermediate_precision,
            "presentation_scale": self.presentation_scale,
            "rounding_mode": self.rounding_mode.value,
            "is_percentage": self.is_percentage,
            "unit_label": self.unit_label,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MetricPrecisionConfig:
        return cls(
            intermediate_precision=int(raw.get("intermediate_precision", 28)),
            presentation_scale=int(raw.get("presentation_scale", 2)),
            rounding_mode=RoundingMode(str(raw.get("rounding_mode", RoundingMode.HALF_UP.value))),
            is_percentage=bool(raw.get("is_percentage", False)),
            unit_label=str(raw.get("unit_label", "")),
        )


@dataclass(frozen=True, slots=True)
class MetricDependencyRef:
    metric_name: str
    version: str
    metric_id: MetricId | None = None

    def __post_init__(self) -> None:
        if not _SEMVER_RE.fullmatch(self.version):
            raise ProcessingError(
                "MetricDependencyRef.version must be SemVer (e.g., 1.0.0).",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "version": self.version,
            "metric_id": self.metric_id.value if self.metric_id else None,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MetricDependencyRef:
        mid = raw.get("metric_id")
        return cls(
            metric_name=str(raw["metric_name"]),
            version=str(raw["version"]),
            metric_id=MetricId(str(mid)) if mid else None,
        )


@dataclass(frozen=True, slots=True)
class MetricValidationIssue:
    severity: ExceptionSeverity
    error_code: ErrorCode | None
    field_or_component: str
    message: str
    blocking: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity.value,
            "error_code": self.error_code.value if self.error_code else None,
            "field_or_component": self.field_or_component,
            "message": self.message,
            "blocking": self.blocking,
        }


@dataclass(frozen=True, slots=True)
class MetricValidationReport:
    outcome: MetricValidationOutcome
    issues: tuple[MetricValidationIssue, ...]

    @property
    def is_approvable(self) -> bool:
        return not any(
            i.blocking or i.severity in {ExceptionSeverity.ERROR, ExceptionSeverity.CRITICAL}
            for i in self.issues
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "is_approvable": self.is_approvable,
            "issues": [i.to_dict() for i in self.issues],
        }


@dataclass(frozen=True, slots=True)
class MetricAuditEntry:
    timestamp: datetime
    action: str  # CREATED / APPROVED / REJECTED / DEPRECATED / ARCHIVED / IMPORTED / VERSIONED
    metric_id: str
    metric_name: str
    version: str
    actor: str
    tenant_id: str | None
    details: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp.isoformat(),
            "action": self.action,
            "metric_id": self.metric_id,
            "metric_name": self.metric_name,
            "version": self.version,
            "actor": self.actor,
            "tenant_id": self.tenant_id,
            "details": self.details,
        }


@dataclass(frozen=True, slots=True)
class MetricDefinition:
    """Complete versioned KPI/metric definition separated cleanly from RBI-5 execution."""

    metric_id: MetricId
    name: str
    display_name: str
    description: str
    business_definition: str
    category: MetricCategory
    formula_expression: str
    formula_version: str
    input_bindings: tuple[MetricInputBinding, ...]
    aggregation_method: AggregationMethod
    additivity: AdditivityClass
    calculation_grain: str
    dimensions: tuple[str, ...] = ()
    filters: MetricFilterGroup | None = None
    model_id: ModelId | None = None
    model_version: str | None = None
    time_semantics: MetricTimeSemantics = field(default_factory=MetricTimeSemantics)
    currency_semantics: MetricCurrencySemantics = field(default_factory=MetricCurrencySemantics)
    null_policy: NullHandlingPolicy = NullHandlingPolicy.PROPAGATE_NULL
    zero_denominator_policy: ZeroDenominatorPolicy = ZeroDenominatorPolicy.PROPAGATE_NULL
    precision: MetricPrecisionConfig = field(default_factory=MetricPrecisionConfig)
    dependencies: tuple[MetricDependencyRef, ...] = ()
    required_relationships: tuple[RelationshipCardinality, ...] = ()
    validation_rules: tuple[str, ...] = ()
    version: str = "1.0.0"
    status: MetricStatus = MetricStatus.DRAFT
    scope: MetricScope = MetricScope.GLOBAL
    tenant_id: str | None = None
    owner_role: str | None = None
    approved_by: str | None = None
    rejection_reason: str | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    parent_version: str | None = None
    is_illustrative_template: bool = False
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ProcessingError(
                "Metric name must not be empty.", code=ErrorCode.CONFIGURATION_ERROR
            )
        if not _SEMVER_RE.fullmatch(self.version):
            raise ProcessingError(
                f"Metric version must be SemVer, got {self.version!r}.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.scope is MetricScope.TENANT and not (self.tenant_id and self.tenant_id.strip()):
            raise ProcessingError(
                "TENANT-scoped metric requires tenant_id.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.scope is MetricScope.GLOBAL and self.tenant_id is not None:
            raise ProcessingError(
                "GLOBAL-scoped metric must not set tenant_id.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.effective_from and self.effective_to and self.effective_to < self.effective_from:
            raise ProcessingError(
                "effective_to must be >= effective_from.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def definition_fingerprint(self) -> str:
        return canonical_sha256(
            {
                "name": self.name,
                "version": self.version,
                "formula": self.formula_expression,
                "inputs": [b.to_dict() for b in self.input_bindings],
                "agg": self.aggregation_method.value,
                "grain": self.calculation_grain,
                "filters": self.filters.to_dict() if self.filters else None,
                "time": self.time_semantics.to_dict(),
                "currency": self.currency_semantics.to_dict(),
                "null": self.null_policy.value,
                "zero_denom": self.zero_denominator_policy.value,
                "precision": self.precision.to_dict(),
                "deps": [d.to_dict() for d in self.dependencies],
            }
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_id": self.metric_id.value,
            "name": self.name,
            "display_name": self.display_name,
            "description": self.description,
            "business_definition": self.business_definition,
            "category": self.category.value,
            "formula_expression": self.formula_expression,
            "formula_version": self.formula_version,
            "input_bindings": [b.to_dict() for b in self.input_bindings],
            "aggregation_method": self.aggregation_method.value,
            "additivity": self.additivity.value,
            "calculation_grain": self.calculation_grain,
            "dimensions": list(self.dimensions),
            "filters": self.filters.to_dict() if self.filters else None,
            "model_id": self.model_id.value if self.model_id else None,
            "model_version": self.model_version,
            "time_semantics": self.time_semantics.to_dict(),
            "currency_semantics": self.currency_semantics.to_dict(),
            "null_policy": self.null_policy.value,
            "zero_denominator_policy": self.zero_denominator_policy.value,
            "precision": self.precision.to_dict(),
            "dependencies": [d.to_dict() for d in self.dependencies],
            "required_relationships": [r.value for r in self.required_relationships],
            "validation_rules": list(self.validation_rules),
            "version": self.version,
            "status": self.status.value,
            "scope": self.scope.value,
            "tenant_id": self.tenant_id,
            "owner_role": self.owner_role,
            "approved_by": self.approved_by,
            "rejection_reason": self.rejection_reason,
            "effective_from": self.effective_from.isoformat() if self.effective_from else None,
            "effective_to": self.effective_to.isoformat() if self.effective_to else None,
            "parent_version": self.parent_version,
            "is_illustrative_template": self.is_illustrative_template,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MetricDefinition:
        f_raw = raw.get("filters")
        mid = raw.get("model_id")
        ef = raw.get("effective_from")
        et = raw.get("effective_to")
        return cls(
            metric_id=MetricId(str(raw["metric_id"])),
            name=str(raw["name"]),
            display_name=str(raw["display_name"]),
            description=str(raw["description"]),
            business_definition=str(raw["business_definition"]),
            category=MetricCategory(str(raw["category"])),
            formula_expression=str(raw["formula_expression"]),
            formula_version=str(raw.get("formula_version", "1.0.0")),
            input_bindings=tuple(
                MetricInputBinding.from_dict(b) for b in raw.get("input_bindings", ())
            ),
            aggregation_method=AggregationMethod(str(raw["aggregation_method"])),
            additivity=AdditivityClass(str(raw["additivity"])),
            calculation_grain=str(raw["calculation_grain"]),
            dimensions=tuple(str(d) for d in raw.get("dimensions", ())),
            filters=MetricFilterGroup.from_dict(f_raw) if isinstance(f_raw, Mapping) else None,
            model_id=ModelId(str(mid)) if mid else None,
            model_version=str(raw["model_version"]) if raw.get("model_version") else None,
            time_semantics=MetricTimeSemantics.from_dict(raw.get("time_semantics", {})),
            currency_semantics=MetricCurrencySemantics.from_dict(
                raw.get("currency_semantics", {})
            ),
            null_policy=NullHandlingPolicy(
                str(raw.get("null_policy", NullHandlingPolicy.PROPAGATE_NULL.value))
            ),
            zero_denominator_policy=ZeroDenominatorPolicy(
                str(
                    raw.get(
                        "zero_denominator_policy", ZeroDenominatorPolicy.PROPAGATE_NULL.value
                    )
                )
            ),
            precision=MetricPrecisionConfig.from_dict(raw.get("precision", {})),
            dependencies=tuple(
                MetricDependencyRef.from_dict(d) for d in raw.get("dependencies", ())
            ),
            required_relationships=tuple(
                RelationshipCardinality(str(r)) for r in raw.get("required_relationships", ())
            ),
            validation_rules=tuple(str(v) for v in raw.get("validation_rules", ())),
            version=str(raw.get("version", "1.0.0")),
            status=MetricStatus(str(raw.get("status", MetricStatus.DRAFT.value))),
            scope=MetricScope(str(raw.get("scope", MetricScope.GLOBAL.value))),
            tenant_id=str(raw["tenant_id"]) if raw.get("tenant_id") else None,
            owner_role=str(raw["owner_role"]) if raw.get("owner_role") else None,
            approved_by=str(raw["approved_by"]) if raw.get("approved_by") else None,
            rejection_reason=(
                str(raw["rejection_reason"]) if raw.get("rejection_reason") else None
            ),
            effective_from=date.fromisoformat(str(ef)) if ef else None,
            effective_to=date.fromisoformat(str(et)) if et else None,
            parent_version=str(raw["parent_version"]) if raw.get("parent_version") else None,
            is_illustrative_template=bool(raw.get("is_illustrative_template", False)),
            created_at=datetime.fromisoformat(str(raw["created_at"])),
            updated_at=datetime.fromisoformat(str(raw["updated_at"])),
        )
