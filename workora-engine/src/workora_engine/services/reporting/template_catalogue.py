"""Initial 8-template catalogue for RBI-7 aligned with WORKORA-RBI-TEMPLATES-001.

Readiness honesty rule:
- T8 (Data Quality & Reconciliation) and T3 (Finance & Profitability) are BLUEPRINT_DEFINED.
- T1, T2, T4, T5, T6, T7 are CATALOGUE_ONLY.
- ZERO templates are marked PILOT_READY or PRODUCTION_READY until rendering (RBI-8+)
  and representative customer pilot validations are completed.
"""

from __future__ import annotations

from workora_engine.services.reporting.metric_models import CurrencyPolicyMode
from workora_engine.services.reporting.modelling_models import (
    RelationshipCardinality,
)
from workora_engine.services.reporting.reconciliation_models import ReleaseEligibility
from workora_engine.services.reporting.template_models import (
    DataSensitivityLevel,
    MetricReferenceStatus,
    ReportTemplateDefinition,
    SectionType,
    TemplateCategory,
    TemplateComplexity,
    TemplateDatasetRequirement,
    TemplateFieldRequirement,
    TemplateId,
    TemplateLifecycleStatus,
    TemplateMetricReference,
    TemplateModelRequirement,
    TemplateOutputRequirement,
    TemplateParameterSpec,
    TemplateReadinessStatus,
    TemplateRelationshipRequirement,
    TemplateSectionSpec,
)


