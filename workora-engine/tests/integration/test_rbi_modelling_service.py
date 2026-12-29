"""Integration tests for RBI-3 end-to-end modelling, discovery, versioning & backup."""

from __future__ import annotations

from pathlib import Path

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.operations.backup import create_metadata_backup
from workora_engine.services.reporting import (
    AdditivityClass,
    AnalyticalModelRegistry,
    ApprovalStatus,
    BusinessEntityType,
    DimensionTableSpec,
    FactSubtype,
    FactTableSpec,
    GrainDeclaration,
    MeasureBindingSpec,
    ModelStatus,
    ModelTopology,
    RelationshipCandidateClass,
    RelationshipCardinality,
    RelationshipDefinition,
    RelationshipId,
    ReportingIngestionService,
    ReportingModellingService,
    ReportingProfilingService,
    SourceInputSpec,
    discover_relationships,
)
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def test_star_schema_discovery_approval_gating_immutability_and_impact(tmp_path: Path) -> None:
    storage = TenantScopedStorageBackend(tmp_path / "ws", _P181_CTX)
    ing = ReportingIngestionService(storage, tenant_context=_P181_CTX)
    areg = ArtifactRegistry(persist_dir=storage.root_dir / "registry", context=_TEST_TENANT_CTX)
    prof_svc = ReportingProfilingService(ing, storage, artifact_registry=areg)
    mod_svc = ReportingModellingService(storage, artifact_registry=areg, tenant_context=_P181_CTX)

    sales_p = tmp_path / "sales.csv"
    sales_p.write_text(
        "order_id,customer_id,order_date,revenue\n"
        "O1,C01,2026-01-01,100.00\n"
        "O2,C01,2026-01-02,200.00\n"
        "O3,C02,2026-01-03,300.00\n",
        encoding="utf-8",
    )
    cust_p = tmp_path / "customers.csv"
    cust_p.write_text(
        "customer_id,customer_name,region\n"
        "C01,Acme,North\n"
        "C02,Globex,South\n",
        encoding="utf-8",
    )
    inv_res = ing.ingest_sources(
        [
            SourceInputSpec(path=sales_p, dataset_name="Sales"),
            SourceInputSpec(path=cust_p, dataset_name="Customers"),
        ]
    )
    b_sales = prof_svc.profile_and_prepare(inv_res.sources[0].source_id)
    b_cust = prof_svc.profile_and_prepare(inv_res.sources[1].source_id)

    sales_rows = [r for c in ing.open_source_records(inv_res.sources[0].source_id) for r in c.rows]
    cust_rows = [r for c in ing.open_source_records(inv_res.sources[1].source_id) for r in c.rows]

    ds_sales = mod_svc.register_analytical_dataset(
        dataset_name="Sales Transactions",
        profiling_bundle=b_sales,
        rows=sales_rows,
        grain=GrainDeclaration("One row per order", ("order_id",), is_confirmed=True),
    )
    ds_cust = mod_svc.register_analytical_dataset(
        dataset_name="Customer Master",
        profiling_bundle=b_cust,
        rows=cust_rows,
        grain=GrainDeclaration("One row per customer", ("customer_id",), is_confirmed=True),
    )

    # Discover candidate relationship (strictly candidate, never auto-approved!).
    cands = discover_relationships(ds_sales, sales_rows, ds_cust, cust_rows)
    assert cands
    top = cands[0]
    assert top.left_keys == ("customer_id",)
    assert top.right_keys == ("customer_id",)
    assert top.observed_cardinality is RelationshipCardinality.MANY_TO_ONE
    assert top.candidate_class is RelationshipCandidateClass.EXACT_MATCH_CANDIDATE

    # Unapproved relationship blocks approval!
    rel_unapp = RelationshipDefinition(
        relationship_id=RelationshipId.generate(),
        left_dataset_id=ds_sales.analytical_dataset_id,
        right_dataset_id=ds_cust.analytical_dataset_id,
        left_keys=("customer_id",),
        right_keys=("customer_id",),
        expected_cardinality=RelationshipCardinality.MANY_TO_ONE,
        approval_status=ApprovalStatus.PENDING_REVIEW,
    )
    model_blocked = mod_svc.build_and_validate_model(
        model_name="Sales Star",
        model_version="1.0.0",
        topology=ModelTopology.STAR,
        datasets={
            ds_sales.analytical_dataset_id: sales_rows,
            ds_cust.analytical_dataset_id: cust_rows,
        },
        facts=[
            FactTableSpec(
                analytical_dataset_id=ds_sales.analytical_dataset_id,
                name="fact_sales",
                subtype=FactSubtype.TRANSACTION,
                grain=GrainDeclaration("One row per order", ("order_id",), is_confirmed=True),
                measures=(MeasureBindingSpec("revenue", AdditivityClass.ADDITIVE),),
                time_column="order_date",
            )
        ],
        dimensions=[
            DimensionTableSpec(
                analytical_dataset_id=ds_cust.analytical_dataset_id,
                name="dim_customer",
                entity_type=BusinessEntityType.CUSTOMER,
                primary_key=("customer_id",),
            )
        ],
        relationships=[rel_unapp],
    )
    assert model_blocked.status is ModelStatus.REVIEW_REQUIRED
    with pytest.raises(DataError) as exc_blk:
        mod_svc.approve_model(model_blocked.model_id, approved_by="lead")
    assert exc_blk.value.code is ErrorCode.MODEL_VALIDATION_FAILED

    # Approved clean relationship allows approval & locks immutability!
    rel_app = RelationshipDefinition(
        relationship_id=rel_unapp.relationship_id,
        left_dataset_id=ds_sales.analytical_dataset_id,
        right_dataset_id=ds_cust.analytical_dataset_id,
        left_keys=("customer_id",),
        right_keys=("customer_id",),
        expected_cardinality=RelationshipCardinality.MANY_TO_ONE,
        approval_status=ApprovalStatus.APPROVED,
        approved_by="data_architect",
    )
    model_v2 = mod_svc.build_and_validate_model(
        model_name="Sales Star",
        model_version="1.1.0",
        topology=ModelTopology.STAR,
        datasets={
            ds_sales.analytical_dataset_id: sales_rows,
            ds_cust.analytical_dataset_id: cust_rows,
        },
        facts=[
            FactTableSpec(
                analytical_dataset_id=ds_sales.analytical_dataset_id,
                name="fact_sales",
                subtype=FactSubtype.TRANSACTION,
                grain=GrainDeclaration("One row per order", ("order_id",), is_confirmed=True),
                measures=(MeasureBindingSpec("revenue", AdditivityClass.ADDITIVE),),
                time_column="order_date",
            )
        ],
        dimensions=[
            DimensionTableSpec(
                analytical_dataset_id=ds_cust.analytical_dataset_id,
                name="dim_customer",
                entity_type=BusinessEntityType.CUSTOMER,
                primary_key=("customer_id",),
            )
        ],
        relationships=[rel_app],
        parent_model_version="1.0.0",
    )
    assert model_v2.status is ModelStatus.DRAFT
    approved = mod_svc.approve_model(model_v2.model_id, approved_by="data_architect")
    assert approved.status is ModelStatus.APPROVED

    # Approved model cannot be overwritten!
    with pytest.raises(DataError):
        mod_svc.registry.save_model(approved)

    # Schema-change impact detection identifies affected relationships & missing keys!
    impact = mod_svc.registry.detect_schema_impact(
        approved.model_id,
        ds_cust.analytical_dataset_id,
        new_schema_fingerprint="f" * 64,
        new_columns=("cust_code", "customer_name"),
    )
    assert impact.requires_revalidation is True
    assert "customer_id" in impact.missing_key_columns
    assert rel_app.relationship_id in impact.affected_relationships

    # Reload from disk & verify E10 metadata backup covers registry/reporting_models/.
    reloaded = AnalyticalModelRegistry(persist_dir=storage.root_dir, context=_P181_CTX)
    assert reloaded.get_model(approved.model_id).status is ModelStatus.APPROVED
    diff = reloaded.diff_models(model_blocked.model_id, approved.model_id)
    assert diff["fingerprint_changed"] is True
    bkp = create_metadata_backup(storage.root_dir, tmp_path / "bkp")
    assert bkp.verified is True
