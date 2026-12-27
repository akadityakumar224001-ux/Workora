"""Unit tests for DEX-7 RBAC, tenant isolation, audit hash chain, and correction validation."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from tests.unit.test_dex6_financial_and_rules import _make_record
from workora_engine.core.exceptions import DataError, SecurityError
from workora_engine.services.document_extraction import (
    AppendOnlyAuditLog,
    AuditAction,
    AuthenticatedReviewer,
    CorrectionType,
    Dex6Config,
    ReviewPermission,
    ReviewRole,
    apply_corrections_to_derived_record,
    parse_and_validate_correction_value,
    require_permission,
)
from workora_engine.services.document_extraction.dex7_models import FieldCorrectionRecord


def test_rbac_tenant_isolation_and_unverified_identity_rejected() -> None:
    with pytest.raises(SecurityError):
        AuthenticatedReviewer(
            actor_id="rev_x",
            role=ReviewRole.REVIEWER,
            tenant_id="t1",
            verified_by_auth_layer=False,
        )
    with pytest.raises(SecurityError):
        AuthenticatedReviewer(actor_id="", role=ReviewRole.REVIEWER, tenant_id="t1")

    rev = AuthenticatedReviewer("rev_1", ReviewRole.REVIEWER, "tenant_a")
    sup = AuthenticatedReviewer("sup_1", ReviewRole.REVIEW_SUPERVISOR, "tenant_a")
    admin = AuthenticatedReviewer("adm_1", ReviewRole.ADMINISTRATOR, "platform")

    # Cross-tenant IDOR blocked for non-admin!
    with pytest.raises(SecurityError):
        require_permission(rev, ReviewPermission.VIEW_ASSIGNED, case_tenant_id="tenant_b")
    with pytest.raises(SecurityError):
        require_permission(sup, ReviewPermission.ASSIGN_CASE, case_tenant_id="tenant_b")

    # REVIEWER cannot access unassigned case, waive critical, or reassign.
    with pytest.raises(SecurityError):
        require_permission(
            rev,
            ReviewPermission.SUBMIT_CORRECTION,
            case_tenant_id="tenant_a",
            assigned_reviewer="rev_2",
            require_assignment_for_reviewer=True,
        )
    with pytest.raises(SecurityError):
        require_permission(rev, ReviewPermission.WAIVE_CRITICAL, case_tenant_id="tenant_a")
    with pytest.raises(SecurityError):
        require_permission(rev, ReviewPermission.ASSIGN_CASE, case_tenant_id="tenant_a")

    # Admin permitted across tenants.
    require_permission(admin, ReviewPermission.VIEW_AUDIT, case_tenant_id="tenant_b")


def test_audit_log_hash_chain_integrity_and_tamper_detection() -> None:
    log = AppendOnlyAuditLog()
    log.append(
        actor_id="sup_1",
        tenant_id="t1",
        action=AuditAction.CASE_CREATED,
        entity_type="REVIEW_CASE",
        entity_id="rev_1",
        reason="created",
        correlation_id="c1",
        case_id="rev_1",
    )
    log.append(
        actor_id="rev_1",
        tenant_id="t1",
        action=AuditAction.VALUE_CORRECTED,
        entity_type="CORRECTION",
        entity_id="cor_1",
        reason="fixed",
        correlation_id="c2",
        case_id="rev_1",
    )
    assert log.verify_integrity() is True
    assert len(log.query(tenant_id="t1", case_id="rev_1")) == 2
    assert len(log.query(tenant_id="t2")) == 0

    # Rollback truncates tail cleanly and stays valid.
    cp = log.checkpoint_index()
    log.append(
        actor_id="rev_1",
        tenant_id="t1",
        action=AuditAction.CASE_CLOSED,
        entity_type="REVIEW_CASE",
        entity_id="rev_1",
        reason="tmp",
        correlation_id="c3",
        case_id="rev_1",
    )
    log.rollback_to(cp)
    assert len(log.query(tenant_id="t1")) == 2
    assert log.verify_integrity() is True

    # Simulated tampering breaks SHA-256 chain.
    ev = log._events[0]
    object.__setattr__(ev, "reason", "tampered")
    assert log.verify_integrity() is False


def test_correction_validation_and_immutable_derived_record() -> None:
    cfg = Dex6Config()
    # Unsupported field, bad Decimal, bad date, bad currency, control char rejected.
    with pytest.raises(DataError):
        parse_and_validate_correction_value(
            "__class__", "evil", CorrectionType.VALUE_CORRECTION, cfg
        )
    with pytest.raises(DataError):
        parse_and_validate_correction_value(
            "total_amount", "not-a-number", CorrectionType.VALUE_CORRECTION, cfg
        )
    with pytest.raises(DataError):
        parse_and_validate_correction_value(
            "total_amount", "NaN", CorrectionType.VALUE_CORRECTION, cfg
        )
    with pytest.raises(DataError):
        parse_and_validate_correction_value(
            "invoice_date", "03/04/2026", CorrectionType.VALUE_CORRECTION, cfg
        )
    with pytest.raises(DataError):
        parse_and_validate_correction_value(
            "currency", "ZZZ", CorrectionType.VALUE_CORRECTION, cfg
        )
    with pytest.raises(DataError):
        parse_and_validate_correction_value(
            "vendor_name", "Bad\x00Name", CorrectionType.VALUE_CORRECTION, cfg
        )

    orig = _make_record(total=Decimal("199.00"), inv_date=date(2026, 2, 10))
    cor = FieldCorrectionRecord(
        correction_id="cor_1",
        review_case_id="rev_1",
        document_id="doc_1",
        target_ref="total_amount",
        original_extracted_value="199.00",
        previous_normalised_value="199.00",
        corrected_value="120.00",
        corrected_normalised_value="120.00",
        reviewer_id="rev_1",
        reason="OCR misread 120.00",
        source_evidence_ref="p1_el1",
        correction_type=CorrectionType.VALUE_CORRECTION,
        schema_version="dex5.v1",
        idempotency_key="k1",
    )
    derived = apply_corrections_to_derived_record(orig, (cor,), cfg)
    assert orig.financials.total_amount.value == Decimal("199.00")  # Original NEVER mutated!
    assert derived.financials.total_amount.value == Decimal("120.00")
    assert derived.financials.total_amount.raw_value == "199.00"  # Raw provenance preserved!
