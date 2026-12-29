"""Integration tests for RBI-4 MetricRegistry lifecycle, tenant isolation, model checks & backup."""

from __future__ import annotations

from pathlib import Path

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode, InputError, SecurityError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.operations.backup import create_metadata_backup
from workora_engine.schema.models import InferredDataType
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregationMethod,
    AnalyticalDatasetId,
    AnalyticalDatasetRecord,
    AnalyticalModelVersion,
    ApprovalStatus,
    BusinessEntityType,
    ColumnSchemaSpec,
    CurrencyPolicyMode,
    EntityIdentificationResult,
    FilterOperator,
    LogicalCombinator,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricDependencyRef,
    MetricFilterCondition,
    MetricFilterGroup,
    MetricId,
    MetricInputBinding,
    MetricRegistry,
    MetricScope,
    MetricStatus,
    ModelId,
    ModelStatus,
    ModelTopology,
    RelationshipCardinality,
    RelationshipDefinition,
    RelationshipId,
    validate_metric_definition,
)

from workora_engine.storage import TenantExecutionContext
from workora_engine.storage.local import LocalStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _make_sample_metric(
    name: str = "gross_revenue",
    *,
    scope: MetricScope = MetricScope.GLOBAL,
    tenant_id: str | None = None,
    formula: str = "SUM(amount)",
    deps: tuple[MetricDependencyRef, ...] = (),
) -> MetricDefinition:
    return MetricDefinition(
        metric_id=MetricId.generate(),
        name=name,
        display_name=name.replace("_", " ").title(),
        description="Test metric",
        business_definition="Total eligible sales amount before tax",
        category=MetricCategory.FINANCIAL,
        formula_expression=formula,
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("Sales", "amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="transaction",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="INR"
        ),
        dependencies=deps,
        scope=scope,
        tenant_id=tenant_id,
    )


def test_registry_lifecycle_immutability_tenant_isolation_export_and_backup(
    tmp_path: Path,
) -> None:
    storage = LocalStorageBackend(tmp_path / "ws")
    reg = MetricRegistry(persist_dir=storage.root_dir, context=_P181_CTX)

    rev = _make_sample_metric("net_revenue")
    reg.register_metric(rev, actor="analyst")
    rev_app = reg.approve_metric(rev.metric_id, approved_by="finance_lead")
    assert rev_app.status is MetricStatus.APPROVED

    # Approved metric is immutable!
    with pytest.raises(DataError):
        reg.register_metric(rev_app, actor="someone")

    # Derived metric referencing approved revenue.
    profit = _make_sample_metric(
        "gross_profit",
        formula='METRIC("net_revenue", "1.0.0") - 100',
        deps=(MetricDependencyRef("net_revenue", "1.0.0"),),
    )
    reg.register_metric(profit, actor="analyst")
    reg.approve_metric(profit.metric_id, approved_by="finance_lead")

    # Create v2 draft without mutating v1; diff detects formula change!
    rev_v2 = reg.create_new_version(
        rev_app.metric_id,
        new_version="2.0.0",
        actor="analyst",
        formula_expression="SUM(net_amount)",
    )
    assert rev_v2.parent_version == "1.0.0"
    assert reg.get_metric(rev_app.metric_id).formula_expression == "SUM(amount)"
    diff = reg.diff_metrics(rev_app.metric_id, rev_v2.metric_id)
    assert diff["fingerprint_changed"] is True
    assert "formula_expression" in diff["changed_fields"]

    # Reject v2 with reason; deprecate v1 and confirm dependent flagged!
    rej = reg.reject_metric(rev_v2.metric_id, actor="lead", reason="Needs tax clarification")
    assert rej.status is MetricStatus.REJECTED
    dep_v1, affected = reg.deprecate_metric(rev_app.metric_id, actor="lead", reason="Replaced")
    assert dep_v1.status is MetricStatus.DEPRECATED
    assert "gross_profit@1.0.0" in affected
    arch = reg.archive_metric(rev_v2.metric_id, actor="lead")
    assert arch.status is MetricStatus.ARCHIVED

    # Tenant isolation: tenant B cannot read tenant A's metric.
    m_t_a = _make_sample_metric(
        "custom_a", scope=MetricScope.TENANT, tenant_id="tenant_a"
    )
    reg.register_metric(m_t_a, actor="tenant_a_user")
    assert reg.get_metric(m_t_a.metric_id, tenant_id="tenant_a").name == "custom_a"
    with pytest.raises(SecurityError) as exc_iso:
        reg.get_metric(m_t_a.metric_id, tenant_id="tenant_b")
    assert exc_iso.value.code is ErrorCode.ACCESS_VIOLATION

    # Export / import round-trip resets imported definitions to DRAFT & validates!
    exported = reg.export_definitions_json([rev_app])
    reg2 = MetricRegistry(context=_P181_CTX)
    imported = reg2.import_definitions_json(exported, actor="importer")
    assert len(imported) == 1
    assert imported[0].status is MetricStatus.DRAFT

    with pytest.raises(InputError):
        reg2.import_definitions_json('[{"bad": 1}]')

    # Reload from disk + E10 backup covers registry/reporting_metrics/ automatically.
    reloaded = MetricRegistry(persist_dir=storage.root_dir, context=_P181_CTX)
    assert reloaded.get_metric(rev_app.metric_id).status is MetricStatus.DEPRECATED
    assert len(reg.get_audit_log()) >= 6
    bkp = create_metadata_backup(storage.root_dir, tmp_path / "bkp")
    assert bkp.verified is True


