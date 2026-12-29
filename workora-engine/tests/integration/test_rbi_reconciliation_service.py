"""Integration tests for RBI-6 service, independent RBI-5 verification & security."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.exceptions.models import ExceptionStatus
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregateCheckSpec,
    AggregateOp,
    AggregationMethod,
    CalculationRequest,
    CalculationRequestId,
    FieldComparisonMode,
    FieldComparisonRule,
    MetricCategory,
    MetricDefinition,
    MetricId,
    MetricInputBinding,
    MetricRegistry,
    MetricTimeSemantics,
    PeriodWindow,
    ReconciliationConfigId,
    ReconciliationDefinition,
    ReconciliationDefinitionRegistry,
    ReconciliationOutcomeStatus,
    ReleaseEligibility,
    ReleasePolicyConfig,
    ReportingCalculationService,
    ReportingReconciliationService,
    TimePeriodKind,
    verify_calculation_result,
)
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def test_end_to_end_reconciliation_independent_verification_idempotency_and_artifacts(
    tmp_path: Path,
) -> None:
    storage = TenantScopedStorageBackend(tmp_path / "ws", _P181_CTX)
    areg = ArtifactRegistry(persist_dir=storage.root_dir / "registry", context=_TEST_TENANT_CTX)
    def_reg = ReconciliationDefinitionRegistry(persist_dir=storage.root_dir, context=_P181_CTX)
    svc = ReportingReconciliationService(
        registry=def_reg, storage=storage, artifact_registry=areg
    )

    # Produce a real RBI-5 CalculationResult to verify independently!
    mreg = MetricRegistry(persist_dir=storage.root_dir, context=_P181_CTX)
    m = MetricDefinition(
        metric_id=MetricId.generate(),
        name="gross_sales",
        display_name="Gross Sales",
        description="Gross sales",
        business_definition="Sum of amount",
        category=MetricCategory.FINANCIAL,
        formula_expression="SUM(amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("Sales", "amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="transaction",
        time_semantics=MetricTimeSemantics(
            period_kind=TimePeriodKind.CALENDAR_MONTH, date_field="dt"
        ),
    )
    mreg.register_metric(m)
    m_app = mreg.approve_metric(m.metric_id, approved_by="cfo")
    calc_svc = ReportingCalculationService(mreg)

    rows_src = [
        {"inv": "I1", "dt": "2026-01-10", "region": "N", "amount": "100.10"},
        {"inv": "I2", "dt": "2026-01-15", "region": "S", "amount": "200.20"},
    ]
    rows_tgt = [
        {"inv": "I1", "dt": "2026-01-10", "region": "N", "amount": "100.10"},
        {"inv": "I2", "dt": "2026-01-15", "region": "S", "amount": "200.20"},
    ]
    sha_a = "a" * 64
    sha_b = "b" * 64
    calc_res = calc_svc.execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=m_app.metric_id,
            metric_version="1.0.0",
            reporting_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
            dimensions=("region",),
        ),
        rows_src,
        source_versions=(("sales", 1, sha_a),),
    )

    defn = ReconciliationDefinition(
        reconciliation_id=ReconciliationConfigId.generate(),
        name="sales_ledger_check",
        description="Sales vs ledger",
        version="1.0.0",
        tenant_id="tenant_a",
        source_dataset_ref="sales",
        target_dataset_ref="ledger",
        source_keys=("inv",),
        target_keys=("inv",),
        comparison_rules=(
            FieldComparisonRule(
                source_field="amount",
                target_field="amount",
                mode=FieldComparisonMode.DECIMAL_FINANCIAL,
            ),
        ),
        aggregate_checks=(
            AggregateCheckSpec(
                name="total_amount",
                op=AggregateOp.SUM,
                source_field="amount",
                target_field="amount",
                group_by_source=("region",),
                group_by_target=("region",),
            ),
        ),
    )
    def_reg.register(defn)

    # Tenant isolation check!
    with pytest.raises(SecurityError) as exc_ten:
        def_reg.get(defn.reconciliation_id, "1.0.0", tenant_id="tenant_b")
    assert exc_ten.value.code is ErrorCode.ACCESS_VIOLATION

    # Unapproved definition blocks release eligibility even with 100% match score!
    job = JobId.generate()
    res_unapp = svc.execute(
        defn,
        rows_src,
        rows_tgt,
        job_id=job,
        source_sha256=sha_a,
        target_sha256=sha_b,
        calc_result=calc_res,
        verify_measure_field="amount",
        verify_op=AggregateOp.SUM,
        verify_date_field="dt",
    )
    assert res_unapp.summary.quality_score.overall_score == Decimal("100.00")
    assert res_unapp.release_assessment.eligibility is ReleaseEligibility.BLOCKED

    # Approve definition -> ELIGIBLE & RECONCILED, independent verification passes!
    defn_app = def_reg.approve(
        defn.reconciliation_id, "1.0.0", approved_by="auditor", tenant_id="tenant_a"
    )
    res_ok = svc.execute(
        defn_app,
        rows_src,
        rows_tgt,
        job_id=job,
        source_sha256=sha_a,
        target_sha256=sha_b,
        calc_result=calc_res,
        verify_measure_field="amount",
        verify_op=AggregateOp.SUM,
        verify_date_field="dt",
    )
    assert res_ok.summary.outcome_status is ReconciliationOutcomeStatus.RECONCILED
    assert res_ok.release_assessment.eligibility is ReleaseEligibility.ELIGIBLE
    assert all(v.passed for v in res_ok.analytical_verifications)
    assert res_ok.cache_hit is False

    # Idempotent rerun hits cache cleanly without overwriting history!
    res_hit = svc.execute(
        defn_app,
        rows_src,
        rows_tgt,
        job_id=job,
        source_sha256=sha_a,
        target_sha256=sha_b,
        calc_result=calc_res,
    )
    assert res_hit.cache_hit is True
    assert len(svc.list_results()) == 2  # unapproved + approved runs preserved!

    # Changed source checksum rejected immediately!
    with pytest.raises(SecurityError) as exc_sha:
        svc.execute(
            defn_app,
            rows_src,
            rows_tgt,
            source_sha256="c" * 64,
            expected_source_sha256=sha_a,
        )
    assert exc_sha.value.code is ErrorCode.SOURCE_INTEGRITY_FAILED

    # Artifacts registered in shared E9 ArtifactRegistry (2 runs * 2 artifacts = 4).
    assert len(areg.list_artifacts(job_id=job.value)) == 4

    # Independent cross-period rollup check detects monthly-vs-annual drift!
    roll_bad = verify_calculation_result(
        calc_res,
        rows_src,
        period_monthly_totals={"2026-01": Decimal("100.00"), "2026-02": Decimal("50.00")},
        expected_annual_total=Decimal("155.00"),
    )
    assert any(not c.passed and c.check_name == "period_monthly_vs_annual" for c in roll_bad)

    # Cancelled execution returns FAILED + BLOCKED release eligibility.
    res_c = svc.execute(
        defn_app,
        rows_src,
        rows_tgt,
        cancel_check=lambda: True,
        release_policy=ReleasePolicyConfig(),
    )
    assert res_c.summary.outcome_status is ReconciliationOutcomeStatus.FAILED
    assert res_c.release_assessment.eligibility is ReleaseEligibility.BLOCKED

    # Exception transition API works cleanly on generated exceptions.
    rows_bad = [{"inv": "I1", "dt": "2026-01-10", "region": "N", "amount": "99.00"}]
    res_bad = svc.execute(defn_app, rows_src[:1], rows_bad)
    assert res_bad.exceptions
    resolved = svc.transition_exception(
        res_bad.exceptions[0],
        ExceptionStatus.RESOLVED,
        actor="analyst",
        reason="Timing difference confirmed",
    )
    assert resolved.status is ExceptionStatus.RESOLVED
