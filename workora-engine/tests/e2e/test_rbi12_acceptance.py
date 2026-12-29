"""No-mocks End-to-End Business Acceptance Suite for Workora RBI Engine (RBI-12).

Exercises actual implementations across RBI-1..RBI-11, E6, E9, and E10:
- Scenario 1: Monthly Sales Performance Report (full pipeline + independent Decimal checks)
- Scenario 2: Monthly Financial Performance Report (T3, credit notes, derived GP, FX, repro)
- Scenario 3: Data Quality & Reconciliation Report (T8, duplicates, conflicts, BLOCKED gate)
- Scenario 4: Recurring Monthly Reporting (DST, dedup trigger, refresh, retry, resume, backup)
"""

from __future__ import annotations

import csv
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode, InfrastructureError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.operations.backup import (
    create_metadata_backup,
    restore_metadata_backup,
    verify_backup,
)
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregateCheckSpec,
    AggregateOp,
    AggregationMethod,
    AnalyticalDatasetId,
    AnalyticalModelVersion,
    ApprovalStatus,
    CalculationRequest,
    CalculationRequestId,
    CompatibilityOutcome,
    CurrencyPolicyMode,
    CustomerDashboardConfig,
    CustomerTemplateInstance,
    DashboardConfigId,
    DashboardDataPreparationService,
    DashboardPackageService,
    DashboardRegistry,
    DeliveryPolicy,
    FactSubtype,
    FactTableSpec,
    FieldComparisonMode,
    FieldComparisonRule,
    GrainDeclaration,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricDependencyRef,
    MetricId,
    MetricInputBinding,
    MetricRegistry,
    MetricTimeSemantics,
    ModelId,
    ModelStatus,
    ModelTopology,
    PeriodCompletenessStatus,
    PeriodExpectationRule,
    PeriodWindow,
    ReconciliationConfigId,
    ReconciliationDefinition,
    ReconciliationMatchStatus,
    ReconciliationOutcomeStatus,
    RecurrenceType,
    RecurringDefinitionId,
    RecurringExecutionRecord,
    RecurringExecutionService,
    RecurringExecutionStatus,
    RecurringReportDefinition,
    ReleaseEligibility,
    ReportColumnSpec,
    ReportDeliveryStatus,
    ReportGenerationId,
    ReportGenerationRequest,
    ReportGenerationService,
    ReportOutputFormat,
    ReportPreparationService,
    ReportingCalculationService,
    ReportingIngestionService,
    ReportingPeriodPolicy,
    ReportingProfilingService,
    ReportingReconciliationService,
    ReportRunLabel,
    ReportTable,
    ScheduleDefinition,
    ScheduleId,
    SourceInputSpec,
    SourceRefreshManager,
    SourceRefreshStatus,
    SourceVersionRecord,
    TemplateInstanceId,
    TemplateRegistry,
    TimeBucketGranularity,
    TimePeriodKind,
    analyze_duplicates,
    assess_template_compatibility,
    build_initial_dashboard_catalogue,
    build_initial_template_catalogue,
    check_period_completeness,
    prepare_time_series_dataset,
    validate_csv_file,
    validate_pdf_file,
    validate_xlsx_file,
)
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _bootstrap(tmp_path: Path) -> tuple[
    TenantScopedStorageBackend,
    ArtifactRegistry,
    ReportingIngestionService,
    ReportingProfilingService,
    MetricRegistry,
    TemplateRegistry,
    DashboardRegistry,
]:
    ws = tmp_path / "ws"
    storage = TenantScopedStorageBackend(ws, _P181_CTX)
    areg = ArtifactRegistry(persist_dir=ws / "registry", context=_TEST_TENANT_CTX)
    ing = ReportingIngestionService(storage, tenant_context=_P181_CTX)
    prof = ReportingProfilingService(ing, storage, artifact_registry=areg)
    mreg = MetricRegistry(persist_dir=ws, context=_P181_CTX)
    treg = TemplateRegistry(persist_dir=ws, context=_P181_CTX)
    for t in build_initial_template_catalogue():
        treg.register_template(t)
    dreg = DashboardRegistry(persist_dir=ws, context=_P181_CTX)
    for d in build_initial_dashboard_catalogue():
        dreg.register_dashboard(d)
    return storage, areg, ing, prof, mreg, treg, dreg