def _build_t8_data_quality_reconciliation() -> ReportTemplateDefinition:
    """T8 — Data Quality & Reconciliation Report (Wave-1 BLUEPRINT_DEFINED)."""
    return ReportTemplateDefinition(
        template_id=TemplateId("rbi_data_quality_reconciliation"),
        name="Data Quality & Reconciliation Report",
        description=(
            "Summarises data completeness, validity, duplicates, record/control-total "
            "reconciliation, exceptions, and release eligibility across ingested datasets."
        ),
        category=TemplateCategory.DATA_QUALITY_RECONCILIATION,
        version="1.0.0",
        lifecycle_status=TemplateLifecycleStatus.APPROVED,
        readiness_status=TemplateReadinessStatus.BLUEPRINT_DEFINED,
        business_purpose=(
            "Establish whether underlying business datasets are complete, duplicate-checked, "
            "reconciled, and safe to consume for downstream reporting."
        ),
        intended_audience=("Finance Ops", "Data Operations", "Management"),
        business_outcomes=(
            "Visible data quality gaps and exception counts by severity",
            "Documented source-vs-target reconciliation differences and release status",
        ),
        reporting_use_cases=(
            "Pre-report readiness verification",
            "Monthly data consolidation quality audit",
        ),
        typical_source_datasets=(
            "E7 quality assessment outputs",
            "E6/RBI-6 reconciliation and duplicate reports",
            "E3/E4 ingestion and schema-drift summaries",
        ),
        expected_granularity="Dataset/execution and exception-record level",
        typical_reporting_periods=("WEEKLY", "MONTHLY", "AD_HOC"),
        expected_deliverables=(
            "Data quality summary specification",
            "Reconciliation and exception summary specification",
            "Methodology and limitation notes",
        ),
        required_data_categories=("data_quality_results", "reconciliation_results"),
        optional_data_categories=("schema_drift_logs", "dex9_exception_logs"),
        customisation_capabilities=(
            "Optional reporting period filter",
            "Optional exception severity threshold filter",
            "Optional schema drift section",
        ),
        complexity=TemplateComplexity.LOW,
        sensitivity=DataSensitivityLevel.INTERNAL,
        engine_dependencies=("E3", "E4", "E6", "E7", "RBI-1", "RBI-2", "RBI-6"),
        known_limitations=(
            "Format validity does not establish real-world business accuracy.",
            "Report rendering/export is deferred to RBI-8+; blueprint metadata only.",
        ),
        unsupported_conditions=(
            "Unstructured raw documents without prior DEX-6/DEX-9 validation",
            "Autonomous record deletion or correction",
        ),
        dataset_requirements=(
            TemplateDatasetRequirement(
                dataset_role="quality_summary",
                data_category="data_quality_results",
                mandatory=True,
                expected_grain="dataset_or_execution",
                fields=(
                    TemplateFieldRequirement("dataset_id", "TEXT", True, "Source dataset ID"),
                    TemplateFieldRequirement("record_count", "INTEGER", True, "Total rows"),
                    TemplateFieldRequirement("quality_status", "TEXT", True, "Quality gate state"),
                ),
            ),
            TemplateDatasetRequirement(
                dataset_role="reconciliation_summary",
                data_category="reconciliation_results",
                mandatory=True,
                expected_grain="reconciliation_run",
                fields=(
                    TemplateFieldRequirement("reconciliation_id", "TEXT", True, "Run identifier"),
                    TemplateFieldRequirement("outcome_status", "TEXT", True, "Outcome state"),
                ),
            ),
        ),
        model_requirement=TemplateModelRequirement(
            required_entities=(),
            expected_grain="dataset_or_execution",
            require_date_dimension=False,
        ),
        metric_references=(
            TemplateMetricReference(
                metric_name="completeness_rate",
                display_name="Completeness Rate",
                business_purpose="Share of expected mandatory fields populated.",
                status=MetricReferenceStatus.SUGGESTED,
                mandatory=False,
                clarification_note="Customer must confirm mandatory-field scope.",
            ),
            TemplateMetricReference(
                metric_name="reconciliation_match_rate",
                display_name="Reconciliation Match Rate",
                business_purpose="Share of records matched cleanly within approved policy.",
                status=MetricReferenceStatus.SUGGESTED,
                mandatory=False,
                clarification_note="Must bind to approved RBI-4 metric version before execution.",
            ),
        ),
        sections=(
            TemplateSectionSpec(
                section_id="exec_summary",
                section_type=SectionType.EXECUTIVE_SUMMARY,
                title="Executive Summary",
                description="Overall data readiness and release eligibility summary.",
                order=1,
                mandatory=True,
                dataset_dependencies=("quality_summary", "reconciliation_summary"),
            ),
            TemplateSectionSpec(
                section_id="data_quality",
                section_type=SectionType.DATA_QUALITY,
                title="Data Quality Dimensions",
                description="Completeness, validity, consistency, and uniqueness observations.",
                order=2,
                mandatory=True,
                dataset_dependencies=("quality_summary",),
            ),
            TemplateSectionSpec(
                section_id="recon_summary",
                section_type=SectionType.RECONCILIATION_SUMMARY,
                title="Reconciliation Summary",
                description="Source-to-target record and control-total reconciliation status.",
                order=3,
                mandatory=True,
                dataset_dependencies=("reconciliation_summary",),
            ),
            TemplateSectionSpec(
                section_id="exceptions",
                section_type=SectionType.EXCEPTION_SUMMARY,
                title="Exceptions & Required Actions",
                description="Unresolved exceptions grouped by severity and category.",
                order=4,
                mandatory=True,
                dataset_dependencies=("reconciliation_summary",),
            ),
            TemplateSectionSpec(
                section_id="methodology",
                section_type=SectionType.METHODOLOGY,
                title="Methodology & Caveats",
                description="Rule versions, tolerances, and format-vs-accuracy disclaimer.",
                order=5,
                mandatory=True,
            ),
        ),
        parameters=(
            TemplateParameterSpec("reporting_period", "STRING", True, "Period label"),
            TemplateParameterSpec("fiscal_year_start_month", "INTEGER", False, "1..12"),
            TemplateParameterSpec("min_exception_severity", "ENUM", False,
                                  allowed_values=("INFO", "WARNING", "ERROR", "CRITICAL")),
        ),
        output_requirement=TemplateOutputRequirement(
            expected_output_types=("SUMMARY_SPEC", "STRUCTURED_JSON"),
            required_release_eligibility=ReleaseEligibility.ELIGIBLE_WITH_WARNINGS,
            require_reconciliation_report=True,
            require_exception_report=True,
            require_methodology_section=True,
        ),
        requires_rbi5_calculations=False,
        requires_rbi6_reconciliation=True,
    )