def test_model_bound_validation_blocks_unsafe_m2m_non_numeric_sum_and_bad_filter() -> None:
    from workora_engine.core.models import utc_now

    now = utc_now()
    ds_id = AnalyticalDatasetId.generate()
    ds = AnalyticalDatasetRecord(
        analytical_dataset_id=ds_id,
        dataset_name="Sales",
        business_description=None,
        logical_dataset_id=None,
        source_ids=(),
        source_versions=(),
        source_sha256s=(),
        prepared_dataset_id=None,
        schema_version="1.0.0",
        schema_fingerprint="a" * 64,
        profile_id=None,
        record_count=10,
        columns=(
            ColumnSchemaSpec("amount", "amount", InferredDataType.DECIMAL),
            ColumnSchemaSpec("status", "status", InferredDataType.TEXT),
        ),
        candidate_entity=EntityIdentificationResult(BusinessEntityType.SALES_TRANSACTION, ()),
        grain=None,
        candidate_keys=(),
        candidate_foreign_keys=(),
        quality_indicators={},
        approval_status=ApprovalStatus.APPROVED,
        created_at=now,
        updated_at=now,
    )
    unsafe_model = AnalyticalModelVersion(
        model_id=ModelId.generate(),
        model_name="Unsafe",
        model_version="1.0.0",
        topology=ModelTopology.STAR,
        dataset_ids=(ds_id,),
        source_versions=(),
        profile_ids=(),
        facts=(),
        dimensions=(),
        relationships=(
            RelationshipDefinition(
                relationship_id=RelationshipId.generate(),
                left_dataset_id=ds_id,
                right_dataset_id=ds_id,
                left_keys=("amount",),
                right_keys=("amount",),
                expected_cardinality=RelationshipCardinality.MANY_TO_MANY,
                approval_status=ApprovalStatus.PENDING_REVIEW,
            ),
        ),
        flat_dataset_id=None,
        date_dim_config=None,
        config_fingerprint="b" * 64,
        validation_issues=(),
        status=ModelStatus.APPROVED,
        approval_status=ApprovalStatus.APPROVED,
        approved_by="test",
        parent_model_version=None,
        execution_id=ExecutionId.generate(),
        job_id=JobId.generate(),
    )
    bad_metric = MetricDefinition(
        metric_id=MetricId.generate(),
        name="bad_sum",
        display_name="Bad",
        description="Test",
        business_definition="Sum text with unsafe join and missing filter col",
        category=MetricCategory.FINANCIAL,
        formula_expression="SUM(status)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("Sales", "status"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="transaction",
        filters=MetricFilterGroup(
            LogicalCombinator.AND,
            (MetricFilterCondition("missing_col", FilterOperator.EQUAL, "DONE"),),
        ),
    )
    rep = validate_metric_definition(
        bad_metric, model=unsafe_model, datasets={ds_id.value: ds}
    )
    codes = {i.error_code for i in rep.issues if i.error_code is not None}
    assert ErrorCode.UNRESOLVED_RELATIONSHIP in codes
    assert ErrorCode.JOIN_FANOUT_DETECTED in codes
    assert ErrorCode.UNEXPECTED_DATA_TYPE in codes
    assert ErrorCode.MISSING_MANDATORY_FIELD in codes
    assert rep.is_approvable is False