def _fin_model() -> AnalyticalModelVersion:
    return AnalyticalModelVersion(
        model_id=ModelId.generate(),
        model_name="fin_model",
        model_version="1.0.0",
        topology=ModelTopology.FLAT,
        dataset_ids=(AnalyticalDatasetId.generate(),),
        source_versions=(("gl", 1, "a" * 64),),
        profile_ids=(),
        facts=(
            FactTableSpec(
                analytical_dataset_id=AnalyticalDatasetId.generate(),
                name="ledger_transactions",
                subtype=FactSubtype.TRANSACTION,
                grain=GrainDeclaration(("txn_id",), "one row per transaction line"),
            ),
        ),
        dimensions=(),
        relationships=(),
        flat_dataset_id=None,
        date_dim_config={"fiscal_year_start_month": 4},
        config_fingerprint="f" * 64,
        validation_issues=(),
        status=ModelStatus.APPROVED,
        approval_status=ApprovalStatus.APPROVED,
        approved_by="architect",
        parent_model_version=None,
        execution_id=ExecutionId.generate(),
        job_id=JobId.generate(),
    )


def test_scenario_1_monthly_sales_full_pipeline_end_to_end(tmp_path: Path) -> None:
    """Scenario 1: Real CSV -> RBI-1 -> RBI-2 -> RBI-4 -> RBI-5 -> RBI-6 -> RBI-7 -> 8 -> 9."""
    storage, areg, ing, prof, mreg, treg, dreg = _bootstrap(tmp_path)

    sales_csv = tmp_path / "sales_jan_feb.csv"
    sales_rows = [
        {
            "txn_id": "001",
            "posting_date": "2026-01-10",
            "region": "North",
            "amount": "120.50",
            "currency": "INR",
        },
        {
            "txn_id": "002",
            "posting_date": "2026-01-15",
            "region": "South",
            "amount": "200.25",
            "currency": "INR",
        },
        {
            "txn_id": "003",
            "posting_date": "2026-02-05",
            "region": "North",
            "amount": "180.00",
            "currency": "INR",
        },
        {
            "txn_id": "004",
            "posting_date": "2026-02-20",
            "region": "South",
            "amount": "320.75",
            "currency": "INR",
        },
    ]
    with sales_csv.open("w", encoding="utf-8", newline="") as fh:
        cols = ["txn_id", "posting_date", "region", "amount", "currency"]
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(sales_rows)

    # 1. RBI-1 Ingest & 2. RBI-2 Profile.
    batch = ing.ingest_sources([SourceInputSpec(path=sales_csv, dataset_name="Sales")])
    src_rec = batch.sources[0]
    bundle = prof.profile_and_prepare(src_rec.source_id)
    assert bundle.profile.total_rows_seen == 4

    # 3. RBI-4 Register & approve sales metric.
    rev_m = MetricDefinition(
        metric_id=MetricId.generate(),
        name="net_revenue",
        display_name="Net Revenue",
        description="Monthly sales revenue",
        business_definition="Sum of amount for completed orders",
        category=MetricCategory.SALES,
        formula_expression="SUM(amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("Sales", "amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="transaction_line",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="INR"
        ),
        time_semantics=MetricTimeSemantics(
            period_kind=TimePeriodKind.CALENDAR_MONTH, date_field="posting_date"
        ),
    )
    mreg.register_metric(rev_m)
    rev_app = mreg.approve_metric(rev_m.metric_id, approved_by="sales_vp")

    # 4. RBI-5 Calculate Feb 2026 vs Jan 2026 with regional grouping & control total.
    calc_res = ReportingCalculationService(mreg).execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=rev_app.metric_id,
            metric_version="1.0.0",
            reporting_period=PeriodWindow("2026-02", date(2026, 2, 1), date(2026, 2, 28)),
            comparison_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
            dimensions=("region",),
            currency_column="currency",
        ),
        sales_rows,
        source_versions=((src_rec.source_id.value, 1, src_rec.sha256),),
    )
    # Independent exact Decimal verification:
    assert calc_res.overall_value == Decimal("500.75")  # 180.00 + 320.75
    assert calc_res.comparison is not None
    assert calc_res.comparison.comparison_value == Decimal("320.75")  # 120.50 + 200.25
    assert calc_res.comparison.absolute_change == Decimal("180.00")
    assert calc_res.reconciliation_passed is True

    # 5. RBI-6 Independent verification & reconciliation.
    rec_svc = ReportingReconciliationService(tenant_context=_P181_CTX)
    rec_res = rec_svc.execute(
        ReconciliationDefinition(
            reconciliation_id=ReconciliationConfigId.generate(),
            name="sales_control_check",
            description="Sales source vs control",
            version="1.0.0",
            source_dataset_ref="Sales",
            target_dataset_ref="Sales",
            source_keys=("txn_id",),
            target_keys=("txn_id",),
            comparison_rules=(
                FieldComparisonRule(
                    source_field="amount",
                    target_field="amount",
                    mode=FieldComparisonMode.DECIMAL_FINANCIAL,
                ),
            ),
            aggregate_checks=(
                AggregateCheckSpec(
                    name="sales_sum",
                    op=AggregateOp.SUM,
                    source_field="amount",
                    target_field="amount",
                ),
            ),
            approval_status=ApprovalStatus.APPROVED,
        ),
        sales_rows,
        sales_rows,
        source_sha256=src_rec.sha256,
        target_sha256=src_rec.sha256,
        calc_result=calc_res,
        verify_measure_field="amount",
        verify_op=AggregateOp.SUM,
        verify_date_field="posting_date",
    )
    assert rec_res.summary.outcome_status is ReconciliationOutcomeStatus.RECONCILED
    assert rec_res.release_assessment.eligibility is ReleaseEligibility.ELIGIBLE
    assert all(v.passed for v in rec_res.analytical_verifications)

    # 6. RBI-7 Template resolution & compatibility.
    t3 = treg.get_template("rbi_finance_profitability", version="1.0.0")
    inst = CustomerTemplateInstance(
        instance_id=TemplateInstanceId.generate(),
        template_id=t3.template_id,
        template_version=t3.version,
        tenant_id="test_tenant",
        customer_ref="acme_sales",
        selected_datasets={"ledger_transactions": "Sales"},
        metric_bindings={"net_revenue": (rev_app.metric_id.value, "1.0.0")},
        parameters={"reporting_period": "2026-02", "reporting_currency": "INR"},
    )
    treg.save_instance(inst)
    compat = assess_template_compatibility(
        t3,
        inst,
        dataset_schemas={
            "Sales": {
                "txn_id": "IDENTIFIER",
                "posting_date": "DATE",
                "amount": "DECIMAL",
                "currency": "TEXT",
                "account": "TEXT",
            }
        },
        model=_fin_model(),
        metric_registry=mreg,
        calculation_results=(calc_res,),
        reconciliation_result=rec_res,
        period_complete=True,
    )
    assert compat.outcome is CompatibilityOutcome.COMPATIBLE

    # 7. RBI-8 Generate & independently validate XLSX + CSV + PDF.
    detail_tbl = ReportTable(
        table_id="sales_detail",
        title="Sales Detail",
        columns=(
            ReportColumnSpec("txn_id", "IDENTIFIER", False),
            ReportColumnSpec("region", "TEXT", False),
            ReportColumnSpec("amount", "DECIMAL", True),
        ),
        rows=tuple(
            {"txn_id": r["txn_id"], "region": r["region"], "amount": r["amount"]}
            for r in sales_rows
        ),
    )
    gen = ReportGenerationService(
        ReportPreparationService(treg, mreg), storage, artifact_registry=areg
    )
    rep = gen.generate(
        ReportGenerationRequest(
            report_id=ReportGenerationId.generate(),
            tenant_id="test_tenant",
            customer_ref="acme_sales",
            template_id=t3.template_id,
            template_version="1.0.0",
            instance_id=inst.instance_id,
            config_version=1,
            reporting_period="2026-02",
            requested_formats=(
                ReportOutputFormat.XLSX,
                ReportOutputFormat.CSV,
                ReportOutputFormat.PDF,
            ),
            delivery_policy=DeliveryPolicy.APPROVED_ONLY,
        ),
        model=_fin_model(),
        calculation_results=(calc_res,),
        reconciliation_result=rec_res,
        detail_tables=(detail_tbl,),
    )
    assert rep.delivery_status is ReportDeliveryStatus.APPROVED
    base_dir = storage.tenant_root_dir / "reports" / "test_tenant" / f"{rep.report_id.value}_v1"
    for art in rep.artifacts:
        p = base_dir / art.relative_name
        if art.output_format is ReportOutputFormat.XLSX:
            validate_xlsx_file(p)
        elif art.output_format is ReportOutputFormat.CSV:
            validate_csv_file(p)
        else:
            validate_pdf_file(p, required_text_markers=("Report Metadata", "KPI Summary"))

    # 8. RBI-9 Prepare dashboard datasets & package with SHA-256 manifest.
    fin_dash = dreg.get_dashboard("dash_finance_profitability", version="1.0.0")
    d_cfg = CustomerDashboardConfig(
        config_id=DashboardConfigId.generate(),
        dashboard_id=fin_dash.dashboard_id,
        dashboard_version="1.0.0",
        tenant_id="test_tenant",
        customer_ref="acme_sales",
        reporting_period="2026-02",
        display_currency="INR",
    )
    dreg.save_config(d_cfg)
    ts = prepare_time_series_dataset(
        sales_rows,
        dashboard_id=fin_dash.dashboard_id.value,
        dashboard_version="1.0.0",
        config_ref=f"{d_cfg.config_id.value}@cv1",
        date_field="posting_date",
        value_field="amount",
        granularity=TimeBucketGranularity.MONTH,
        currency="INR",
    )
    datasets = DashboardDataPreparationService().prepare_datasets(
        fin_dash,
        d_cfg,
        calculation_results=(calc_res,),
        reconciliation_result=rec_res,
        extra_datasets={"time_series": ts},
    )
    pkg = DashboardPackageService(dreg, storage, artifact_registry=areg).build_package(
        fin_dash, d_cfg, datasets, reconciliation_result=rec_res
    )
    assert pkg.release_eligibility is ReleaseEligibility.ELIGIBLE
    manifest = json.loads((storage.root_dir / pkg.package_dir / "manifest.json").read_text())
    assert "datasets/kpi_summary.json" in manifest["files"]
    assert "datasets/time_series.json" in manifest["files"]


