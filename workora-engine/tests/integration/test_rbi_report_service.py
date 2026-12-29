"""Integration tests for RBI-8 end-to-end generation, quality gates, versioning & security."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode, SecurityError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregationMethod,
    AnalyticalDatasetId,
    AnalyticalModelVersion,
    ApprovalStatus,
    CalculationRequest,
    CalculationRequestId,
    CurrencyPolicyMode,
    CustomerTemplateInstance,
    DeliveryPolicy,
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
    ReleaseEligibility,
    ReportColumnSpec,
    ReportDeliveryStatus,
    ReportGenerationId,
    ReportGenerationRequest,
    ReportGenerationService,
    ReportOutputFormat,
    ReportPreparationService,
    ReportTable,
    ReportingCalculationService,
    ReportingReconciliationService,
    TemplateInstanceId,
    TemplateLifecycleStatus,
    TemplateRegistry,
    TimePeriodKind,
    build_initial_template_catalogue,
)
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def test_end_to_end_xlsx_csv_pdf_gates_versioning_idempotency_and_artifacts(
    tmp_path: Path,
) -> None:
    storage = TenantScopedStorageBackend(tmp_path / "ws", _P181_CTX)
    areg = ArtifactRegistry(persist_dir=storage.root_dir / "registry", context=_TEST_TENANT_CTX)
    treg = TemplateRegistry(persist_dir=storage.root_dir, context=_P181_CTX)
    for t in build_initial_template_catalogue():
        treg.register_template(t)
    t3 = treg.get_template("rbi_finance_profitability", version="1.0.0")

    mreg = MetricRegistry(persist_dir=storage.root_dir, context=_P181_CTX)
    m_rev = MetricDefinition(
        metric_id=MetricId.generate(),
        name="net_revenue",
        display_name="Net Revenue",
        description="Revenue",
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
    )
    mreg.register_metric(m_rev)
    m_app = mreg.approve_metric(m_rev.metric_id, approved_by="cfo")

    inst = CustomerTemplateInstance(
        instance_id=TemplateInstanceId.generate(),
        template_id=t3.template_id,
        template_version=t3.version,
        tenant_id="tenant_a",
        customer_ref="acme_india",
        selected_datasets={"ledger_transactions": "gl_jan"},
        metric_bindings={"net_revenue": (m_app.metric_id.value, "1.0.0")},
        parameters={"reporting_period": "2026-01", "reporting_currency": "INR"},
    )
    treg.save_instance(inst)

    model = AnalyticalModelVersion(
        model_id=ModelId.generate(),
        model_name="fin",
        model_version="1.0.0",
        topology=ModelTopology.FLAT,
        dataset_ids=(AnalyticalDatasetId.generate(),),
        source_versions=(("gl_jan", 1, "a" * 64),),
        profile_ids=(),
        facts=(
            FactTableSpec(
                analytical_dataset_id=AnalyticalDatasetId.generate(),
                name="ledger_transactions",
                subtype=FactSubtype.TRANSACTION,
                grain=GrainDeclaration(("txn_id",), "line"),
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
        approved_by="arch",
        parent_model_version=None,
        execution_id=ExecutionId.generate(),
        job_id=JobId.generate(),
    )

    rows = [
        {"txn_id": "001", "posting_date": "2026-01-10", "amount": "100.10", "currency": "INR"},
        {"txn_id": "002", "posting_date": "2026-01-20", "amount": "200.20", "currency": "INR"},
    ]
    calc_res = ReportingCalculationService(mreg).execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=m_app.metric_id,
            metric_version="1.0.0",
            reporting_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
            currency_column="currency",
        ),
        rows,
    )
    rec_svc = ReportingReconciliationService(tenant_context=_P181_CTX)
    rec_ok = rec_svc.execute(
        ReconciliationDefinition(
            reconciliation_id=ReconciliationConfigId.generate(),
            name="gl_check",
            description="ok",
            version="1.0.0",
            source_dataset_ref="gl_jan",
            target_dataset_ref="gl_jan",
            source_keys=("txn_id",),
            target_keys=("txn_id",),
            approval_status=ApprovalStatus.APPROVED,
        ),
        rows,
        rows,
    )
    detail_tbl = ReportTable(
        table_id="ledger",
        title="Ledger Lines",
        columns=(
            ReportColumnSpec("txn_id", "IDENTIFIER", False),
            ReportColumnSpec("amount", "DECIMAL", True),
        ),
        rows=tuple({"txn_id": r["txn_id"], "amount": r["amount"]} for r in rows),
        dataset_kind="detail",
    )

    prep = ReportPreparationService(treg, mreg)
    gen = ReportGenerationService(prep, storage, artifact_registry=areg)
    req = ReportGenerationRequest(
        report_id=ReportGenerationId.generate(),
        tenant_id="tenant_a",
        customer_ref="acme_india",
        template_id=t3.template_id,
        template_version="1.0.0",
        instance_id=inst.instance_id,
        config_version=1,
        reporting_period="2026-01",
        requested_formats=(
            ReportOutputFormat.XLSX,
            ReportOutputFormat.CSV,
            ReportOutputFormat.PDF,
        ),
        delivery_policy=DeliveryPolicy.APPROVED_ONLY,
    )
    res = gen.generate(
        req,
        model=model,
        calculation_results=(calc_res,),
        reconciliation_result=rec_ok,
        detail_tables=(detail_tbl,),
    )
    assert res.delivery_status is ReportDeliveryStatus.APPROVED
    assert res.release_eligibility is ReleaseEligibility.ELIGIBLE
    assert {a.output_format for a in res.artifacts} == {
        ReportOutputFormat.XLSX,
        ReportOutputFormat.CSV,
        ReportOutputFormat.PDF,
    }
    assert all(a.validated and a.artifact_id for a in res.artifacts)
    assert len(areg.list_artifacts(job_id=req.job_id.value)) == len(res.artifacts)

    # Idempotent rerun hits cache without regenerating or overwriting!
    res_hit = gen.generate(
        req,
        model=model,
        calculation_results=(calc_res,),
        reconciliation_result=rec_ok,
        detail_tables=(detail_tbl,),
    )
    assert res_hit.cache_hit is True

    # Cross-tenant access blocked!
    with pytest.raises(SecurityError) as exc_ten:
        gen.generate(
            ReportGenerationRequest(
                report_id=ReportGenerationId.generate(),
                tenant_id="tenant_b",
                customer_ref="other",
                template_id=t3.template_id,
                template_version="1.0.0",
                instance_id=inst.instance_id,
                config_version=1,
                reporting_period="2026-01",
                requested_formats=(ReportOutputFormat.PDF,),
            ),
            calculation_results=(calc_res,),
            reconciliation_result=rec_ok,
        )
    assert exc_ten.value.code is ErrorCode.ACCESS_VIOLATION

    # BLOCKED reconciliation refuses APPROVED_ONLY, allows DIAGNOSTIC_EXPORT explicitly!
    rec_blk = rec_svc.execute(
        ReconciliationDefinition(
            reconciliation_id=ReconciliationConfigId.generate(),
            name="gl_blk",
            description="unapproved",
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
    with pytest.raises(DataError) as exc_blk:
        gen.generate(
            ReportGenerationRequest(
                report_id=ReportGenerationId.generate(),
                tenant_id="tenant_a",
                customer_ref="acme_india",
                template_id=t3.template_id,
                template_version="1.0.0",
                instance_id=inst.instance_id,
                config_version=1,
                reporting_period="2026-01",
                requested_formats=(ReportOutputFormat.PDF,),
                delivery_policy=DeliveryPolicy.APPROVED_ONLY,
            ),
            calculation_results=(calc_res,),
            reconciliation_result=rec_blk,
        )
    assert exc_blk.value.code is ErrorCode.RECONCILIATION_MISMATCH

    diag = gen.generate(
        ReportGenerationRequest(
            report_id=ReportGenerationId.generate(),
            tenant_id="tenant_a",
            customer_ref="acme_india",
            template_id=t3.template_id,
            template_version="1.0.0",
            instance_id=inst.instance_id,
            config_version=1,
            reporting_period="2026-01",
            requested_formats=(ReportOutputFormat.PDF,),
            delivery_policy=DeliveryPolicy.DIAGNOSTIC_EXPORT,
            report_version=2,
            parent_report_id=res.report_id.value,
        ),
        calculation_results=(calc_res,),
        reconciliation_result=rec_blk,
    )
    assert diag.delivery_status is ReportDeliveryStatus.DIAGNOSTIC
    assert diag.parent_report_id == res.report_id.value

    # Deprecated template rejected!
    treg.transition_status(t3.template_id, "1.0.0", TemplateLifecycleStatus.DEPRECATED)
    with pytest.raises(DataError) as exc_dep:
        gen.generate(
            ReportGenerationRequest(
                report_id=ReportGenerationId.generate(),
                tenant_id="tenant_a",
                customer_ref="acme_india",
                template_id=t3.template_id,
                template_version="1.0.0",
                instance_id=inst.instance_id,
                config_version=1,
                reporting_period="2026-01",
                requested_formats=(ReportOutputFormat.CSV,),
            ),
            calculation_results=(calc_res,),
            reconciliation_result=rec_ok,
        )
    assert exc_dep.value.code is ErrorCode.CONFLICTING_SOURCE_VERSION

    # Cancellation returns CANCELLED cleanly without creating staging leftovers!
    c_res = gen.generate(
        ReportGenerationRequest(
            report_id=ReportGenerationId.generate(),
            tenant_id="tenant_a",
            customer_ref="acme_india",
            template_id=t3.template_id,
            template_version="1.0.0",
            instance_id=inst.instance_id,
            config_version=1,
            reporting_period="2026-01",
            requested_formats=(ReportOutputFormat.PDF,),
        ),
        cancel_check=lambda: True,
    )
    assert c_res.delivery_status is ReportDeliveryStatus.CANCELLED
