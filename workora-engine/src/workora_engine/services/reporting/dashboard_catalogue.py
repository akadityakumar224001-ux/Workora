"""Initial 8-dashboard catalogue for RBI-9 aligned with RBI-7 templates.

Honesty rule:
- T8 (Data Quality & Reconciliation) and T3 (Finance & Profitability) are BLUEPRINT_DEFINED.
- T1, T2, T4, T5, T6, T7 are CATALOGUE_ONLY.
- ZERO dashboards are marked PILOT_READY or PRODUCTION_READY.
"""

from __future__ import annotations

from workora_engine.services.reporting.dashboard_models import (
    DashboardAvailabilityStatus,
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
from workora_engine.services.reporting.modelling_models import RelationshipCardinality
from workora_engine.services.reporting.template_models import (
    DataSensitivityLevel,
    TemplateCategory,
    TemplateLifecycleStatus,
    TemplateReadinessStatus,
)


def _dq_dashboard() -> DashboardDefinition:
    return DashboardDefinition(
        dashboard_id=DashboardId("dash_data_quality_reconciliation"),
        name="Data Quality & Reconciliation Dashboard",
        description=(
            "Dashboard specification surfacing completeness, duplicates, reconciliation "
            "control-total status, exceptions, and release eligibility."
        ),
        category=TemplateCategory.DATA_QUALITY_RECONCILIATION,
        business_purpose="Show whether reporting data is verified and safe to release.",
        intended_audience=("Finance Ops", "Data Operations", "Management"),
        template_id="rbi_data_quality_reconciliation",
        template_version="1.0.0",
        version="1.0.0",
        lifecycle_status=TemplateLifecycleStatus.APPROVED,
        readiness_status=TemplateReadinessStatus.BLUEPRINT_DEFINED,
        sensitivity=DataSensitivityLevel.INTERNAL,
        required_datasets=("quality_summary", "reconciliation_summary", "exceptions"),
        required_metrics=(
            DashboardMetricRef(
                metric_name="completeness_rate",
                mandatory=False,
                availability_status=DashboardAvailabilityStatus.REQUIRES_CUSTOMER_DEFINITION,
                note="Mandatory-field scope requires customer sign-off.",
            ),
        ),
        sections=(
            DashboardSectionSpec(
                section_id="overview",
                title="Executive Overview",
                description="Release status and quality score summary.",
                order=1,
                component_ids=("dq_status", "recon_status"),
            ),
            DashboardSectionSpec(
                section_id="exceptions",
                title="Reconciliation and Exceptions",
                description="Unresolved exceptions by severity and category.",
                order=2,
                component_ids=("exc_table",),
            ),
        ),
        components=(
            VisualisationComponentSpec(
                component_id="dq_status",
                component_type=VisualisationType.DATA_QUALITY_INDICATOR,
                title="Data Quality Status",
                description="Assessed quality score and unassessed checks.",
                source_dataset_id="quality_summary",
                y_axis_measure="value",
            ),
            VisualisationComponentSpec(
                component_id="recon_status",
                component_type=VisualisationType.RECONCILIATION_INDICATOR,
                title="Reconciliation Status",
                description="Control-total outcome and release eligibility.",
                source_dataset_id="reconciliation_summary",
                y_axis_measure="matched_records",
            ),
            VisualisationComponentSpec(
                component_id="exc_table",
                component_type=VisualisationType.TABLE,
                title="Open Exceptions",
                description="Detailed reconciliation exceptions.",
                source_dataset_id="exceptions",
                grouping_fields=("severity", "category"),
            ),
        ),
        filters=(
            DashboardFilterDefinition(
                filter_id="severity_filter",
                dataset_ref="exceptions",
                field_ref="severity",
                data_type="TEXT",
                allowed_operators=(
                    DashboardFilterOperator.EQUALS,
                    DashboardFilterOperator.IN,
                    DashboardFilterOperator.NOT_IN,
                ),
                available_values=("INFO", "WARNING", "ERROR", "CRITICAL"),
            ),
        ),
        quality_requirements=("RBI-6 reconciliation summary must be attached.",),
        known_limitations=("Specifications only; no interactive frontend UI in RBI-9.",),
    )


def _finance_dashboard() -> DashboardDefinition:
    return DashboardDefinition(
        dashboard_id=DashboardId("dash_finance_profitability"),
        name="Finance & Profitability Dashboard",
        description=(
            "Vendor-neutral specification for approved financial KPIs, monthly trends, "
            "category breakdowns, variance comparisons, and reconciliation visibility."
        ),
        category=TemplateCategory.FINANCE_PROFITABILITY,
        business_purpose="Track reconciled revenue, cost, margin, and period variance.",
        intended_audience=("CFO", "Finance Manager", "Business Owner"),
        template_id="rbi_finance_profitability",
        template_version="1.0.0",
        version="1.0.0",
        lifecycle_status=TemplateLifecycleStatus.APPROVED,
        readiness_status=TemplateReadinessStatus.BLUEPRINT_DEFINED,
        sensitivity=DataSensitivityLevel.CONFIDENTIAL,
        required_models=("fin_model",),
        required_datasets=(
            "kpi_summary",
            "time_series",
            "category_breakdown",
            "quality_summary",
            "reconciliation_summary",
        ),
        required_metrics=(
            DashboardMetricRef(
                metric_name="net_revenue",
                mandatory=True,
                availability_status=DashboardAvailabilityStatus.REQUIRES_CUSTOMER_DEFINITION,
                note="Requires approved tax/discount/refund policy in RBI-4.",
            ),
            DashboardMetricRef(
                metric_name="gross_profit",
                mandatory=False,
                availability_status=DashboardAvailabilityStatus.REQUIRES_CUSTOMER_DEFINITION,
                note="Requires approved COGS definition in RBI-4.",
            ),
        ),
        sections=(
            DashboardSectionSpec(
                section_id="exec_overview",
                title="Executive Overview",
                description="Approved headline KPI cards and quality status.",
                order=1,
                component_ids=("kpi_net_revenue", "fin_recon_indicator"),
            ),
            DashboardSectionSpec(
                section_id="trends",
                title="Trend Analysis",
                description="Period time series respecting fiscal calendar.",
                order=2,
                component_ids=("rev_trend_line",),
            ),
            DashboardSectionSpec(
                section_id="breakdowns",
                title="Category Breakdown",
                description="Contribution across approved dimensions.",
                order=3,
                component_ids=("rev_by_region",),
            ),
        ),
        components=(
            VisualisationComponentSpec(
                component_id="kpi_net_revenue",
                component_type=VisualisationType.KPI_CARD,
                title="Net Revenue",
                description="Approved net revenue KPI from RBI-5.",
                source_dataset_id="kpi_summary",
                y_axis_measure="value",
                quality_indicator_dataset="reconciliation_summary",
            ),
            VisualisationComponentSpec(
                component_id="rev_trend_line",
                component_type=VisualisationType.LINE_CHART,
                title="Revenue Trend",
                description="Period revenue over calendar/fiscal buckets.",
                source_dataset_id="time_series",
                x_axis_field="period",
                y_axis_measure="value",
                supported_interactions=("filter", "hover_detail"),
            ),
            VisualisationComponentSpec(
                component_id="rev_by_region",
                component_type=VisualisationType.BAR_CHART,
                title="Revenue by Region",
                description="Dimension breakdown derived from RBI-5 grouped cells.",
                source_dataset_id="category_breakdown",
                category_field="dimension",
                y_axis_measure="value",
                sort_field="value",
                supported_interactions=("drill_down", "filter"),
            ),
            VisualisationComponentSpec(
                component_id="fin_recon_indicator",
                component_type=VisualisationType.RECONCILIATION_INDICATOR,
                title="Control-Total Reconciliation",
                description="RBI-6 release eligibility status.",
                source_dataset_id="reconciliation_summary",
                y_axis_measure="matched_records",
            ),
        ),
        filters=(
            DashboardFilterDefinition(
                filter_id="period_filter",
                dataset_ref="time_series",
                field_ref="period",
                data_type="DATE",
                allowed_operators=(
                    DashboardFilterOperator.EQUALS,
                    DashboardFilterOperator.BETWEEN,
                    DashboardFilterOperator.IN,
                ),
                mandatory=True,
            ),
            DashboardFilterDefinition(
                filter_id="region_filter",
                dataset_ref="category_breakdown",
                field_ref="dimension",
                data_type="TEXT",
                allowed_operators=(
                    DashboardFilterOperator.EQUALS,
                    DashboardFilterOperator.IN,
                    DashboardFilterOperator.NOT_IN,
                ),
            ),
        ),
        drilldowns=(
            DrillDownDefinition(
                drilldown_id="fin_profitability_dd",
                starting_dataset="category_breakdown",
                levels=("business_unit", "account_category", "transaction_category"),
                hierarchy_name="financial_account_hierarchy",
                required_cardinality=RelationshipCardinality.MANY_TO_ONE,
                expected_grain="transaction_line",
                max_depth=3,
            ),
        ),
        quality_requirements=(
            "Single currency or approved FX rates enforced by RBI-5.",
            "RBI-6 release eligibility cannot be hidden.",
        ),
        known_limitations=(
            "No Power BI/Tableau API integration or interactive frontend UI in RBI-9.",
        ),
    )


def _catalogue_only(
    *,
    dashboard_id: str,
    name: str,
    description: str,
    category: TemplateCategory,
    template_id: str,
    sensitivity: DataSensitivityLevel,
    limitations: tuple[str, ...],
) -> DashboardDefinition:
    return DashboardDefinition(
        dashboard_id=DashboardId(dashboard_id),
        name=name,
        description=description,
        category=category,
        business_purpose=description,
        intended_audience=("Management",),
        template_id=template_id,
        template_version="1.0.0",
        version="1.0.0",
        lifecycle_status=TemplateLifecycleStatus.DRAFT,
        readiness_status=TemplateReadinessStatus.CATALOGUE_ONLY,
        sensitivity=sensitivity,
        known_limitations=limitations
        + ("CATALOGUE_ONLY: detailed components and datasets not yet implemented.",),
    )


def build_initial_dashboard_catalogue() -> tuple[DashboardDefinition, ...]:
    """Return all 8 initial Workora dashboard catalogue definitions."""
    return (
        _catalogue_only(
            dashboard_id="dash_executive_management",
            name="Executive & Management Dashboard",
            description="Cross-domain management performance overview.",
            category=TemplateCategory.EXECUTIVE_MANAGEMENT,
            template_id="rbi_executive_management",
            sensitivity=DataSensitivityLevel.CONFIDENTIAL,
            limitations=("Requires upstream sales, finance, and operations definitions.",),
        ),
        _catalogue_only(
            dashboard_id="dash_sales_revenue",
            name="Sales & Revenue Dashboard",
            description="Sales trends, product/customer mix, discounts, and refunds.",
            category=TemplateCategory.SALES_REVENUE,
            template_id="rbi_sales_revenue",
            sensitivity=DataSensitivityLevel.CONFIDENTIAL,
            limitations=("Requires approved order/invoice/cash date basis.",),
        ),
        _finance_dashboard(),
        _catalogue_only(
            dashboard_id="dash_hr_workforce",
            name="HR & Workforce Analytics",
            description="Privacy-protected headcount, hiring, turnover, and tenure trends.",
            category=TemplateCategory.HR_WORKFORCE,
            template_id="rbi_hr_workforce",
            sensitivity=DataSensitivityLevel.RESTRICTED_PII,
            limitations=(
                "RESTRICTED_PII: k-anonymity suppression & restricted drill-down required.",
            ),
        ),
        _catalogue_only(
            dashboard_id="dash_customer_crm",
            name="Customer & CRM Analytics",
            description="Pipeline, win rate, cycle time, and observed historical retention.",
            category=TemplateCategory.CUSTOMER_CRM,
            template_id="rbi_customer_crm",
            sensitivity=DataSensitivityLevel.CONFIDENTIAL,
            limitations=("High duplicate risk; no predictive ML churn forecasting.",),
        ),
        _catalogue_only(
            dashboard_id="dash_inventory_supply_chain",
            name="Inventory & Supply Chain Dashboard",
            description="Stock snapshots, stockouts, turnover, and supplier delivery.",
            category=TemplateCategory.INVENTORY_SUPPLY_CHAIN,
            template_id="rbi_inventory_supply_chain",
            sensitivity=DataSensitivityLevel.INTERNAL,
            limitations=("Semi-additive snapshots; mixed UoM blocked without conversion.",),
        ),
        _catalogue_only(
            dashboard_id="dash_operations_productivity",
            name="Operations & Productivity Dashboard",
            description="Throughput, backlog, cycle time, SLA attainment, and rework.",
            category=TemplateCategory.OPERATIONS_PRODUCTIVITY,
            template_id="rbi_operations_productivity",
            sensitivity=DataSensitivityLevel.INTERNAL,
            limitations=("Timezone-consistent elapsed-hour SLA calendar required.",),
        ),
        _dq_dashboard(),
    )
