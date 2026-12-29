"""Unit tests for ISM reusable mapping profiles, restart hydration, and schema drift."""

from __future__ import annotations

from pathlib import Path

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError, SecurityError
from workora_engine.schema.ism import (
    ApprovalActorKind,
    IntelligentSchemaMappingService,
    IsmDecisionStatus,
    IsmDriftClassification,
    MappingProfileStore,
    ProfileLifecycleStatus,
)
from workora_engine.schema.models import CanonicalFieldSpec, InferredDataType
from workora_engine.schema.profiler import discover_schema_from_rows


def _canon() -> tuple[CanonicalFieldSpec, ...]:
    return (
        CanonicalFieldSpec(
            name="customer_id",
            description="Customer ID",
            expected_type=InferredDataType.IDENTIFIER,
            required=True,
        ),
        CanonicalFieldSpec(
            name="invoice_date",
            description="Invoice Date",
            expected_type=InferredDataType.DATE,
            required=True,
        ),
        CanonicalFieldSpec(
            name="invoice_amount",
            description="Invoice Amount",
            expected_type=InferredDataType.DECIMAL,
            required=True,
        ),
    )


def test_profile_lifecycle_immutability_isolation_and_restart_hydration(tmp_path: Path) -> None:
    store = MappingProfileStore(persist_dir=tmp_path / "ws")
    svc = IntelligentSchemaMappingService(profile_store=store)

    s1 = discover_schema_from_rows(
        [["customer_id", "invoice_date", "invoice_amount"], ["001", "2026-01-10", "100.00"]],
        source_filename="jan.csv",
        source_format="csv",
    )
    req1 = svc.build_mapping_request(
        s1, _canon(), tenant_id="tenant_a", customer_ref="acme", source_system="erp_x"
    )
    prof_v1 = svc.approve_and_save_profile(
        req1, approved_by="ops_lead", source_system="erp_x"
    )
    assert prof_v1.status is ProfileLifecycleStatus.APPROVED
    assert prof_v1.mapping_version == 1

    # Cross-tenant access denied!
    with pytest.raises(SecurityError) as exc_idor:
        store.get_profile(prof_v1.profile_id, tenant_id="tenant_b")
    assert exc_idor.value.code is ErrorCode.ACCESS_VIOLATION

    # Overwriting approved immutable version rejected!
    with pytest.raises(DataError) as exc_imm:
        store.save_profile(prof_v1)
    assert exc_imm.value.code is ErrorCode.CONFLICTING_SOURCE_VERSION

    # Symlink persist_dir refused!
    real = tmp_path / "real"
    real.mkdir()
    sym = tmp_path / "sym"
    sym.symlink_to(real)
    with pytest.raises(SecurityError) as exc_sym:
        MappingProfileStore(persist_dir=sym)
    assert exc_sym.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    # RESTART HYDRATION: brand new store loads v1 straight from disk!
    store_restarted = MappingProfileStore(persist_dir=tmp_path / "ws")
    hydrated = store_restarted.get_profile(prof_v1.profile_id, tenant_id="tenant_a")
    assert hydrated.profile_id == prof_v1.profile_id
    assert hydrated.approved_mappings == prof_v1.approved_mappings

    # Reuse approved profile on identical schema -> NO_CHANGE & AUTO_APPROVED!
    svc2 = IntelligentSchemaMappingService(profile_store=store_restarted)
    req_reuse = svc2.build_mapping_request(
        s1, _canon(), tenant_id="tenant_a", customer_ref="acme", source_system="erp_x"
    )
    assert req_reuse.applied_profile_id == prof_v1.profile_id
    assert req_reuse.drift_report is not None
    assert req_reuse.drift_report.classification is IsmDriftClassification.NO_CHANGE
    assert all(e.status is IsmDecisionStatus.AUTO_APPROVED for e in req_reuse.entries)

    # New version supersedes v1 while preserving v1 history!
    s2 = discover_schema_from_rows(
        [["invoice_amount", "customer_id", "invoice_date"], ["200.00", "002", "2026-02-01"]],
        source_filename="feb.csv",
        source_format="csv",
    )
    req2 = svc2.build_mapping_request(
        s2, _canon(), tenant_id="tenant_a", customer_ref="acme", source_system="erp_x"
    )
    assert req2.drift_report is not None
    assert req2.drift_report.classification is IsmDriftClassification.MINOR_CHANGE
    assert req2.drift_report.profile_still_valid is True

    prof_v2 = svc2.approve_and_save_profile(
        req2,
        approved_by="ops_lead",
        source_system="erp_x",
        profile_id=prof_v1.profile_id,
    )
    assert prof_v2.mapping_version == 2
    versions = store_restarted.list_versions(prof_v1.profile_id, tenant_id="tenant_a")
    assert [v.status for v in versions] == [
        ProfileLifecycleStatus.SUPERSEDED,
        ProfileLifecycleStatus.APPROVED,
    ]
    # Deprecated transition invalid after superseded -> approved cannot revert!
    with pytest.raises(ProcessingError) as exc_tr:
        store_restarted.transition_status(
            prof_v1.profile_id,
            1,
            ProfileLifecycleStatus.APPROVED,
            tenant_id="tenant_a",
            actor="ops_lead",
        )
    assert exc_tr.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_schema_drift_review_and_breaking_classifications() -> None:
    svc = IntelligentSchemaMappingService()
    base = discover_schema_from_rows(
        [["customer_id", "invoice_date", "invoice_amount"], ["001", "2026-01-10", "100.00"]],
        source_filename="base.csv",
        source_format="csv",
    )
    req_base = svc.build_mapping_request(
        base, _canon(), tenant_id="t1", customer_ref="c1", source_system="s1"
    )
    svc.approve_and_save_profile(req_base, approved_by="qa", source_system="s1")

    # Renamed column -> REVIEW_REQUIRED (never silently updates approved profile!)
    renamed = discover_schema_from_rows(
        [["customer_id", "invoice_date", "invoice_amount_usd"], ["001", "2026-01-10", "100.00"]],
        source_filename="renamed.csv",
        source_format="csv",
    )
    req_ren = svc.build_mapping_request(
        renamed, _canon(), tenant_id="t1", customer_ref="c1", source_system="s1"
    )
    assert req_ren.drift_report is not None
    assert req_ren.drift_report.classification is IsmDriftClassification.REVIEW_REQUIRED
    assert any(f.drift_type == "RENAMED_COLUMN" for f in req_ren.drift_report.findings)
    assert req_ren.drift_report.requires_new_proposal is True
    assert req_ren.applied_profile_id is None

    # Missing required column + incompatible type -> BREAKING_CHANGE!
    broken = discover_schema_from_rows(
        [["customer_id", "invoice_amount"], ["001", "not_numeric"]],
        source_filename="broken.csv",
        source_format="csv",
    )
    req_brk = svc.build_mapping_request(
        broken, _canon(), tenant_id="t1", customer_ref="c1", source_system="s1"
    )
    assert req_brk.drift_report is not None
    assert req_brk.drift_report.classification is IsmDriftClassification.BREAKING_CHANGE
    assert req_brk.drift_report.profile_still_valid is False
    # Operator cannot approve incompatible entry without fixing type.
    amt_id = next(e.mapping_id for e in req_brk.entries if e.original_column == "invoice_amount")
    with pytest.raises(DataError) as exc_type:
        svc.record_decision(
            req_brk,
            amt_id,
            actor_kind=ApprovalActorKind.OPERATOR,
            actor_ref="ops",
            decision="APPROVE",
            canonical_fields=_canon(),
            reason="try bad approve",
        )
    assert exc_type.value.code is ErrorCode.UNEXPECTED_DATA_TYPE