def _build_t3_finance_profitability() -> ReportTemplateDefinition:
    """T3 — Finance & Profitability Dashboard (Wave-1 BLUEPRINT_DEFINED)."""
    return ReportTemplateDefinition(
        template_id=TemplateId("rbi_finance_profitability"),
        name="Finance & Profitability Dashboard",
        description=(
            "Financial blueprint covering revenues, costs, tax summaries, supplier spend, "
            "and margin analysis over validated ledgers or release-filtered DEX-9 bundles."
        ),
        category=TemplateCategory.FINANCE_PROFITABILITY,
        version="1.0.0",
        lifecycle_status=TemplateLifecycleStatus.APPROVED,
        readiness_status=TemplateReadinessStatus.BLUEPRINT_DEFINED,
        business_purpose=(
            "Track period revenues, costs, tax liabilities, and profitability across accounts, "
            "vendors, or cost centres with strict reconciliation and fan-out protection."
        ),
        intended_audience=("CFO", "Finance Manager", "Business Owner"),
        business_outcomes=(
            "Reconciled period financial summaries and variance views",
            "Transparent separation of approved vs. review-required invoice records",
        ),
        reporting_use_cases=(
            "Monthly profit-and-loss overview",
            "Supplier spend and invoice aging review",
        ),
        typical_source_datasets=(
            "GL/journal ledger exports (CSV/XLSX)",
            "DEX-9 invoice bundles (release-policy filtered)",
            "Optional budget/target and approved FX rate tables",
        ),
        expected_granularity="Invoice/transaction line level",
        typical_reporting_periods=("MONTHLY", "QUARTERLY", "FISCAL_YEAR"),
        expected_deliverables=(
            "Financial summary specification",
            "KPI overview and period comparison specification",
            "Reconciliation and exception summary",
        ),
        required_data_categories=("financial_transactions",),
        optional_data_categories=("vendor_master", "budget_targets", "fx_rates"),
        customisation_capabilities=(
            "Fiscal calendar start month",
            "Reporting currency (explicit FX table required for multi-currency)",
            "Optional budget comparison and vendor breakdown sections",
        ),
        complexity=TemplateComplexity.HIGH,
        sensitivity=DataSensitivityLevel.CONFIDENTIAL,
        engine_dependencies=("E5", "E6", "DEX-9", "RBI-1", "RBI-3", "RBI-4", "RBI-5", "RBI-6"),
        known_limitations=(
            "Excludes FX translation unless an authorised FX rate mapping is supplied.",
            "Does not automate intercompany eliminations or statutory accounting compliance.",
            "Report rendering/export is deferred to RBI-8+; blueprint metadata only.",
        ),
        unsupported_conditions=(
            "Mixed currencies without explicit FX policy",
            "Unresolved REVIEW_REQUIRED or FAILED DEX-9 invoices blended into totals",
            "Unsafe many-to-many header/line/payment joins",
        ),
        dataset_requirements=(
            TemplateDatasetRequirement(
                dataset_role="ledger_transactions",
                data_category="financial_transactions",
                mandatory=True,
                expected_grain="transaction_line",
                fields=(
                    TemplateFieldRequirement("txn_id", "IDENTIFIER", True, "Transaction ID"),
                    TemplateFieldRequirement("posting_date", "DATE", True, "Posting date"),
                    TemplateFieldRequirement("amount", "DECIMAL", True, "Signed amount"),
                    TemplateFieldRequirement("currency", "TEXT", True, "ISO currency code"),
                    TemplateFieldRequirement("account", "TEXT", False, "Account/category"),
                ),
            ),
            TemplateDatasetRequirement(
                dataset_role="vendor_master",
                data_category="vendor_master",
                mandatory=False,
                expected_grain="vendor",
                fields=(
                    TemplateFieldRequirement("vendor_id", "IDENTIFIER", True, "Vendor ID"),
                    TemplateFieldRequirement("vendor_name", "TEXT", True, "Vendor name"),
                ),
            ),
        ),
        model_requirement=TemplateModelRequirement(
            required_fact_names=("ledger_transactions",),
            required_relationships=(
                TemplateRelationshipRequirement(
                    left_entity="ledger_transactions",
                    right_entity="vendor_master",
                    expected_cardinality=RelationshipCardinality.MANY_TO_ONE,
                    mandatory=False,
                ),
            ),
            expected_grain="transaction_line",
            require_date_dimension=True,
        ),
        metric_references=(
            TemplateMetricReference(
                metric_name="net_revenue",
                display_name="Net Revenue",
                business_purpose="Period revenue per customer-approved tax/discount/refund policy.",
                required_currency_mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED,
                mandatory=True,
                status=MetricReferenceStatus.SUGGESTED,
                clarification_note=(
                    "Customer must approve inclusion/exclusion of taxes, discounts, and refunds."
                ),
            ),
            TemplateMetricReference(
                metric_name="gross_profit",
                display_name="Gross Profit",
                business_purpose="Net revenue less approved cost-of-goods-sold definition.",
                required_currency_mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED,
                mandatory=False,
                status=MetricReferenceStatus.SUGGESTED,
                clarification_note="Requires approved COGS metric definition in RBI-4.",
            ),
        ),
        sections=(
            TemplateSectionSpec(
                section_id="exec_summary",
                section_type=SectionType.EXECUTIVE_SUMMARY,
                title="Executive Summary",
                description="High-level period financial summary and key callouts.",
                order=1,
                mandatory=True,
            ),
            TemplateSectionSpec(
                section_id="kpi_overview",
                section_type=SectionType.KPI_OVERVIEW,
                title="Financial KPI Overview",
                description="Approved financial KPIs for the reporting period.",
                order=2,
                mandatory=True,
                metric_dependencies=("net_revenue",),
            ),
            TemplateSectionSpec(
                section_id="financial_summary",
                section_type=SectionType.FINANCIAL_SUMMARY,
                title="Revenue, Cost & Margin Summary",
                description="Breakdown of approved revenue, cost, and profitability figures.",
                order=3,
                mandatory=True,
                dataset_dependencies=("ledger_transactions",),
            ),
            TemplateSectionSpec(
                section_id="period_comparison",
                section_type=SectionType.PERIOD_COMPARISON,
                title="Period-over-Period Comparison",
                description="Comparison against prior complete period or approved budget.",
                order=4,
                mandatory=False,
            ),
            TemplateSectionSpec(
                section_id="recon_summary",
                section_type=SectionType.RECONCILIATION_SUMMARY,
                title="Reconciliation & Release Status",
                description="Control-total checks and RBI-6 release eligibility.",
                order=5,
                mandatory=True,
            ),
            TemplateSectionSpec(
                section_id="methodology",
                section_type=SectionType.METHODOLOGY,
                title="Accounting Basis & Assumptions",
                description="Pinned metric definitions, rounding, currency, and fiscal rules.",
                order=6,
                mandatory=True,
            ),
        ),
        parameters=(
            TemplateParameterSpec("reporting_period", "STRING", True, "Period label"),
            TemplateParameterSpec("fiscal_year_start_month", "INTEGER", False, "1..12"),
            TemplateParameterSpec("reporting_currency", "CURRENCY", True, "3-letter ISO code"),
            TemplateParameterSpec("include_budget_comparison", "BOOL", False),
        ),
        output_requirement=TemplateOutputRequirement(
            expected_output_types=("SUMMARY_SPEC", "STRUCTURED_JSON"),
            required_release_eligibility=ReleaseEligibility.ELIGIBLE_WITH_WARNINGS,
            require_reconciliation_report=True,
            require_exception_report=True,
            require_methodology_section=True,
        ),
        requires_rbi5_calculations=True,
        requires_rbi6_reconciliation=True,
    )