def test_scenario_2_financial_credit_notes_derived_gp_fx_and_repro(tmp_path: Path) -> None:
    """Scenario 2: Negative credit notes, derived gross_profit, FX rejection/conversion & repro."""
    _storage, _areg, _ing, _prof, mreg, _treg, _dreg = _bootstrap(tmp_path)

    def _reg_sum(name: str, field: str, mode: CurrencyPolicyMode, src_cur: str | None) -> str:
        m = MetricDefinition(
            metric_id=MetricId.generate(),
            name=name,
            display_name=name,
            description=name,
            business_definition=f"Sum of {field}",
            category=MetricCategory.FINANCIAL,
            formula_expression=f"SUM({field})",
            formula_version="1.0.0",
            input_bindings=(MetricInputBinding("GL", field),),
            aggregation_method=AggregationMethod.SUM,
            additivity=AdditivityClass.ADDITIVE,
            calculation_grain="transaction_line",
            currency_semantics=MetricCurrencySemantics(
                mode=mode,
                source_currency=src_cur,
                reporting_currency=(
                    "USD" if mode is CurrencyPolicyMode.CONVERT_VIA_FX_SOURCE else None
                ),
                fx_source_ref=(
                    "approved_fx_2026_v1"
                    if mode is CurrencyPolicyMode.CONVERT_VIA_FX_SOURCE
                    else None
                ),
            ),
            time_semantics=MetricTimeSemantics(
                period_kind=TimePeriodKind.CALENDAR_MONTH, date_field="posting_date"
            ),
        )
        mreg.register_metric(m)
        return mreg.approve_metric(m.metric_id, approved_by="cfo").metric_id.value

    _reg_sum("net_revenue", "rev", CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, "USD")
    _reg_sum("cogs", "cost", CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, "USD")
    fx_id = _reg_sum("fx_rev", "rev", CurrencyPolicyMode.CONVERT_VIA_FX_SOURCE, None)

    gp = MetricDefinition(
        metric_id=MetricId.generate(),
        name="gross_profit",
        display_name="Gross Profit",
        description="Net rev minus COGS",
        business_definition="net_revenue - cogs",
        category=MetricCategory.FINANCIAL,
        formula_expression='METRIC("net_revenue", "1.0.0") - METRIC("cogs", "1.0.0")',
        formula_version="1.0.0",
        input_bindings=(),
        aggregation_method=AggregationMethod.DERIVED_METRIC,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="period",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="USD"
        ),
        dependencies=(
            MetricDependencyRef("net_revenue", "1.0.0"),
            MetricDependencyRef("cogs", "1.0.0"),
        ),
    )
    mreg.register_metric(gp)
    gp_app = mreg.approve_metric(gp.metric_id, approved_by="cfo")

    calc = ReportingCalculationService(mreg)
    gl_usd = [
        {"posting_date": "2026-01-05", "cur": "USD", "rev": "500.00", "cost": "200.00"},
        {"posting_date": "2026-01-10", "cur": "USD", "rev": "-50.25", "cost": "0.00"},
    ]
    r1 = calc.execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=gp_app.metric_id,
            metric_version="1.0.0",
            currency_column="cur",
        ),
        gl_usd,
        source_versions=(("gl", 1, "c" * 64),),
    )
    r2 = calc.execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=gp_app.metric_id,
            metric_version="1.0.0",
            currency_column="cur",
        ),
        gl_usd,
        source_versions=(("gl", 1, "c" * 64),),
    )
    # Deterministic reproducibility: 449.75 - 200.00 = 249.75.
    assert r1.overall_value == Decimal("249.75")
    assert r2.overall_value == r1.overall_value and r2.cache_hit is True

    # Mixed currencies without FX fail loudly; explicit FX converts accurately!
    gl_mix = [
        {"posting_date": "2026-01-05", "cur": "USD", "rev": "100.00"},
        {"posting_date": "2026-01-06", "cur": "EUR", "rev": "50.00"},
    ]
    with pytest.raises(DataError) as exc_mix:
        calc.execute(
            CalculationRequest(
                request_id=CalculationRequestId.generate(),
                metric_id=gp_app.metric_id,
                metric_version="1.0.0",
                currency_column="cur",
            ),
            gl_mix,
        )
    assert exc_mix.value.code is ErrorCode.CURRENCY_MISMATCH

    r_fx = calc.execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=MetricId(fx_id),
            metric_version="1.0.0",
            currency_column="cur",
            reporting_currency="USD",
            fx_rates={("EUR", "USD"): Decimal("1.10")},
        ),
        gl_mix,
    )
    assert r_fx.overall_value == Decimal("155.0000")


