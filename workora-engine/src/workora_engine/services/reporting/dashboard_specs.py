"""Visualisation spec validation, safe filters, RBI-3 drill-downs & time-series prep (RBI-9)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError, SecurityError
from workora_engine.core.status import ExceptionSeverity
from workora_engine.services.reporting.calc_models import TimeBucketGranularity
from workora_engine.services.reporting.dashboard_models import (
    DashboardDataset,
    DashboardDatasetId,
    DashboardFilterDefinition,
    DashboardFilterOperator,
    DashboardValidationIssue,
    DrillDownDefinition,
    VisualisationComponentSpec,
    VisualisationType,
)
from workora_engine.services.reporting.date_and_hierarchies import resolve_reporting_date
from workora_engine.services.reporting.modelling_models import (
    AnalyticalModelVersion,
    ApprovalStatus,
    RelationshipCardinality,
)
from workora_engine.services.reporting.time_and_analytics import bucket_date_key

_ALLOWED_OPS_BY_TYPE: Final[dict[str, frozenset[DashboardFilterOperator]]] = {
    "TEXT": frozenset(
        {
            DashboardFilterOperator.EQUALS,
            DashboardFilterOperator.NOT_EQUALS,
            DashboardFilterOperator.IN,
            DashboardFilterOperator.NOT_IN,
            DashboardFilterOperator.CONTAINS,
            DashboardFilterOperator.IS_NULL,
            DashboardFilterOperator.IS_NOT_NULL,
        }
    ),
    "IDENTIFIER": frozenset(
        {
            DashboardFilterOperator.EQUALS,
            DashboardFilterOperator.NOT_EQUALS,
            DashboardFilterOperator.IN,
            DashboardFilterOperator.NOT_IN,
            DashboardFilterOperator.IS_NULL,
            DashboardFilterOperator.IS_NOT_NULL,
        }
    ),
    "INTEGER": frozenset(
        {
            DashboardFilterOperator.EQUALS,
            DashboardFilterOperator.NOT_EQUALS,
            DashboardFilterOperator.IN,
            DashboardFilterOperator.NOT_IN,
            DashboardFilterOperator.GREATER_THAN,
            DashboardFilterOperator.LESS_THAN,
            DashboardFilterOperator.BETWEEN,
            DashboardFilterOperator.IS_NULL,
            DashboardFilterOperator.IS_NOT_NULL,
        }
    ),
    "DECIMAL": frozenset(
        {
            DashboardFilterOperator.EQUALS,
            DashboardFilterOperator.NOT_EQUALS,
            DashboardFilterOperator.GREATER_THAN,
            DashboardFilterOperator.LESS_THAN,
            DashboardFilterOperator.BETWEEN,
            DashboardFilterOperator.IS_NULL,
            DashboardFilterOperator.IS_NOT_NULL,
        }
    ),
    "DATE": frozenset(
        {
            DashboardFilterOperator.EQUALS,
            DashboardFilterOperator.NOT_EQUALS,
            DashboardFilterOperator.IN,
            DashboardFilterOperator.GREATER_THAN,
            DashboardFilterOperator.LESS_THAN,
            DashboardFilterOperator.BETWEEN,
            DashboardFilterOperator.IS_NULL,
            DashboardFilterOperator.IS_NOT_NULL,
        }
    ),
    "BOOL": frozenset(
        {
            DashboardFilterOperator.EQUALS,
            DashboardFilterOperator.NOT_EQUALS,
            DashboardFilterOperator.IS_NULL,
            DashboardFilterOperator.IS_NOT_NULL,
        }
    ),
}


def validate_visualisation_spec(
    spec: VisualisationComponentSpec,
    datasets: Mapping[str, DashboardDataset],
) -> tuple[list[DashboardValidationIssue], VisualisationType | None]:
    """Validate visual spec against prepared dataset schema; emits safe fallback type if needed."""
    issues: list[DashboardValidationIssue] = []
    ds = datasets.get(spec.source_dataset_id)
    if ds is None:
        issues.append(
            DashboardValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.SOURCE_NOT_FOUND,
                component=spec.component_id,
                message=f"Source dataset '{spec.source_dataset_id}' not available.",
                blocking=True,
            )
        )
        return issues, spec.fallback_type

    available_fields = set(ds.field_types.keys()) | set(ds.dimensions) | set(ds.measures)
    for attr_name, field_ref in (
        ("x_axis_field", spec.x_axis_field),
        ("y_axis_measure", spec.y_axis_measure),
        ("series_field", spec.series_field),
        ("category_field", spec.category_field),
        ("sort_field", spec.sort_field),
    ):
        if field_ref is not None and field_ref not in available_fields:
            issues.append(
                DashboardValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.MISSING_REQUIRED_COLUMNS,
                    component=spec.component_id,
                    message=f"Field '{field_ref}' ({attr_name}) missing in '{ds.logical_name}'.",
                    blocking=True,
                )
            )

    vt = spec.component_type
    fallback: VisualisationType | None = None
    if vt in {VisualisationType.LINE_CHART, VisualisationType.AREA_CHART}:
        if not spec.x_axis_field or not spec.y_axis_measure:
            issues.append(
                DashboardValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.CONFIGURATION_ERROR,
                    component=spec.component_id,
                    message=f"{vt.value} requires both x_axis_field and y_axis_measure.",
                    blocking=True,
                )
            )
            fallback = VisualisationType.TABLE
    elif vt is VisualisationType.SCATTER_PLOT:
        if not spec.x_axis_field or not spec.y_axis_measure:
            issues.append(
                DashboardValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.CONFIGURATION_ERROR,
                    component=spec.component_id,
                    message="SCATTER_PLOT requires numeric x_axis_field and y_axis_measure.",
                    blocking=True,
                )
            )
            fallback = VisualisationType.TABLE
    elif vt in {VisualisationType.PIE_CHART, VisualisationType.DONUT_CHART}:
        if not spec.category_field or not spec.y_axis_measure:
            issues.append(
                DashboardValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.CONFIGURATION_ERROR,
                    component=spec.component_id,
                    message=f"{vt.value} requires category_field and y_axis_measure.",
                    blocking=True,
                )
            )
            fallback = VisualisationType.BAR_CHART
        elif ds.rows and spec.y_axis_measure in available_fields:
            has_neg = False
            for r in ds.rows:
                raw = r.get(spec.y_axis_measure)
                if raw is None:
                    continue
                try:
                    if Decimal(str(raw)) < 0:
                        has_neg = True
                        break
                except InvalidOperation:
                    pass
            if has_neg:
                issues.append(
                    DashboardValidationIssue(
                        severity=ExceptionSeverity.WARNING,
                        code=None,
                        component=spec.component_id,
                        message=(
                            f"{vt.value} unsuitable for negative values; "
                            "falling back to BAR_CHART."
                        ),
                        blocking=False,
                    )
                )
                fallback = VisualisationType.BAR_CHART
            elif len(ds.rows) > 12:
                issues.append(
                    DashboardValidationIssue(
                        severity=ExceptionSeverity.WARNING,
                        code=None,
                        component=spec.component_id,
                        message=(
                            f"{vt.value} has >12 categories ({len(ds.rows)}); "
                            "falling back to BAR_CHART."
                        ),
                        blocking=False,
                    )
                )
                fallback = VisualisationType.BAR_CHART

    if ds.row_count == 0 and fallback is None:
        issues.append(
            DashboardValidationIssue(
                severity=ExceptionSeverity.INFO,
                code=None,
                component=spec.component_id,
                message=f"Dataset '{ds.logical_name}' is empty; display empty_state_message.",
                blocking=False,
            )
        )
    return issues, fallback


def validate_filter_condition(
    fdef: DashboardFilterDefinition,
    operator: DashboardFilterOperator,
    value: Any,
    *,
    allowed_access_tags: Sequence[str] = (),
) -> None:
    """Validate filter operator against field data type & tenant access tags (no SQL/eval)."""
    if fdef.restricted_access_tag and fdef.restricted_access_tag not in allowed_access_tags:
        raise SecurityError(
            f"Access denied for restricted filter '{fdef.filter_id}'.",
            code=ErrorCode.ACCESS_VIOLATION,
        )
    if operator not in fdef.allowed_operators:
        raise ProcessingError(
            f"Operator '{operator.value}' not permitted for filter '{fdef.filter_id}'.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    type_ops = _ALLOWED_OPS_BY_TYPE.get(fdef.data_type.upper(), frozenset())
    if operator not in type_ops:
        raise ProcessingError(
            f"Operator '{operator.value}' incompatible with type '{fdef.data_type}'.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if operator is DashboardFilterOperator.BETWEEN:
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ProcessingError(
                "BETWEEN operator requires a 2-element (low, high) sequence.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
    if operator in {DashboardFilterOperator.IN, DashboardFilterOperator.NOT_IN}:
        if not isinstance(value, (list, tuple, set, frozenset)):
            raise ProcessingError(
                f"{operator.value} operator requires a sequence of values.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
    if fdef.available_values and operator in {
        DashboardFilterOperator.EQUALS,
        DashboardFilterOperator.NOT_EQUALS,
    }:
        if str(value) not in fdef.available_values:
            raise DataError(
                f"Value {value!r} not in allowed values for filter '{fdef.filter_id}'.",
                code=ErrorCode.INVALID_IDENTIFIER,
            )


def apply_dashboard_filters(
    rows: Sequence[Mapping[str, Any]],
    filters: Sequence[tuple[DashboardFilterDefinition, DashboardFilterOperator, Any]],
    *,
    allowed_access_tags: Sequence[str] = (),
) -> tuple[Mapping[str, Any], ...]:
    """Safely evaluate validated declarative filters over rows (zero SQL / eval)."""
    for fdef, op, val in filters:
        validate_filter_condition(fdef, op, val, allowed_access_tags=allowed_access_tags)

    def _matches(
        row: Mapping[str, Any],
        fdef: DashboardFilterDefinition,
        op: DashboardFilterOperator,
        val: Any,
    ) -> bool:
        raw = row.get(fdef.field_ref)
        is_null = raw is None or (isinstance(raw, str) and not raw.strip())
        if op is DashboardFilterOperator.IS_NULL:
            return is_null
        if op is DashboardFilterOperator.IS_NOT_NULL:
            return not is_null
        if is_null:
            return False
        if op is DashboardFilterOperator.EQUALS:
            return str(raw) == str(val)
        if op is DashboardFilterOperator.NOT_EQUALS:
            return str(raw) != str(val)
        if op is DashboardFilterOperator.IN:
            return str(raw) in {str(x) for x in val}
        if op is DashboardFilterOperator.NOT_IN:
            return str(raw) not in {str(x) for x in val}
        if op is DashboardFilterOperator.CONTAINS:
            return str(val).casefold() in str(raw).casefold()
        if fdef.data_type.upper() in {"INTEGER", "DECIMAL"}:
            try:
                rv = Decimal(str(raw))
                if op is DashboardFilterOperator.GREATER_THAN:
                    return rv > Decimal(str(val))
                if op is DashboardFilterOperator.LESS_THAN:
                    return rv < Decimal(str(val))
                if op is DashboardFilterOperator.BETWEEN:
                    return Decimal(str(val[0])) <= rv <= Decimal(str(val[1]))
            except InvalidOperation:
                return False
        rs = str(raw)
        if op is DashboardFilterOperator.GREATER_THAN:
            return rs > str(val)
        if op is DashboardFilterOperator.LESS_THAN:
            return rs < str(val)
        return str(val[0]) <= rs <= str(val[1])

    out: list[Mapping[str, Any]] = []
    for r in rows:
        if all(_matches(r, fdef, op, val) for fdef, op, val in filters):
            out.append(r)
    return tuple(out)


def validate_drilldown_against_model(
    drilldown: DrillDownDefinition,
    model: AnalyticalModelVersion,
    *,
    requested_level: str | None = None,
    allowed_access_tags: Sequence[str] = (),
) -> list[DashboardValidationIssue]:
    """Validate drill-down path against approved RBI-3 relationships & access rules."""
    issues: list[DashboardValidationIssue] = []
    if len(drilldown.levels) > drilldown.max_depth:
        issues.append(
            DashboardValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                component=drilldown.drilldown_id,
                message=(
                    f"Drill-down depth {len(drilldown.levels)} exceeds "
                    f"max_depth {drilldown.max_depth}."
                ),
                blocking=True,
            )
        )
    if (
        requested_level is not None
        and requested_level in drilldown.restricted_dimensions
        and "restricted_drilldown" not in allowed_access_tags
    ):
        issues.append(
            DashboardValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.ACCESS_VIOLATION,
                component=drilldown.drilldown_id,
                message=f"Restricted dimension '{requested_level}' denied.",
                blocking=True,
            )
        )
    for rel in model.relationships:
        if not rel.is_active:
            continue
        if rel.approval_status is not ApprovalStatus.APPROVED:
            issues.append(
                DashboardValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.UNRESOLVED_RELATIONSHIP,
                    component=drilldown.drilldown_id,
                    message="Model contains unapproved active relationship.",
                    blocking=True,
                )
            )
        if (
            rel.expected_cardinality is RelationshipCardinality.MANY_TO_MANY
            and not rel.allow_many_to_many_bridge
        ):
            issues.append(
                DashboardValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.JOIN_FANOUT_DETECTED,
                    component=drilldown.drilldown_id,
                    message="Unsafe MANY_TO_MANY relationship blocks drill-down.",
                    blocking=True,
                )
            )
    if drilldown.required_cardinality is RelationshipCardinality.MANY_TO_MANY:
        issues.append(
            DashboardValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.JOIN_FANOUT_DETECTED,
                component=drilldown.drilldown_id,
                message="MANY_TO_MANY drill-down blocked to prevent row multiplication.",
                blocking=True,
            )
        )
    return issues


def prepare_time_series_dataset(
    rows: Sequence[Mapping[str, Any]],
    *,
    dashboard_id: str,
    dashboard_version: str,
    config_ref: str,
    date_field: str,
    value_field: str,
    granularity: TimeBucketGranularity,
    expected_periods: Sequence[str] = (),
    fiscal_year_start_month: int = 1,
    timezone_name: str = "UTC",
    partial_periods: Sequence[str] = (),
    currency: str | None = None,
    data_freshness: str = "Not specified",
    quality_status: str = "VALID",
) -> DashboardDataset:
    """Bucket verified Decimal rows into calendar/fiscal periods without inventing missing data."""
    buckets: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    counts: dict[str, int] = defaultdict(int)
    for r in rows:
        raw_d = r.get(date_field)
        d: date | None = None
        if isinstance(raw_d, datetime):
            d = resolve_reporting_date(raw_d, policy_timezone=timezone_name)
        elif isinstance(raw_d, date):
            d = raw_d
        elif raw_d is not None and str(raw_d).strip():
            text = str(raw_d).strip()
            try:
                if "T" in text:
                    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
                    d = resolve_reporting_date(dt, policy_timezone=timezone_name)
                else:
                    d = date.fromisoformat(text[:10])
            except ValueError:
                d = None
        if d is None:
            continue
        raw_v = r.get(value_field)
        if raw_v is None or str(raw_v).strip() == "":
            continue
        try:
            dv = raw_v if isinstance(raw_v, Decimal) else Decimal(str(raw_v).replace(",", ""))
        except InvalidOperation:
            continue
        key = bucket_date_key(
            d, granularity, fiscal_year_start_month=fiscal_year_start_month
        )
        buckets[key] += dv
        counts[key] += 1

    all_keys = sorted(set(buckets.keys()) | set(expected_periods))
    partial_set = set(partial_periods)
    missing: list[str] = []
    out_rows: list[dict[str, Any]] = []
    for k in all_keys:
        if k not in buckets:
            missing.append(k)
            out_rows.append(
                {
                    "period": k,
                    "value": None,  # NEVER invent 0 for missing periods!
                    "row_count": 0,
                    "is_partial": k in partial_set,
                    "is_missing": True,
                }
            )
        else:
            out_rows.append(
                {
                    "period": k,
                    "value": buckets[k],
                    "row_count": counts[k],
                    "is_partial": k in partial_set,
                    "is_missing": False,
                }
            )

    return DashboardDataset(
        dataset_id=DashboardDatasetId.generate(),
        logical_name="time_series",
        dashboard_id=dashboard_id,
        dashboard_version=dashboard_version,
        config_ref=config_ref,
        source_dataset_refs=(),
        model_version=None,
        metric_versions={},
        calculation_execution_refs=(),
        reporting_period=f"{all_keys[0]}..{all_keys[-1]}" if all_keys else "",
        dimensions=("period",),
        measures=("value",),
        data_grain=f"period:{granularity.value}",
        field_types={
            "period": "TEXT",
            "value": "DECIMAL",
            "row_count": "INTEGER",
            "is_partial": "BOOL",
            "is_missing": "BOOL",
        },
        rows=tuple(out_rows),
        row_count=len(out_rows),
        data_freshness=data_freshness,
        quality_status=quality_status,
        currency=currency,
        is_partial_period=bool(partial_set & set(all_keys)),
        missing_periods=tuple(missing),
    )
