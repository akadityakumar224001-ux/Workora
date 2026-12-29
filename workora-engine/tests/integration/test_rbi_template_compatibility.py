"""Integration tests for RBI-7 compatibility with RBI-3, RBI-4, RBI-5 & RBI-6."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from workora_engine.core.models import ExecutionId, JobId
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregationMethod,
    AnalyticalDatasetId,
    AnalyticalModelVersion,
    ApprovalStatus,
    CalculationRequest,
    CalculationRequestId,
    CompatibilityOutcome,
    CurrencyPolicyMode,
    CustomerTemplateInstance,
    FactSubtype,
    FactTableSpec,
    GrainDeclaration,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricId,
    MetricInputBinding,
    MetricRegistry,
    MetricTimeSemantics,
    ModelId,
    ModelStatus,
    ModelTopology,
    PeriodWindow,
    ReconciliationConfigId,
    ReconciliationDefinition,
    ReportingCalculationService,
    ReportingReconciliationService,
    TemplateInstanceId,
    TemplateRegistry,
    TimePeriodKind,
    assess_template_compatibility,
    build_initial_template_catalogue,
)

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _model(
    *,
    status: ModelStatus = ModelStatus.APPROVED,
    with_date_dim: bool = True,
    fact_name: str = "ledger_transactions",
) -> AnalyticalModelVersion:
    return AnalyticalModelVersion(
        model_id=ModelId.generate(),
        model_name="fin_model",
        model_version="1.0.0",
        topology=ModelTopology.FLAT,
        dataset_ids=(AnalyticalDatasetId.generate(),),
        source_versions=(("src_1", 1, "a" * 64),),
        profile_ids=(),
        facts=(
            FactTableSpec(
                analytical_dataset_id=AnalyticalDatasetId.generate(),
                name=fact_name,
                subtype=FactSubtype.TRANSACTION,
                grain=GrainDeclaration(("txn_id",), "one row per transaction line"),
            ),
        ),
        dimensions=(),
        relationships=(),
        flat_dataset_id=None,
        date_dim_config={"fiscal_year_start_month": 4} if with_date_dim else None,
        config_fingerprint="f" * 64,
        validation_issues=(),
        status=status,
        approval_status=ApprovalStatus.APPROVED,
        approved_by="architect",
        parent_model_version=None,
        execution_id=ExecutionId.generate(),
        job_id=JobId.generate(),
    )


def test_full_compatibility_and_failure_gates_across_rbi3_4_5_6(tmp_path: Path) -> None:
    treg = TemplateRegistry(persist_dir=tmp_path / "ws", context=_P181_CTX)
    cat = build_initial_template_catalogue()
    for t in cat:
        treg.register_template(t)
    t3 = treg.get_template("rbi_finance_profitability", version="1.0.0")
    t1 = treg.get_template("rbi_executive_management", version="1.0.0")

    mreg = MetricRegistry(persist_dir=tmp_path / "ws", context=_P181_CTX)
    rev_draft = MetricDefinition(
        metric_id=MetricId.generate(),
        name="net_revenue",
        display_name="Net Revenue",
        description="Net rev",
        business_definition="Sum of amount",
        category=MetricCategory.FINANCIAL,
        formula_expression="SUM(amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("ledger_transactions", "amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="transaction_line",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="INR"
        ),
        time_semantics=MetricTimeSemantics(
            period_kind=TimePeriodKind.CALENDAR_MONTH, date_field="posting_date"
        ),
        version="1.0.0",
    )
    mreg.register_metric(rev_draft)

    inst = CustomerTemplateInstance(
        instance_id=TemplateInstanceId.generate(),
        template_id=t3.template_id,
        template_version=t3.version,
        tenant_id="tenant_a",
        customer_ref="acme_india",
        selected_datasets={"ledger_transactions": "gl_jan"},
        metric_bindings={"net_revenue": (rev_draft.metric_id.value, "1.0.0")},
        parameters={"reporting_period": "2026-01", "reporting_currency": "INR"},
    )
    schemas = {
        "gl_jan": {
            "txn_id": "IDENTIFIER",
            "posting_date": "DATE",
            "amount": "DECIMAL",
            "currency": "TEXT",
            "account": "TEXT",
        }
    }

    # Unapproved metric + missing date_dim -> INCOMPATIBLE!
    bad_rep = assess_template_compatibility(
        t3,
        inst,
        dataset_schemas=schemas,
        model=_model(with_date_dim=False),
        metric_registry=mreg,
    )
    assert bad_rep.outcome is CompatibilityOutcome.INCOMPATIBLE
    assert "rbi3_model" in bad_rep.failed_checks
    assert "rbi4_metrics" in bad_rep.failed_checks

    # Approve metric, run RBI-5 calculation & RBI-6 reconciliation -> COMPATIBLE!
    rev_app = mreg.approve_metric(rev_draft.metric_id, approved_by="cfo")
    rows = [
        {"txn_id": "T1", "posting_date": "2026-01-10", "amount": "100.00", "currency": "INR"}
    ]
    calc_res = ReportingCalculationService(mreg).execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=rev_app.metric_id,
            metric_version="1.0.0",
            reporting_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
            currency_column="currency",
        ),
        rows,
    )
    rec_defn = ReconciliationDefinition(
        reconciliation_id=ReconciliationConfigId.generate(),
        name="gl_check",
        description="GL check",
        version="1.0.0",
        source_dataset_ref="gl_jan",
        target_dataset_ref="gl_jan",
        source_keys=("txn_id",),
        target_keys=("txn_id",),
        approval_status=ApprovalStatus.APPROVED,
    )
    rec_svc = ReportingReconciliationService(tenant_context=_P181_CTX)
    rec_ok = rec_svc.execute(rec_defn, rows, rows)

    ok_rep = assess_template_compatibility(
        t3,
        inst,
        dataset_schemas=schemas,
        model=_model(with_date_dim=True),
        metric_registry=mreg,
        calculation_results=(calc_res,),
        reconciliation_result=rec_ok,
        period_complete=True,
    )
    assert ok_rep.outcome is CompatibilityOutcome.COMPATIBLE
    assert not ok_rep.failed_checks

    # Unresolved ambiguous mapping -> REVIEW_REQUIRED!
    inst_amb = CustomerTemplateInstance(
        instance_id=TemplateInstanceId.generate(),
        template_id=t3.template_id,
        template_version=t3.version,
        tenant_id="tenant_a",
        customer_ref="acme_india",
        selected_datasets={"ledger_transactions": "gl_jan"},
        unresolved_mappings=("amt_col -> amount?",),
        metric_bindings={"net_revenue": (rev_app.metric_id.value, "1.0.0")},
        parameters={"reporting_period": "2026-01", "reporting_currency": "INR"},
    )
    amb_rep = assess_template_compatibility(
        t3,
        inst_amb,
        dataset_schemas=schemas,
        model=_model(with_date_dim=True),
        metric_registry=mreg,
        calculation_results=(calc_res,),
        reconciliation_result=rec_ok,
        period_complete=True,
    )
    assert amb_rep.outcome is CompatibilityOutcome.REVIEW_REQUIRED

    # CATALOGUE_ONLY template -> INCOMPATIBLE!
    inst_t1 = CustomerTemplateInstance(
        instance_id=TemplateInstanceId.generate(),
        template_id=t1.template_id,
        template_version=t1.version,
        tenant_id="tenant_a",
        customer_ref="acme_india",
    )
    t1_rep = assess_template_compatibility(t1, inst_t1)
    assert t1_rep.outcome is CompatibilityOutcome.INCOMPATIBLE
    assert "template_readiness" in t1_rep.failed_checks

    # Unapproved RBI-6 reconciliation blocks template compatibility!
    rec_unapp = rec_svc.execute(
        ReconciliationDefinition(
            reconciliation_id=ReconciliationConfigId.generate(),
            name="gl_unapp",
            description="Unapproved",
            version="1.0.0",
            source_dataset_ref="gl_jan",
            target_dataset_ref="gl_jan",
            source_keys=("txn_id",),
            target_keys=("txn_id",),
            approval_status=ApprovalStatus.PENDING_REVIEW,
        ),
        rows,
        rows,
    )
    blk_rep = assess_template_compatibility(
        t3,
        inst,
        dataset_schemas=schemas,
        model=_model(with_date_dim=True),
        metric_registry=mreg,
        calculation_results=(calc_res,),
        reconciliation_result=rec_unapp,
    )
    assert blk_rep.outcome is CompatibilityOutcome.INCOMPATIBLE
    assert "rbi6_reconciliation" in blk_rep.failed_checks
