"""Unit tests for RBI-7 catalogue, definitions, versioning, customer configs & security."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError, SecurityError
from workora_engine.services.reporting import (
    ConfigurationDecisionRecord,
    CustomerTemplateInstance,
    DataSensitivityLevel,
    RelationshipCardinality,
    SectionType,
    TemplateCategory,
    TemplateId,
    TemplateInstanceId,
    TemplateLifecycleStatus,
    TemplateReadinessStatus,
    TemplateRegistry,
    TemplateRelationshipRequirement,
    TemplateSectionSpec,
    build_initial_template_catalogue,
    validate_customer_configuration,
    validate_template_definition,
)

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="tenant_a", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def test_eight_template_catalogue_metadata_honesty_and_filtering() -> None:
    cat = build_initial_template_catalogue()
    assert len(cat) == 8
    ids = {t.template_id.value for t in cat}
    assert ids == {
        "rbi_executive_management",
        "rbi_sales_revenue",
        "rbi_finance_profitability",
        "rbi_hr_workforce",
        "rbi_customer_crm",
        "rbi_inventory_supply_chain",
        "rbi_operations_productivity",
        "rbi_data_quality_reconciliation",
    }
    # Honesty invariant: zero PILOT_READY or PRODUCTION_READY templates!
    assert all(
        t.readiness_status
        not in {TemplateReadinessStatus.PILOT_READY, TemplateReadinessStatus.PRODUCTION_READY}
        for t in cat
    )
    blueprints = [
        t for t in cat if t.readiness_status is TemplateReadinessStatus.BLUEPRINT_DEFINED
    ]
    assert {t.template_id.value for t in blueprints} == {
        "rbi_data_quality_reconciliation",
        "rbi_finance_profitability",
    }
    hr = next(t for t in cat if t.template_id.value == "rbi_hr_workforce")
    assert hr.sensitivity is DataSensitivityLevel.RESTRICTED_PII

    reg = TemplateRegistry(context=_P181_CTX)
    for t in cat:
        reg.register_template(t)
        assert validate_template_definition(t).valid is True

    assert len(reg.list_templates(category=TemplateCategory.FINANCE_PROFITABILITY)) == 1
    assert len(reg.list_templates(readiness=TemplateReadinessStatus.CATALOGUE_ONLY)) == 6
    assert len(reg.list_templates(query="profitability")) == 1


def test_definition_validation_and_unsafe_m2m_blocked() -> None:
    with pytest.raises(SecurityError) as exc_m2m:
        TemplateRelationshipRequirement(
            left_entity="a",
            right_entity="b",
            expected_cardinality=RelationshipCardinality.MANY_TO_MANY,
            allow_many_to_many=False,
        )
    assert exc_m2m.value.code is ErrorCode.UNSAFE_CONFIGURATION

    t3 = next(
        t
        for t in build_initial_template_catalogue()
        if t.template_id.value == "rbi_finance_profitability"
    )
    bad_sec = TemplateSectionSpec(
        section_id="bad_sec",
        section_type=SectionType.KPI_OVERVIEW,
        title="Bad",
        description="Bad dep",
        order=99,
        metric_dependencies=("nonexistent_metric",),
    )
    invalid_t = replace(t3, sections=t3.sections + (bad_sec,))
    report = validate_template_definition(invalid_t)
    assert report.valid is False
    assert any("nonexistent_metric" in i.message for i in report.issues)


def test_customer_config_isolation_validation_and_tenant_security(tmp_path: Path) -> None:
    reg = TemplateRegistry(persist_dir=tmp_path / "ws", context=_P181_CTX)
    t3 = next(
        t
        for t in build_initial_template_catalogue()
        if t.template_id.value == "rbi_finance_profitability"
    )
    reg.register_template(t3)
    master_fp_before = t3.definition_fingerprint()

    valid_inst = CustomerTemplateInstance(
        instance_id=TemplateInstanceId.generate(),
        template_id=t3.template_id,
        template_version=t3.version,
        tenant_id="tenant_a",
        customer_ref="acme_corp",
        selected_datasets={"ledger_transactions": "gl_2026_q1"},
        parameters={"reporting_period": "2026-Q1", "reporting_currency": "USD"},
        decisions=(
            ConfigurationDecisionRecord(
                field_name="reporting_currency",
                value_summary="USD",
                decided_by="cfo",
                source="onboarding_form",
                rationale="Functional currency USD",
            ),
        ),
    )
    assert validate_customer_configuration(t3, valid_inst).valid is True
    reg.save_instance(valid_inst)
    assert reg.get_template(t3.template_id).definition_fingerprint() == master_fp_before

    # Cross-tenant access blocked!
    with pytest.raises(SecurityError) as exc_ten:
        reg.get_instance(valid_inst.instance_id, tenant_id="tenant_b")
    assert exc_ten.value.code is ErrorCode.ACCESS_VIOLATION

    # Snapshot overwrite with changed content blocked!
    mutated = replace(valid_inst, customer_ref="changed_name")
    with pytest.raises(DataError) as exc_ov:
        reg.save_instance(mutated)
    assert exc_ov.value.code is ErrorCode.CONFLICTING_SOURCE_VERSION

    # Invalid parameters / currency / fiscal month rejected!
    with pytest.raises(ProcessingError):
        CustomerTemplateInstance(
            instance_id=TemplateInstanceId.generate(),
            template_id=t3.template_id,
            template_version="1.0.0",
            tenant_id="tenant_a",
            customer_ref="acme",
            parameters={"reporting_currency": "INVALID"},
        )
    with pytest.raises(ProcessingError):
        CustomerTemplateInstance(
            instance_id=TemplateInstanceId.generate(),
            template_id=t3.template_id,
            template_version="1.0.0",
            tenant_id="tenant_a",
            customer_ref="acme",
            parameters={"fiscal_year_start_month": 13},
        )
    bad_cfg = replace(valid_inst, parameters={"unknown_param": "x"})
    rep = validate_customer_configuration(t3, bad_cfg)
    assert rep.valid is False
    assert any("unknown_param" in i.message for i in rep.issues)


def test_versioning_immutability_diff_and_explicit_migration() -> None:
    reg = TemplateRegistry(context=_P181_CTX)
    t3 = next(
        t
        for t in build_initial_template_catalogue()
        if t.template_id.value == "rbi_finance_profitability"
    )
    reg.register_template(t3)

    # Approved version cannot revert to DRAFT!
    with pytest.raises(ProcessingError) as exc_tr:
        reg.transition_status(t3.template_id, "1.0.0", TemplateLifecycleStatus.DRAFT)
    assert exc_tr.value.code is ErrorCode.INVALID_STATE_TRANSITION

    # Cloning creates v2.0.0 DRAFT without mutating v1.0.0 APPROVED!
    v2 = reg.create_new_version(
        t3.template_id,
        "1.0.0",
        "2.0.0",
        description="Updated finance blueprint v2",
        parameters=t3.parameters[:1],  # removes reporting_currency param
    )
    assert v2.lifecycle_status is TemplateLifecycleStatus.DRAFT
    assert reg.get_template(t3.template_id, version="1.0.0").lifecycle_status is (
        TemplateLifecycleStatus.APPROVED
    )
    diff = reg.diff_versions(t3.template_id, "1.0.0", "2.0.0")
    assert "description" in diff.changed_fields and "parameters" in diff.changed_fields

    inst = CustomerTemplateInstance(
        instance_id=TemplateInstanceId.generate(),
        template_id=TemplateId("rbi_finance_profitability"),
        template_version="1.0.0",
        tenant_id="tenant_a",
        customer_ref="acme",
        selected_datasets={"ledger_transactions": "gl"},
        parameters={"reporting_period": "2026-01", "reporting_currency": "INR"},
    )
    mig = reg.validate_migration(inst, "2.0.0")
    assert mig.compatible is False
    assert any("reporting_currency" in b for b in mig.blocking_issues)

    # Deprecate v1.0.0 cleanly and confirm migration to deprecated version is blocked.
    reg.transition_status(t3.template_id, "1.0.0", TemplateLifecycleStatus.DEPRECATED)
    mig_dep = reg.validate_migration(inst, "1.0.0")
    assert mig_dep.compatible is False