def _catalogue_only(
    *,
    template_id: str,
    name: str,
    description: str,
    category: TemplateCategory,
    business_purpose: str,
    intended_audience: tuple[str, ...],
    business_outcomes: tuple[str, ...],
    typical_source_datasets: tuple[str, ...],
    expected_granularity: str,
    typical_reporting_periods: tuple[str, ...],
    required_data_categories: tuple[str, ...],
    optional_data_categories: tuple[str, ...],
    complexity: TemplateComplexity,
    sensitivity: DataSensitivityLevel,
    engine_dependencies: tuple[str, ...],
    known_limitations: tuple[str, ...],
    unsupported_conditions: tuple[str, ...],
) -> ReportTemplateDefinition:
    return ReportTemplateDefinition(
        template_id=TemplateId(template_id),
        name=name,
        description=description,
        category=category,
        version="1.0.0",
        lifecycle_status=TemplateLifecycleStatus.DRAFT,
        readiness_status=TemplateReadinessStatus.CATALOGUE_ONLY,
        business_purpose=business_purpose,
        intended_audience=intended_audience,
        business_outcomes=business_outcomes,
        reporting_use_cases=(description,),
        typical_source_datasets=typical_source_datasets,
        expected_granularity=expected_granularity,
        typical_reporting_periods=typical_reporting_periods,
        expected_deliverables=("Blueprint definition pending future milestone",),
        required_data_categories=required_data_categories,
        optional_data_categories=optional_data_categories,
        customisation_capabilities=("Pending detailed blueprint definition",),
        complexity=complexity,
        sensitivity=sensitivity,
        engine_dependencies=engine_dependencies,
        known_limitations=known_limitations + (
            "CATALOGUE_ONLY: detailed model, metric, and section specs not yet implemented.",
        ),
        unsupported_conditions=unsupported_conditions + (
            "Not approved for customer execution or delivery.",
        ),
    )