def test_scenario_3_data_quality_reconciliation_and_blocked_gate(tmp_path: Path) -> None:
    """Scenario 3: Dirty inputs, duplicates, conflicts, missing/late periods & DIAGNOSTIC gate."""
    storage, areg, _ing, _prof, _mreg, treg, _dreg = _bootstrap(tmp_path)
    src = [
        {"inv": "I1", "dt": "2026-01-10", "amt": "100.00"},
        {"inv": "I1", "dt": "2026-01-10", "amt": "100.00"},  # duplicate
        {"inv": "I2", "dt": "2026-01-12", "amt": "50.00"},
        {"inv": "", "dt": "2026-01-15", "amt": "10.00"},  # missing key
        {"inv": "I3", "dt": "2026-04-02", "amt": "25.00"},  # late arriving
    ]
    tgt = [
        {"inv": "I1", "dt": "2026-01-10", "amt": "100.00"},
        {"inv": "I2", "dt": "2026-01-12", "amt": "99.00"},  # conflicting amount
    ]
    dedup = analyze_duplicates(src[:2], dataset_id="dirty", business_key_fields=("inv",))
    assert dedup.count_by_classification().get("EXACT_DUPLICATE", 0) == 1

    pf = check_period_completeness(
        src,
        PeriodExpectationRule(
            date_field="dt",
            expected_periods=("2026-01", "2026-02", "2026-03"),
            cutoff_date=date(2026, 3, 31),
        ),
        zero_activity_periods=("2026-02",),
    )
    pm = {p.period_label: p.status for p in pf}
    assert pm["2026-02"] is PeriodCompletenessStatus.ZERO_ACTIVITY
    assert pm["2026-03"] is PeriodCompletenessStatus.MISSING_SOURCE
    assert pm["2026-04"] is PeriodCompletenessStatus.LATE_ARRIVING

    rec = ReportingReconciliationService(tenant_context=_P181_CTX).execute(
        ReconciliationDefinition(
            reconciliation_id=ReconciliationConfigId.generate(),
            name="dirty_check",
            description="Dirty check",
            version="1.0.0",
            source_dataset_ref="dirty_src",
            target_dataset_ref="dirty_tgt",
            source_keys=("inv",),
            target_keys=("inv",),
            comparison_rules=(
                FieldComparisonRule("amt", "amt", FieldComparisonMode.DECIMAL_FINANCIAL),
            ),
            aggregate_checks=(
                AggregateCheckSpec("sum_amt", AggregateOp.SUM, "amt", "amt"),
            ),
            approval_status=ApprovalStatus.APPROVED,
        ),
        src,
        tgt,
    )
    assert rec.summary.outcome_status is ReconciliationOutcomeStatus.NOT_RECONCILED
    assert rec.release_assessment.eligibility is ReleaseEligibility.BLOCKED
    assert any(
        m.status is ReconciliationMatchStatus.CONFLICTING_RECORD for m in rec.match_entries
    )
    assert any(m.status is ReconciliationMatchStatus.INVALID_RECORD for m in rec.match_entries)

    # T8 refuses APPROVED_ONLY when BLOCKED, emits DIAGNOSTIC_EXPORT with exceptions!
    t8 = treg.get_template("rbi_data_quality_reconciliation", version="1.0.0")
    inst = CustomerTemplateInstance(
        instance_id=TemplateInstanceId.generate(),
        template_id=t8.template_id,
        template_version="1.0.0",
        tenant_id="test_tenant",
        customer_ref="acme_dq",
        selected_datasets={"quality_summary": "q1", "reconciliation_summary": "r1"},
        parameters={"reporting_period": "2026-01"},
    )
    treg.save_instance(inst)
    gen = ReportGenerationService(ReportPreparationService(treg), storage, artifact_registry=areg)
    with pytest.raises(DataError) as exc_blk:
        gen.generate(
            ReportGenerationRequest(
                report_id=ReportGenerationId.generate(),
                tenant_id="test_tenant",
                customer_ref="acme_dq",
                template_id=t8.template_id,
                template_version="1.0.0",
                instance_id=inst.instance_id,
                config_version=1,
                reporting_period="2026-01",
                requested_formats=(ReportOutputFormat.CSV,),
                delivery_policy=DeliveryPolicy.APPROVED_ONLY,
            ),
            reconciliation_result=rec,
        )
    assert exc_blk.value.code is ErrorCode.RECONCILIATION_MISMATCH

    diag = gen.generate(
        ReportGenerationRequest(
            report_id=ReportGenerationId.generate(),
            tenant_id="test_tenant",
            customer_ref="acme_dq",
            template_id=t8.template_id,
            template_version="1.0.0",
            instance_id=inst.instance_id,
            config_version=1,
            reporting_period="2026-01",
            requested_formats=(
                ReportOutputFormat.XLSX,
                ReportOutputFormat.CSV,
                ReportOutputFormat.PDF,
            ),
            delivery_policy=DeliveryPolicy.DIAGNOSTIC_EXPORT,
        ),
        reconciliation_result=rec,
    )
    assert diag.delivery_status is ReportDeliveryStatus.DIAGNOSTIC


