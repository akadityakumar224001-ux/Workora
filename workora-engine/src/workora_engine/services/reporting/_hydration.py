"""Strict typed JSON hydration helpers for RBI-6/7/9/10 persistent registries (P1.8.2).

Uses explicit allowlisted constructors only (zero pickle/eval/dynamic class lookup).
Malformed, truncated, or unexpected payloads raise `(KeyError, TypeError, ValueError,
ProcessingError)` so callers fail closed safely without crashing sibling tenants.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from workora_engine.storage.tenant import HydrationStatus, log_degraded_hydration

from workora_engine.services.data_processing.dedup_models import NullPolicy
from workora_engine.services.data_processing.models import RoundingMode
from workora_engine.services.reporting.dashboard_models import (
    CustomerDashboardConfig,
    DashboardAvailabilityStatus,
    DashboardComparisonKind,
    DashboardConfigId,
    DashboardDefinition,
    DashboardFilterDefinition,
    DashboardFilterOperator,
    DashboardId,
    DashboardMetricRef,
    DashboardSectionSpec,
    DrillDownDefinition,
    VisualisationComponentSpec,
    VisualisationType,
)
from workora_engine.services.reporting.metric_models import (
    AggregationMethod,
    CurrencyPolicyMode,
)
from workora_engine.services.reporting.modelling_models import (
    ApprovalStatus,
    BusinessEntityType,
    RelationshipCardinality,
)
from workora_engine.services.reporting.reconciliation_models import (
    AggregateCheckSpec,
    AggregateOp,
    CurrencyRule,
    FieldComparisonMode,
    FieldComparisonRule,
    MatchingStrategy,
    PeriodExpectationRule,
    ReconciliationConfigId,
    ReconciliationDefinition,
    ReleaseEligibility,
    ToleranceRule,
    ToleranceUnit,
)
from workora_engine.services.reporting.recurring_models import (
    DependencyVersionPolicy,
    MissedRunPolicy,
    OperatorActionRecord,
    RecurrenceType,
    RecurringDefinitionId,
    RecurringExecutionId,
    RecurringExecutionRecord,
    RecurringExecutionStatus,
    RecurringReportDefinition,
    ReportingPeriodPolicy,
    ReportRunLabel,
    ResolvedPeriodWindow,
    RunTriggerKind,
    ScheduleDefinition,
    ScheduleId,
)
from workora_engine.services.reporting.report_models import (
    DeliveryPolicy,
    ReportOutputFormat,
)
from workora_engine.services.reporting.template_models import (
    ConfigurationDecisionRecord,
    CustomerTemplateInstance,
    DataSensitivityLevel,
    MetricReferenceStatus,
    ReportTemplateDefinition,
    SectionType,
    TemplateCategory,
    TemplateComplexity,
    TemplateDatasetRequirement,
    TemplateFieldRequirement,
    TemplateId,
    TemplateInstanceId,
    TemplateLifecycleStatus,
    TemplateMetricReference,
    TemplateModelRequirement,
    TemplateOutputRequirement,
    TemplateParameterSpec,
    TemplateReadinessStatus,
    TemplateRelationshipRequirement,
    TemplateSectionSpec,
)

__all__ = [
    "HydrationStatus",
    "log_degraded_hydration",
]


def _opt_str(raw: Mapping[str, Any], key: str) -> str | None:
    val = raw.get(key)
    return str(val) if val is not None else None


def _opt_dt(raw: Mapping[str, Any], key: str) -> datetime | None:
    val = raw.get(key)
    return datetime.fromisoformat(str(val)) if val is not None else None


def _opt_date(raw: Mapping[str, Any], key: str) -> date | None:
    val = raw.get(key)
    return date.fromisoformat(str(val)) if val is not None else None


def _tol_from_dict(raw: Mapping[str, Any] | None) -> ToleranceRule | None:
    if raw is None:
        return None
    return ToleranceRule(
        field_or_metric=str(raw["field_or_metric"]),
        unit=ToleranceUnit(str(raw["unit"])),
        threshold=Decimal(str(raw["threshold"])),
        comparison_method=str(raw.get("comparison_method", "ABSOLUTE_DIFF")),
        rounding_mode=RoundingMode(str(raw.get("rounding_mode", RoundingMode.HALF_UP.value))),
        currency=_opt_str(raw, "currency"),
        approval_status=ApprovalStatus(
            str(raw.get("approval_status", ApprovalStatus.APPROVED.value))
        ),
    )


def reconciliation_definition_from_dict(raw: Mapping[str, Any]) -> ReconciliationDefinition:
    cur_raw = raw.get("currency_rule") or {}
    per_raw = raw.get("period_rule")
    return ReconciliationDefinition(
        reconciliation_id=ReconciliationConfigId(str(raw["reconciliation_id"])),
        name=str(raw["name"]),
        description=str(raw["description"]),
        version=str(raw["version"]),
        tenant_id=_opt_str(raw, "tenant_id"),
        source_dataset_ref=str(raw["source_dataset_ref"]),
        target_dataset_ref=str(raw["target_dataset_ref"]),
        source_version=str(raw.get("source_version", "1")),
        target_version=str(raw.get("target_version", "1")),
        source_keys=tuple(str(k) for k in raw["source_keys"]),
        target_keys=tuple(str(k) for k in raw["target_keys"]),
        matching_strategy=MatchingStrategy(str(raw["matching_strategy"])),
        key_aliases={str(k): str(v) for k, v in dict(raw.get("key_aliases") or {}).items()},
        date_match_tolerance_days=int(raw.get("date_match_tolerance_days", 0)),
        numeric_match_tolerance=Decimal(str(raw.get("numeric_match_tolerance", "0"))),
        comparison_rules=tuple(
            FieldComparisonRule(
                source_field=str(r["source_field"]),
                target_field=str(r["target_field"]),
                mode=FieldComparisonMode(str(r["mode"])),
                tolerance=_tol_from_dict(r.get("tolerance")),
                case_sensitive=bool(r.get("case_sensitive", False)),
                trim_whitespace=bool(r.get("trim_whitespace", True)),
                category_aliases={
                    str(k): str(v) for k, v in dict(r.get("category_aliases") or {}).items()
                },
                allow_null_match=bool(r.get("allow_null_match", False)),
                respect_sign=bool(r.get("respect_sign", True)),
                rounding_scale=(
                    int(r["rounding_scale"]) if r.get("rounding_scale") is not None else None
                ),
                rounding_mode=RoundingMode(
                    str(r.get("rounding_mode", RoundingMode.HALF_UP.value))
                ),
            )
            for r in raw.get("comparison_rules") or ()
        ),
        tolerances=tuple(
            t
            for t in (_tol_from_dict(tr) for tr in raw.get("tolerances") or ())
            if t is not None
        ),
        aggregate_checks=tuple(
            AggregateCheckSpec(
                name=str(a["name"]),
                op=AggregateOp(str(a["op"])),
                source_field=str(a["source_field"]),
                target_field=str(a["target_field"]),
                group_by_source=tuple(str(g) for g in a.get("group_by_source") or ()),
                group_by_target=tuple(str(g) for g in a.get("group_by_target") or ()),
                tolerance=_tol_from_dict(a.get("tolerance")),
                currency_field=_opt_str(a, "currency_field"),
                verify_grouped_exhaustiveness=bool(
                    a.get("verify_grouped_exhaustiveness", True)
                ),
            )
            for a in raw.get("aggregate_checks") or ()
        ),
        currency_rule=CurrencyRule(
            source_currency_field=_opt_str(cur_raw, "source_currency_field"),
            target_currency_field=_opt_str(cur_raw, "target_currency_field"),
            expected_currency=_opt_str(cur_raw, "expected_currency"),
            require_matching_currency=bool(cur_raw.get("require_matching_currency", True)),
        ),
        period_rule=(
            PeriodExpectationRule(
                date_field=str(per_raw["date_field"]),
                expected_periods=tuple(str(p) for p in per_raw.get("expected_periods") or ()),
                period_granularity=str(per_raw.get("period_granularity", "MONTH")),
                expected_sources_per_period=int(
                    per_raw.get("expected_sources_per_period", 1)
                ),
                allow_partial_periods=bool(per_raw.get("allow_partial_periods", False)),
                allow_zero_activity=bool(per_raw.get("allow_zero_activity", True)),
                volume_drop_warn_pct=Decimal(str(per_raw.get("volume_drop_warn_pct", "50"))),
                volume_spike_warn_pct=Decimal(str(per_raw.get("volume_spike_warn_pct", "100"))),
                cutoff_date=_opt_date(per_raw, "cutoff_date"),
                historical_checksums={
                    str(k): str(v)
                    for k, v in dict(per_raw.get("historical_checksums") or {}).items()
                },
            )
            if per_raw is not None
            else None
        ),
        null_policy=NullPolicy(str(raw["null_policy"])),
        case_sensitive_keys=bool(raw.get("case_sensitive_keys", False)),
        trim_keys=bool(raw.get("trim_keys", True)),
        flag_duplicates=bool(raw.get("flag_duplicates", True)),
        expected_cardinality=RelationshipCardinality(str(raw["expected_cardinality"])),
        allow_many_to_many=bool(raw.get("allow_many_to_many", False)),
        scope_label=str(raw.get("scope_label", "FULL")),
        max_records=int(raw.get("max_records", 1_500_000)),
        max_exceptions=int(raw.get("max_exceptions", 50_000)),
        timeout_seconds=int(raw.get("timeout_seconds", 300)),
        approval_status=ApprovalStatus(str(raw["approval_status"])),
        approved_by=_opt_str(raw, "approved_by"),
    )


def report_template_from_dict(raw: Mapping[str, Any]) -> ReportTemplateDefinition:
    mod_raw = raw.get("model_requirement") or {}
    out_raw = raw.get("output_requirement") or {}
    return ReportTemplateDefinition(
        template_id=TemplateId(str(raw["template_id"])),
        name=str(raw["name"]),
        description=str(raw["description"]),
        category=TemplateCategory(str(raw["category"])),
        version=str(raw["version"]),
        lifecycle_status=TemplateLifecycleStatus(str(raw["lifecycle_status"])),
        readiness_status=TemplateReadinessStatus(str(raw["readiness_status"])),
        business_purpose=str(raw["business_purpose"]),
        intended_audience=tuple(str(x) for x in raw.get("intended_audience") or ()),
        business_outcomes=tuple(str(x) for x in raw.get("business_outcomes") or ()),
        reporting_use_cases=tuple(str(x) for x in raw.get("reporting_use_cases") or ()),
        typical_source_datasets=tuple(
            str(x) for x in raw.get("typical_source_datasets") or ()
        ),
        expected_granularity=str(raw["expected_granularity"]),
        typical_reporting_periods=tuple(
            str(x) for x in raw.get("typical_reporting_periods") or ()
        ),
        expected_deliverables=tuple(str(x) for x in raw.get("expected_deliverables") or ()),
        required_data_categories=tuple(
            str(x) for x in raw.get("required_data_categories") or ()
        ),
        optional_data_categories=tuple(
            str(x) for x in raw.get("optional_data_categories") or ()
        ),
        customisation_capabilities=tuple(
            str(x) for x in raw.get("customisation_capabilities") or ()
        ),
        complexity=TemplateComplexity(str(raw["complexity"])),
        sensitivity=DataSensitivityLevel(str(raw["sensitivity"])),
        engine_dependencies=tuple(str(x) for x in raw.get("engine_dependencies") or ()),
        known_limitations=tuple(str(x) for x in raw.get("known_limitations") or ()),
        unsupported_conditions=tuple(str(x) for x in raw.get("unsupported_conditions") or ()),
        dataset_requirements=tuple(
            TemplateDatasetRequirement(
                dataset_role=str(d["dataset_role"]),
                data_category=str(d["data_category"]),
                mandatory=bool(d["mandatory"]),
                expected_grain=str(d["expected_grain"]),
                fields=tuple(
                    TemplateFieldRequirement(
                        field_name=str(f["field_name"]),
                        expected_type=str(f["expected_type"]),
                        mandatory=bool(f.get("mandatory", True)),
                        description=str(f.get("description", "")),
                        is_sensitive=bool(f.get("is_sensitive", False)),
                    )
                    for f in d.get("fields") or ()
                ),
                description=str(d.get("description", "")),
            )
            for d in raw.get("dataset_requirements") or ()
        ),
        model_requirement=TemplateModelRequirement(
            required_entities=tuple(
                BusinessEntityType(str(e)) for e in mod_raw.get("required_entities") or ()
            ),
            required_fact_names=tuple(str(x) for x in mod_raw.get("required_fact_names") or ()),
            required_dimension_names=tuple(
                str(x) for x in mod_raw.get("required_dimension_names") or ()
            ),
            required_relationships=tuple(
                TemplateRelationshipRequirement(
                    left_entity=str(r["left_entity"]),
                    right_entity=str(r["right_entity"]),
                    expected_cardinality=RelationshipCardinality(
                        str(r["expected_cardinality"])
                    ),
                    mandatory=bool(r.get("mandatory", True)),
                    allow_many_to_many=bool(r.get("allow_many_to_many", False)),
                )
                for r in mod_raw.get("required_relationships") or ()
            ),
            expected_grain=str(mod_raw.get("expected_grain", "")),
            require_date_dimension=bool(mod_raw.get("require_date_dimension", False)),
            required_hierarchies=tuple(
                str(x) for x in mod_raw.get("required_hierarchies") or ()
            ),
            require_historical_coverage=bool(
                mod_raw.get("require_historical_coverage", False)
            ),
        ),
        metric_references=tuple(
            TemplateMetricReference(
                metric_name=str(m["metric_name"]),
                display_name=str(m["display_name"]),
                business_purpose=str(m["business_purpose"]),
                metric_id=_opt_str(m, "metric_id"),
                metric_version=_opt_str(m, "metric_version"),
                required_dimensions=tuple(
                    str(x) for x in m.get("required_dimensions") or ()
                ),
                required_filters=tuple(str(x) for x in m.get("required_filters") or ()),
                expected_aggregation=(
                    AggregationMethod(str(m["expected_aggregation"]))
                    if m.get("expected_aggregation") is not None
                    else None
                ),
                required_reporting_period=str(m.get("required_reporting_period", "")),
                required_currency_mode=(
                    CurrencyPolicyMode(str(m["required_currency_mode"]))
                    if m.get("required_currency_mode") is not None
                    else None
                ),
                mandatory=bool(m.get("mandatory", False)),
                status=MetricReferenceStatus(
                    str(m.get("status", MetricReferenceStatus.SUGGESTED.value))
                ),
                clarification_note=str(m.get("clarification_note", "")),
            )
            for m in raw.get("metric_references") or ()
        ),
        sections=tuple(
            TemplateSectionSpec(
                section_id=str(s["section_id"]),
                section_type=SectionType(str(s["section_type"])),
                title=str(s["title"]),
                description=str(s["description"]),
                order=int(s["order"]),
                mandatory=bool(s.get("mandatory", True)),
                metric_dependencies=tuple(
                    str(x) for x in s.get("metric_dependencies") or ()
                ),
                dataset_dependencies=tuple(
                    str(x) for x in s.get("dataset_dependencies") or ()
                ),
                dimension_dependencies=tuple(
                    str(x) for x in s.get("dimension_dependencies") or ()
                ),
                component_kinds=tuple(str(x) for x in s.get("component_kinds") or ()),
                validation_notes=str(s.get("validation_notes", "")),
            )
            for s in raw.get("sections") or ()
        ),
        parameters=tuple(
            TemplateParameterSpec(
                name=str(p["name"]),
                value_type=str(p["value_type"]),
                mandatory=bool(p.get("mandatory", False)),
                description=str(p.get("description", "")),
                allowed_values=tuple(str(x) for x in p.get("allowed_values") or ()),
                default_value=_opt_str(p, "default_value"),
            )
            for p in raw.get("parameters") or ()
        ),
        output_requirement=TemplateOutputRequirement(
            expected_output_types=tuple(
                str(x) for x in out_raw.get("expected_output_types") or ()
            ),
            required_release_eligibility=ReleaseEligibility(
                str(
                    out_raw.get(
                        "required_release_eligibility",
                        ReleaseEligibility.ELIGIBLE_WITH_WARNINGS.value,
                    )
                )
            ),
            require_reconciliation_report=bool(
                out_raw.get("require_reconciliation_report", True)
            ),
            require_exception_report=bool(out_raw.get("require_exception_report", True)),
            require_methodology_section=bool(
                out_raw.get("require_methodology_section", True)
            ),
        ),
        requires_rbi5_calculations=bool(raw.get("requires_rbi5_calculations", False)),
        requires_rbi6_reconciliation=bool(raw.get("requires_rbi6_reconciliation", True)),
    )


def template_instance_from_dict(raw: Mapping[str, Any]) -> CustomerTemplateInstance:
    return CustomerTemplateInstance(
        instance_id=TemplateInstanceId(str(raw["instance_id"])),
        template_id=TemplateId(str(raw["template_id"])),
        template_version=str(raw["template_version"]),
        tenant_id=str(raw["tenant_id"]),
        customer_ref=str(raw["customer_ref"]),
        config_version=int(raw.get("config_version", 1)),
        selected_datasets={
            str(k): str(v) for k, v in dict(raw.get("selected_datasets") or {}).items()
        },
        approved_field_mappings={
            str(k): {str(mk): str(mv) for mk, mv in dict(v).items()}
            for k, v in dict(raw.get("approved_field_mappings") or {}).items()
        },
        unresolved_mappings=tuple(str(x) for x in raw.get("unresolved_mappings") or ()),
        model_id=_opt_str(raw, "model_id"),
        model_version=_opt_str(raw, "model_version"),
        metric_bindings={
            str(k): (str(v[0]), str(v[1]))
            for k, v in dict(raw.get("metric_bindings") or {}).items()
        },
        parameters=dict(raw.get("parameters") or {}),
        filters=dict(raw.get("filters") or {}),
        enabled_optional_sections=tuple(
            str(x) for x in raw.get("enabled_optional_sections") or ()
        ),
        custom_requirements=tuple(str(x) for x in raw.get("custom_requirements") or ()),
        approval_status=ApprovalStatus(
            str(raw.get("approval_status", ApprovalStatus.PENDING_REVIEW.value))
        ),
        approved_by=_opt_str(raw, "approved_by"),
        decisions=tuple(
            ConfigurationDecisionRecord(
                field_name=str(d["field_name"]),
                value_summary=str(d["value_summary"]),
                decided_by=str(d["decided_by"]),
                source=str(d["source"]),
                rationale=str(d["rationale"]),
                timestamp=datetime.fromisoformat(str(d["timestamp"])),
            )
            for d in raw.get("decisions") or ()
        ),
        parent_config_version=(
            int(raw["parent_config_version"])
            if raw.get("parent_config_version") is not None
            else None
        ),
    )


def dashboard_definition_from_dict(raw: Mapping[str, Any]) -> DashboardDefinition:
    return DashboardDefinition(
        dashboard_id=DashboardId(str(raw["dashboard_id"])),
        name=str(raw["name"]),
        description=str(raw["description"]),
        category=TemplateCategory(str(raw["category"])),
        business_purpose=str(raw["business_purpose"]),
        intended_audience=tuple(str(x) for x in raw.get("intended_audience") or ()),
        template_id=str(raw["template_id"]),
        template_version=str(raw["template_version"]),
        version=str(raw["version"]),
        lifecycle_status=TemplateLifecycleStatus(str(raw["lifecycle_status"])),
        readiness_status=TemplateReadinessStatus(str(raw["readiness_status"])),
        sensitivity=DataSensitivityLevel(str(raw["sensitivity"])),
        required_models=tuple(str(x) for x in raw.get("required_models") or ()),
        required_datasets=tuple(str(x) for x in raw.get("required_datasets") or ()),
        required_metrics=tuple(
            DashboardMetricRef(
                metric_name=str(m["metric_name"]),
                metric_version=_opt_str(m, "metric_version"),
                mandatory=bool(m.get("mandatory", False)),
                availability_status=DashboardAvailabilityStatus(
                    str(
                        m.get(
                            "availability_status",
                            DashboardAvailabilityStatus.REQUIRES_CUSTOMER_DEFINITION.value,
                        )
                    )
                ),
                note=str(m.get("note", "")),
            )
            for m in raw.get("required_metrics") or ()
        ),
        sections=tuple(
            DashboardSectionSpec(
                section_id=str(s["section_id"]),
                title=str(s["title"]),
                description=str(s["description"]),
                order=int(s["order"]),
                component_ids=tuple(str(x) for x in s.get("component_ids") or ()),
            )
            for s in raw.get("sections") or ()
        ),
        components=tuple(
            VisualisationComponentSpec(
                component_id=str(c["component_id"]),
                component_type=VisualisationType(str(c["component_type"])),
                title=str(c["title"]),
                description=str(c["description"]),
                source_dataset_id=str(c["source_dataset_id"]),
                x_axis_field=_opt_str(c, "x_axis_field"),
                y_axis_measure=_opt_str(c, "y_axis_measure"),
                series_field=_opt_str(c, "series_field"),
                category_field=_opt_str(c, "category_field"),
                grouping_fields=tuple(str(x) for x in c.get("grouping_fields") or ()),
                sort_field=_opt_str(c, "sort_field"),
                sort_descending=bool(c.get("sort_descending", True)),
                display_unit=str(c.get("display_unit", "")),
                number_format=str(c.get("number_format", "")),
                currency_code=_opt_str(c, "currency_code"),
                date_format=str(c.get("date_format", "YYYY-MM-DD")),
                empty_state_message=str(
                    c.get(
                        "empty_state_message",
                        "No verified data available for the selected filters.",
                    )
                ),
                quality_indicator_dataset=_opt_str(c, "quality_indicator_dataset"),
                supported_interactions=tuple(
                    str(x) for x in c.get("supported_interactions") or ()
                ),
                fallback_type=VisualisationType(
                    str(c.get("fallback_type", VisualisationType.TABLE.value))
                ),
                availability_status=DashboardAvailabilityStatus(
                    str(
                        c.get(
                            "availability_status",
                            DashboardAvailabilityStatus.AVAILABLE.value,
                        )
                    )
                ),
            )
            for c in raw.get("components") or ()
        ),
        filters=tuple(
            DashboardFilterDefinition(
                filter_id=str(f["filter_id"]),
                dataset_ref=str(f["dataset_ref"]),
                field_ref=str(f["field_ref"]),
                data_type=str(f["data_type"]),
                allowed_operators=tuple(
                    DashboardFilterOperator(str(op)) for op in f.get("allowed_operators") or ()
                ),
                mandatory=bool(f.get("mandatory", False)),
                default_value=f.get("default_value"),
                available_values=tuple(str(x) for x in f.get("available_values") or ()),
                dependencies=tuple(str(x) for x in f.get("dependencies") or ()),
                restricted_access_tag=_opt_str(f, "restricted_access_tag"),
            )
            for f in raw.get("filters") or ()
        ),
        drilldowns=tuple(
            DrillDownDefinition(
                drilldown_id=str(d["drilldown_id"]),
                starting_dataset=str(d["starting_dataset"]),
                levels=tuple(str(x) for x in d["levels"]),
                hierarchy_name=str(d["hierarchy_name"]),
                required_cardinality=RelationshipCardinality(
                    str(d.get("required_cardinality", RelationshipCardinality.MANY_TO_ONE.value))
                ),
                expected_grain=str(d.get("expected_grain", "")),
                propagate_filters=bool(d.get("propagate_filters", True)),
                max_depth=int(d.get("max_depth", 4)),
                restricted_dimensions=tuple(
                    str(x) for x in d.get("restricted_dimensions") or ()
                ),
                access_note=str(d.get("access_note", "")),
            )
            for d in raw.get("drilldowns") or ()
        ),
        reporting_period_requirements=str(
            raw.get("reporting_period_requirements", "Configurable reporting period")
        ),
        refresh_expectation=str(
            raw.get("refresh_expectation", "On-demand batch refresh (no scheduler in RBI-9)")
        ),
        quality_requirements=tuple(str(x) for x in raw.get("quality_requirements") or ()),
        known_limitations=tuple(str(x) for x in raw.get("known_limitations") or ()),
    )


def dashboard_config_from_dict(raw: Mapping[str, Any]) -> CustomerDashboardConfig:
    return CustomerDashboardConfig(
        config_id=DashboardConfigId(str(raw["config_id"])),
        dashboard_id=DashboardId(str(raw["dashboard_id"])),
        dashboard_version=str(raw["dashboard_version"]),
        tenant_id=str(raw["tenant_id"]),
        customer_ref=str(raw["customer_ref"]),
        config_version=int(raw.get("config_version", 1)),
        selected_sections=tuple(str(x) for x in raw.get("selected_sections") or ()),
        selected_metrics={
            str(k): str(v) for k, v in dict(raw.get("selected_metrics") or {}).items()
        },
        reporting_period=str(raw.get("reporting_period", "")),
        dimensions=tuple(str(x) for x in raw.get("dimensions") or ()),
        filter_values=dict(raw.get("filter_values") or {}),
        hidden_component_ids=tuple(str(x) for x in raw.get("hidden_component_ids") or ()),
        sort_overrides={
            str(k): (str(v[0]), bool(v[1]))
            for k, v in dict(raw.get("sort_overrides") or {}).items()
        },
        display_currency=_opt_str(raw, "display_currency"),
        comparison_kinds=tuple(
            DashboardComparisonKind(str(c)) for c in raw.get("comparison_kinds") or ()
        ),
        show_quality_warnings=bool(raw.get("show_quality_warnings", True)),
        allowed_access_tags=tuple(str(x) for x in raw.get("allowed_access_tags") or ()),
    )


def recurring_definition_from_dict(raw: Mapping[str, Any]) -> RecurringReportDefinition:
    sched = raw["schedule"]
    return RecurringReportDefinition(
        recurring_id=RecurringDefinitionId(str(raw["recurring_id"])),
        name=str(raw["name"]),
        version=int(raw.get("version", 1)),
        tenant_id=str(raw["tenant_id"]),
        customer_ref=str(raw["customer_ref"]),
        business_unit=str(raw.get("business_unit", "default")),
        template_id=str(raw["template_id"]),
        template_version=str(raw["template_version"]),
        dashboard_id=_opt_str(raw, "dashboard_id"),
        dashboard_version=_opt_str(raw, "dashboard_version"),
        config_ref=str(raw["config_ref"]),
        model_id=_opt_str(raw, "model_id"),
        model_version=_opt_str(raw, "model_version"),
        metric_versions={
            str(k): str(v) for k, v in dict(raw.get("metric_versions") or {}).items()
        },
        required_sources=tuple(str(x) for x in raw.get("required_sources") or ()),
        period_policy=ReportingPeriodPolicy(str(raw["period_policy"])),
        fiscal_year_start_month=int(raw.get("fiscal_year_start_month", 1)),
        rolling_days=int(raw.get("rolling_days", 30)),
        custom_period_start=_opt_date(raw, "custom_period_start"),
        custom_period_end=_opt_date(raw, "custom_period_end"),
        dependency_policy=DependencyVersionPolicy(str(raw["dependency_policy"])),
        requested_formats=tuple(
            ReportOutputFormat(str(f)) for f in raw.get("requested_formats") or ()
        ),
        delivery_policy=DeliveryPolicy(str(raw["delivery_policy"])),
        min_release_eligibility=ReleaseEligibility(str(raw["min_release_eligibility"])),
        enabled=bool(raw.get("enabled", True)),
        schedule=ScheduleDefinition(
            schedule_id=ScheduleId(str(sched["schedule_id"])),
            recurrence_type=RecurrenceType(str(sched["recurrence_type"])),
            start_date=date.fromisoformat(str(sched["start_date"])),
            end_date=_opt_date(sched, "end_date"),
            execution_time=str(sched.get("execution_time", "06:00")),
            timezone_name=str(sched.get("timezone_name", "UTC")),
            weekdays=tuple(int(w) for w in sched.get("weekdays") or ()),
            day_of_month=int(sched.get("day_of_month", 1)),
            custom_interval_days=(
                int(sched["custom_interval_days"])
                if sched.get("custom_interval_days") is not None
                else None
            ),
            missed_run_policy=MissedRunPolicy(str(sched["missed_run_policy"])),
            enabled=bool(sched.get("enabled", True)),
            paused=bool(sched.get("paused", False)),
            next_run_utc=_opt_dt(sched, "next_run_utc"),
            last_run_utc=_opt_dt(sched, "last_run_utc"),
        ),
    )


def recurring_execution_from_dict(raw: Mapping[str, Any]) -> RecurringExecutionRecord:
    pw = raw["resolved_period"]
    return RecurringExecutionRecord(
        execution_id=RecurringExecutionId(str(raw["execution_id"])),
        occurrence_id=str(raw["occurrence_id"]),
        recurring_id=RecurringDefinitionId(str(raw["recurring_id"])),
        recurring_version=int(raw["recurring_version"]),
        tenant_id=str(raw["tenant_id"]),
        customer_ref=str(raw["customer_ref"]),
        trigger_kind=RunTriggerKind(str(raw["trigger_kind"])),
        run_label=ReportRunLabel(str(raw["run_label"])),
        scheduled_for_utc=datetime.fromisoformat(str(raw["scheduled_for_utc"])),
        resolved_period=ResolvedPeriodWindow(
            label=str(pw["label"]),
            start_date=date.fromisoformat(str(pw["start_date"])),
            end_date=date.fromisoformat(str(pw["end_date"])),
            start_utc=datetime.fromisoformat(str(pw["start_utc"])),
            end_utc=datetime.fromisoformat(str(pw["end_utc"])),
            timezone_name=str(pw["timezone_name"]),
            is_partial=bool(pw["is_partial"]),
            fiscal_year_start_month=int(pw.get("fiscal_year_start_month", 1)),
        ),
        status=RecurringExecutionStatus(str(raw["status"])),
        source_versions={
            str(k): (int(v[0]), str(v[1]))
            for k, v in dict(raw.get("source_versions") or {}).items()
        },
        completed_stages=tuple(str(s) for s in raw.get("completed_stages") or ()),
        stage_durations_ms={
            str(k): float(v) for k, v in dict(raw.get("stage_durations_ms") or {}).items()
        },
        calculation_refs=tuple(str(c) for c in raw.get("calculation_refs") or ()),
        report_id=_opt_str(raw, "report_id"),
        dashboard_package_id=_opt_str(raw, "dashboard_package_id"),
        retry_count=int(raw.get("retry_count", 0)),
        failure_code=_opt_str(raw, "failure_code"),
        failure_message=_opt_str(raw, "failure_message"),
        retryable=bool(raw.get("retryable", False)),
        parent_execution_id=_opt_str(raw, "parent_execution_id"),
        operator_actions=tuple(
            OperatorActionRecord(
                timestamp=datetime.fromisoformat(str(a["timestamp"])),
                actor=str(a["actor"]),
                action=str(a["action"]),
                reason=str(a["reason"]),
                recurring_id=str(a["recurring_id"]),
                execution_id=_opt_str(a, "execution_id"),
            )
            for a in raw.get("operator_actions") or ()
        ),
        created_at=datetime.fromisoformat(str(raw["created_at"])),
        updated_at=datetime.fromisoformat(str(raw["updated_at"])),
    )