def build_initial_template_catalogue() -> tuple[ReportTemplateDefinition, ...]:
    """Return all 8 initial Workora reporting template catalogue entries."""
    return (
        _catalogue_only(
            template_id="rbi_executive_management",
            name="Executive & Management Dashboard",
            description=(
                "Consolidated management view across revenue, costs, margins, and operational "
                "indicators versus prior period and approved targets."
            ),
            category=TemplateCategory.EXECUTIVE_MANAGEMENT,
            business_purpose="Provide leadership with reconciled cross-domain performance views.",
            intended_audience=("CEO", "Executive Team", "Board"),
            business_outcomes=("Single management summary once upstream domains are defined",),
            typical_source_datasets=("Conformed Sales, Finance, and Operations datasets",),
            expected_granularity="Period summary by business unit/entity",
            typical_reporting_periods=("MONTHLY", "QUARTERLY", "FISCAL_YEAR"),
            required_data_categories=("financial_summary", "operational_summary"),
            optional_data_categories=("budget_targets", "workforce_summary"),
            complexity=TemplateComplexity.HIGH,
            sensitivity=DataSensitivityLevel.CONFIDENTIAL,
            engine_dependencies=("RBI-3", "RBI-4", "RBI-5", "RBI-6"),
            known_limitations=("No automated intercompany eliminations.",),
            unsupported_conditions=("Cross-department KPI harmonization without sign-off",),
        ),
        _catalogue_only(
            template_id="rbi_sales_revenue",
            name="Sales & Revenue Dashboard",
            description=(
                "Order and sales analysis covering revenue trends, product/customer mix, "
                "discounts, refunds, and period-over-period growth."
            ),
            category=TemplateCategory.SALES_REVENUE,
            business_purpose="Monitor sales performance and revenue leakage drivers.",
            intended_audience=("Head of Sales", "Revenue Ops", "Management"),
            business_outcomes=("Reconciled sales breakdown by period, product, and region",),
            typical_source_datasets=("Sales order lines", "Returns/credit notes", "Product master"),
            expected_granularity="Order/invoice line item",
            typical_reporting_periods=("WEEKLY", "MONTHLY", "QUARTERLY"),
            required_data_categories=("sales_transactions",),
            optional_data_categories=("returns", "customer_master", "targets"),
            complexity=TemplateComplexity.MEDIUM,
            sensitivity=DataSensitivityLevel.CONFIDENTIAL,
            engine_dependencies=("E5", "RBI-3", "RBI-4", "RBI-5", "RBI-6"),
            known_limitations=("Requires clarity on order date vs. invoice date vs. cash date.",),
            unsupported_conditions=("Mixed currencies without approved FX table",),
        ),
        _build_t3_finance_profitability(),
        _catalogue_only(
            template_id="rbi_hr_workforce",
            name="HR & Workforce Analytics",
            description=(
                "Periodic workforce analytics covering headcount, hiring, turnover, tenure, "
                "absence, and overtime trends."
            ),
            category=TemplateCategory.HR_WORKFORCE,
            business_purpose="Track workforce stability and capacity trends safely.",
            intended_audience=("HR Lead", "People Ops", "Executive Team"),
            business_outcomes=("Privacy-protected aggregated workforce indicators",),
            typical_source_datasets=("Periodic employee snapshots", "Attendance/overtime logs"),
            expected_granularity="Employee-period snapshot",
            typical_reporting_periods=("MONTHLY", "QUARTERLY"),
            required_data_categories=("employee_snapshots",),
            optional_data_categories=("absence_records", "compensation_bands"),
            complexity=TemplateComplexity.HIGH,
            sensitivity=DataSensitivityLevel.RESTRICTED_PII,
            engine_dependencies=("E4", "E5", "RBI-3", "RBI-4", "RBI-6"),
            known_limitations=(
                "RESTRICTED_PII: requires k-anonymity small-cell suppression before delivery.",
                "Headcount is semi-additive (cannot sum snapshots across months).",
            ),
            unsupported_conditions=("Exposure of individual employee records or raw salaries",),
        ),
        _catalogue_only(
            template_id="rbi_customer_crm",
            name="Customer & CRM Analytics",
            description=(
                "Pipeline funnel, win rates, cycle times, customer retention, and observed "
                "historical cohort analysis."
            ),
            category=TemplateCategory.CUSTOMER_CRM,
            business_purpose="Understand acquisition, retention, and sales pipeline health.",
            intended_audience=("Sales Ops", "Customer Success", "Marketing"),
            business_outcomes=("Deduplicated customer and pipeline summaries",),
            typical_source_datasets=("CRM opportunities/deals", "Customer master"),
            expected_granularity="Opportunity/deal and customer level",
            typical_reporting_periods=("MONTHLY", "QUARTERLY"),
            required_data_categories=("crm_opportunities",),
            optional_data_categories=("customer_tickets", "lead_sources"),
            complexity=TemplateComplexity.HIGH,
            sensitivity=DataSensitivityLevel.CONFIDENTIAL,
            engine_dependencies=("E5", "E6", "RBI-3", "RBI-4", "RBI-6"),
            known_limitations=(
                "High duplicate/fuzzy-match risk in CRM exports.",
                "No predictive ML churn or LTV forecasting.",
            ),
            unsupported_conditions=("Historical funnel conversion without stage-history logs",),
        ),
        _catalogue_only(
            template_id="rbi_inventory_supply_chain",
            name="Inventory & Supply Chain Dashboard",
            description=(
                "Stock-on-hand snapshots, stockouts, turnover, aging stock, and supplier "
                "delivery performance."
            ),
            category=TemplateCategory.INVENTORY_SUPPLY_CHAIN,
            business_purpose="Improve stock visibility and supplier reliability.",
            intended_audience=("Supply Chain Manager", "Operations", "Procurement"),
            business_outcomes=("Reconciled stock and supplier delivery indicators",),
            typical_source_datasets=("Inventory snapshots", "Purchase orders", "Receipts"),
            expected_granularity="SKU-warehouse-period snapshot and PO line",
            typical_reporting_periods=("WEEKLY", "MONTHLY"),
            required_data_categories=("inventory_snapshots", "stock_movements"),
            optional_data_categories=("purchase_orders", "supplier_master"),
            complexity=TemplateComplexity.MEDIUM,
            sensitivity=DataSensitivityLevel.INTERNAL,
            engine_dependencies=("E5", "RBI-3", "RBI-4", "RBI-6"),
            known_limitations=(
                "Stock snapshots are semi-additive and cannot be summed over time.",
            ),
            unsupported_conditions=("Mixed units of measure without approved conversion table",),
        ),
        _catalogue_only(
            template_id="rbi_operations_productivity",
            name="Operations & Productivity Dashboard",
            description=(
                "Operational throughput, backlog, cycle time, SLA attainment, and rework "
                "analysis across teams and queues."
            ),
            category=TemplateCategory.OPERATIONS_PRODUCTIVITY,
            business_purpose="Identify operational bottlenecks and SLA risk areas.",
            intended_audience=("COO", "Operations Manager", "Team Leads"),
            business_outcomes=("Cycle-time, backlog, and SLA visibility",),
            typical_source_datasets=("Tickets/tasks/workflow event logs",),
            expected_granularity="Task/event level",
            typical_reporting_periods=("WEEKLY", "MONTHLY"),
            required_data_categories=("operational_events",),
            optional_data_categories=("capacity_hours",),
            complexity=TemplateComplexity.MEDIUM,
            sensitivity=DataSensitivityLevel.INTERNAL,
            engine_dependencies=("E5", "E6", "RBI-3", "RBI-4", "RBI-6"),
            known_limitations=("Requires consistent timezone handling for elapsed-hour SLAs.",),
            unsupported_conditions=("Business-hours SLA math without holiday calendar input",),
        ),
        _build_t8_data_quality_reconciliation(),
    )