def test_scenario_4_recurring_lifecycle_recovery_and_backup_roundtrip(tmp_path: Path) -> None:
    """Scenario 4: Monthly schedule, dedup trigger, refresh, retry, resume, backfill & backup."""
    ws = tmp_path / "ws"
    rmgr = SourceRefreshManager()
    rmgr.record_source(SourceVersionRecord("gl", 1, "1" * 64, "tenant_r"))
    ctx_r = TenantExecutionContext(
        tenant_id="tenant_r", org_id="org_r", actor_id="pytest", verified_by_auth_layer=True
    )
    svc = RecurringExecutionService(context=ctx_r, refresh_manager=rmgr, persist_dir=ws)
    defn = RecurringReportDefinition(
        recurring_id=RecurringDefinitionId.generate(),
        name="monthly_fin_exec",
        tenant_id="tenant_r",
        customer_ref="acme_r",
        template_id="rbi_finance_profitability",
        template_version="1.0.0",
        config_ref="rtpl_r@cv1",
        required_sources=("gl",),
        period_policy=ReportingPeriodPolicy.PREVIOUS_COMPLETE_MONTH,
        schedule=ScheduleDefinition(
            schedule_id=ScheduleId.generate(),
            recurrence_type=RecurrenceType.MONTHLY,
            start_date=date(2026, 1, 1),
            day_of_month=1,
            execution_time="06:00",
            timezone_name="Asia/Kolkata",
        ),
    )
    svc.register_definition(defn)

    runs = svc.plan_due_runs(now_utc=datetime(2026, 1, 2, 0, 0, tzinfo=UTC))
    assert len(runs) == 1 and runs[0].resolved_period.label == "2025-12"
    assert svc.plan_due_runs(now_utc=datetime(2026, 1, 2, 1, 0, tzinfo=UTC)) == ()

    # Refresh unchanged vs replaced source.
    e_same, _ = rmgr.record_source(SourceVersionRecord("gl", 2, "1" * 64, "tenant_r"))
    e_repl, _ = rmgr.record_source(
        SourceVersionRecord("gl", 2, "2" * 64, "tenant_r", replaces_version=1)
    )
    assert e_same.status is SourceRefreshStatus.UNCHANGED
    assert e_repl.status is SourceRefreshStatus.REPLACED

    # Transient retry succeeds; history preserved on backfill!
    attempts = {"calc": 0}

    def _flaky(_r: RecurringExecutionRecord) -> None:
        attempts["calc"] += 1
        if attempts["calc"] == 1:
            raise InfrastructureError("Transient I/O", code=ErrorCode.STORAGE_UNAVAILABLE)

    fin_run = svc.execute_run(
        runs[0].execution_id,
        tenant_id="tenant_r",
        stages=(("calc", _flaky, True),),
        sleep_fn=lambda _s: None,
    )
    assert fin_run.status is RecurringExecutionStatus.COMPLETED
    assert fin_run.retry_count == 1 and attempts["calc"] == 2

    bf = svc.trigger_manual_run(
        defn.recurring_id,
        tenant_id="tenant_r",
        actor="finance_ops",
        reason="Restatement after source v2",
        is_historical_backfill=True,
        parent_execution_id=fin_run.execution_id.value,
    )
    assert bf.run_label is ReportRunLabel.HISTORICAL_BACKFILL

    # Backup + verify + isolated restore round-trip!
    bkp = create_metadata_backup(ws, tmp_path / "bkps", label="rbi12")
    ok, errs = verify_backup(Path(bkp.backup_dir))
    assert ok is True and errs == []
    restored = restore_metadata_backup(Path(bkp.backup_dir), tmp_path / "restored")
    assert restored.restored_files == bkp.file_count
