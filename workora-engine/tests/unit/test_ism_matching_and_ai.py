"""Unit tests for ISM deterministic matching, protected concepts, and AI adapter."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.privacy import (
    AiDataGateway,
    AiTaskPurpose,
    ConsentStore,
    DataClassification,
    PrivacyAuditLog,
    PrivacyPolicyEngine,
    PrivacyPolicyLevel,
    PrivacyPolicyScope,
    ProcessingMode,
    new_policy_id,
)
from workora_engine.schema.ism import (
    AiMappingRequestPayload,
    ApprovalActorKind,
    IntelligentSchemaMappingService,
    IsmApprovalPolicy,
    IsmDecisionStatus,
    build_ai_request_payload,
    build_discovery_records,
    check_ism_protected_conflict,
)
from workora_engine.schema.models import CanonicalFieldSpec, DatasetSchema, InferredDataType
from workora_engine.schema.profiler import discover_schema_from_rows


def _canon() -> tuple[CanonicalFieldSpec, ...]:
    return (
        CanonicalFieldSpec(
            name="customer_id",
            description="Unique customer identifier",
            expected_type=InferredDataType.IDENTIFIER,
            required=True,
            aliases=("Customer Number", "Client Code"),
        ),
        CanonicalFieldSpec(
            name="invoice_date",
            description="Date invoice was issued",
            expected_type=InferredDataType.DATE,
            required=True,
            aliases=("Billing Date",),
        ),
        CanonicalFieldSpec(
            name="invoice_amount",
            description="Total billed invoice value",
            expected_type=InferredDataType.DECIMAL,
            required=True,
            aliases=("Billed Value",),
        ),
        CanonicalFieldSpec(
            name="net_amount",
            description="Net amount before tax",
            expected_type=InferredDataType.DECIMAL,
            required=False,
        ),
        CanonicalFieldSpec(
            name="credit_amount",
            description="Credit entry amount",
            expected_type=InferredDataType.DECIMAL,
            required=False,
        ),
        CanonicalFieldSpec(
            name="account_id",
            description="Ledger account identifier",
            expected_type=InferredDataType.IDENTIFIER,
            required=False,
        ),
        CanonicalFieldSpec(
            name="total_amount",
            description="Grand total including tax",
            expected_type=InferredDataType.DECIMAL,
            required=False,
        ),
        CanonicalFieldSpec(
            name="order_date",
            description="Date order was placed",
            expected_type=InferredDataType.DATE,
            required=False,
        ),
    )


def _schema_from(
    headers: list[str], rows: list[list[str]], name: str = "test.csv"
) -> DatasetSchema:
    return discover_schema_from_rows([headers, *rows], source_filename=name, source_format="csv")


def test_exact_normalised_alias_synonym_and_incompatible_types() -> None:
    svc = IntelligentSchemaMappingService()
    schema = _schema_from(
        ["customer_id", "Invoice Date", "Billed Value", "Cust_ID", "net_amount", "extra_note"],
        [["00101", "2026-01-10", "120.50", "00102", "not_a_number", "hello"]],
    )
    req = svc.build_mapping_request(schema, _canon(), tenant_id="t1", customer_ref="c1")
    by_col = {e.original_column: e for e in req.entries}

    assert by_col["customer_id"].status is IsmDecisionStatus.AUTO_APPROVED
    assert by_col["Invoice Date"].status is IsmDecisionStatus.AUTO_APPROVED
    assert by_col["Invoice Date"].suggested_canonical_field == "invoice_date"
    assert by_col["Billed Value"].status is IsmDecisionStatus.AUTO_APPROVED
    assert by_col["Billed Value"].suggested_canonical_field == "invoice_amount"
    # Synonym match must NEVER auto-approve by default!
    assert by_col["Cust_ID"].status is IsmDecisionStatus.REVIEW_REQUIRED
    assert by_col["Cust_ID"].suggested_canonical_field == "customer_id"
    # Incompatible TEXT vs DECIMAL flagged INCOMPATIBLE.
    assert by_col["net_amount"].status is IsmDecisionStatus.INCOMPATIBLE
    # Unmapped column preserved explicitly.
    assert by_col["extra_note"].status is IsmDecisionStatus.UNMAPPED


def test_protected_concept_pairs_never_auto_merge() -> None:
    canon = {c.name: c for c in _canon()}
    assert check_ism_protected_conflict("Gross Amount", canon["net_amount"]) is not None
    assert check_ism_protected_conflict("Invoice Date", canon["order_date"]) is not None
    assert check_ism_protected_conflict("Customer ID", canon["account_id"]) is not None
    assert check_ism_protected_conflict("Taxable Amount", canon["total_amount"]) is not None
    assert check_ism_protected_conflict("Debit Amount", canon["credit_amount"]) is not None


def test_policy_gates_financial_and_customer_specific_fields() -> None:
    svc = IntelligentSchemaMappingService()
    schema = _schema_from(
        ["customer_id", "invoice_date", "invoice_amount"],
        [["00101", "2026-01-10", "50.00"]],
    )
    policy = IsmApprovalPolicy(
        require_review_for_financial_fields=True,
        require_review_for_customer_specific_fields=True,
        customer_specific_fields=("customer_id",),
    )
    req = svc.build_mapping_request(
        schema, _canon(), tenant_id="t1", customer_ref="c1", policy=policy
    )
    by_col = {e.original_column: e for e in req.entries}
    assert by_col["invoice_amount"].status is IsmDecisionStatus.REVIEW_REQUIRED
    assert by_col["customer_id"].status is IsmDecisionStatus.REVIEW_REQUIRED
    assert by_col["invoice_date"].status is IsmDecisionStatus.AUTO_APPROVED


class _GoodAiProvider:
    provider_name = "mock_local_ai"

    def recommend(self, payload: AiMappingRequestPayload) -> Sequence[Mapping[str, Any]]:
        assert all(c.authorised_samples == () for c in payload.columns)
        return [
            {
                "source_column": "amt_billed_usd",
                "proposed_canonical_field": "invoice_amount",
                "alternative_candidates": ["total_amount"],
                "explanation": "Semantic match for billed invoice monetary value.",
                "supporting_evidence": ["header_semantics:billed"],
                "semantic_compatibility": "HIGH",
                "data_type_compatibility": "COMPATIBLE",
                "potential_conflicts": [],
                "recommendation_score": 0.91,
            }
        ]


class _FailingAiProvider:
    provider_name = "broken_ai"

    def recommend(self, payload: AiMappingRequestPayload) -> Sequence[Mapping[str, Any]]:
        raise RuntimeError("API down")


class _TimeoutAiProvider:
    provider_name = "slow_ai"

    def recommend(self, payload: AiMappingRequestPayload) -> Sequence[Mapping[str, Any]]:
        time.sleep(0.3)
        return []


class _InvalidAiProvider:
    provider_name = "hallucinating_ai"

    def recommend(self, payload: AiMappingRequestPayload) -> Sequence[Mapping[str, Any]]:
        return [
            {
                "source_column": "amt_billed_usd",
                "proposed_canonical_field": "invented_fake_field",
                "explanation": "Hallucinated field",
            }
        ]


def _make_gw(provider_name: str, handler: Any) -> AiDataGateway:
    audit = PrivacyAuditLog()
    pe = PrivacyPolicyEngine(audit_log=audit)
    cs = ConsentStore(audit_log=audit)
    pe.save_policy(
        PrivacyPolicyScope(
            policy_id=new_policy_id(),
            level=PrivacyPolicyLevel.ORGANISATION,
            scope_ref="org_t1",
            tenant_id="t1",
            processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
            allowed_providers=frozenset({provider_name}),
            allowed_data_categories=frozenset({"schema_metadata"}),
            allowed_purposes=frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION}),
            max_classification_for_ai=DataClassification.INTERNAL,
        )
    )
    cs.grant_consent(
        tenant_id="t1",
        org_id="org_t1",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        approved_provider=provider_name,
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="cust_admin",
    )
    gw = AiDataGateway(policy_engine=pe, consent_store=cs, audit_log=audit)
    gw.register_provider(provider_name, handler)
    return gw


def _dict_to_payload(raw: Mapping[str, Any]) -> AiMappingRequestPayload:
    from workora_engine.schema.ism.ai_adapter import AiColumnContext

    cols = tuple(
        AiColumnContext(
            source_column=str(c["source_column"]),
            detected_type=str(c["detected_type"]),
            business_description="",
            value_patterns=tuple(c.get("value_patterns", ())),
            authorised_samples=tuple(c.get("authorised_samples", ())),
            related_columns=tuple(c.get("related_columns", ())),
        )
        for c in raw.get("columns", ())
    )
    return AiMappingRequestPayload(
        source_filename=str(raw.get("source_filename", "")),
        worksheet_name=str(raw.get("worksheet_name", "")),
        columns=cols,
        canonical_fields=tuple(raw.get("canonical_fields", ())),
        existing_approved_mappings={},
    )


def test_ai_semantic_matching_privacy_and_fallbacks() -> None:
    schema = _schema_from(
        ["customer_id", "invoice_date", "amt_billed_usd", "email"],
        [["001", "2026-01-01", "125.50", "alice@example.com"]],
    )
    opt_in_policy = IsmApprovalPolicy(allow_external_ai=True)

    # ADV-001: Direct non-NoOp provider WITHOUT central AiDataGateway is forbidden!
    direct_svc = IntelligentSchemaMappingService(
        ai_provider=_GoodAiProvider(), is_external_ai_provider=False
    )
    with pytest.raises(SecurityError) as exc_direct:
        direct_svc.build_mapping_request(schema, _canon(), tenant_id="t1", customer_ref="c1")
    assert exc_direct.value.code is ErrorCode.UNSAFE_CONFIGURATION

    # AI recommendations via gateway are ALWAYS REVIEW_REQUIRED (never auto-approved).
    good_p = _GoodAiProvider()
    good_gw = _make_gw(
        good_p.provider_name, lambda p: (good_p.recommend(_dict_to_payload(p)), "v1")
    )
    svc = IntelligentSchemaMappingService(ai_provider=good_p, privacy_gateway=good_gw)
    req = svc.build_mapping_request(
        schema, _canon(), tenant_id="t1", customer_ref="c1", policy=opt_in_policy
    )
    assert req.ai_status == "USED"
    by_col = {e.original_column: e for e in req.entries}
    assert by_col["amt_billed_usd"].suggested_canonical_field == "invoice_amount"
    assert by_col["amt_billed_usd"].status is IsmDecisionStatus.REVIEW_REQUIRED

    # Sensitive column samples suppressed even when sample authorisation is True!
    auth_policy = IsmApprovalPolicy(
        authorize_sample_values_for_ai=True,
        authorize_sample_values_in_workbook=True,
    )
    disc = build_discovery_records(schema, policy=auth_policy)
    payload = build_ai_request_payload(
        source_filename="test.csv",
        worksheet_name="",
        discovery=disc,
        canonical_fields=_canon(),
        policy=auth_policy,
    )
    email_ctx = next(c for c in payload.columns if c.source_column == "email")
    assert email_ctx.authorised_samples == ()

    # External AI blocked when policy.allow_external_ai=False (both with and without gateway)!
    ext_svc = IntelligentSchemaMappingService(
        ai_provider=_GoodAiProvider(), is_external_ai_provider=True
    )
    with pytest.raises(SecurityError) as exc_ext:
        ext_svc.build_mapping_request(schema, _canon(), tenant_id="t1", customer_ref="c1")
    assert exc_ext.value.code is ErrorCode.UNSAFE_CONFIGURATION

    req_blocked = svc.build_mapping_request(
        schema,
        _canon(),
        tenant_id="t1",
        customer_ref="c1",
        policy=IsmApprovalPolicy(allow_external_ai=False),
    )
    assert req_blocked.ai_status == "DISABLED"

    # AI unavailable, timeout, and invalid response all fall back safely via gateway.
    fail_p = _FailingAiProvider()
    fail_gw = _make_gw(
        fail_p.provider_name, lambda p: (fail_p.recommend(_dict_to_payload(p)), "v1")
    )
    r_fail = IntelligentSchemaMappingService(
        ai_provider=fail_p, privacy_gateway=fail_gw
    ).build_mapping_request(
        schema, _canon(), tenant_id="t1", customer_ref="c1", policy=opt_in_policy
    )
    assert r_fail.ai_status == "UNAVAILABLE_FALLBACK"
    assert r_fail.ai_warnings

    to_p = _TimeoutAiProvider()
    to_gw = _make_gw(to_p.provider_name, lambda p: (to_p.recommend(_dict_to_payload(p)), "v1"))
    r_to = IntelligentSchemaMappingService(
        ai_provider=to_p, privacy_gateway=to_gw
    ).build_mapping_request(
        schema,
        _canon(),
        tenant_id="t1",
        customer_ref="c1",
        policy=IsmApprovalPolicy(allow_external_ai=True, ai_timeout_seconds=0.05),
    )
    assert r_to.ai_status == "UNAVAILABLE_FALLBACK"

    inv_p = _InvalidAiProvider()
    inv_gw = _make_gw(inv_p.provider_name, lambda p: (inv_p.recommend(_dict_to_payload(p)), "v1"))
    r_inv = IntelligentSchemaMappingService(
        ai_provider=inv_p, privacy_gateway=inv_gw
    ).build_mapping_request(
        schema, _canon(), tenant_id="t1", customer_ref="c1", policy=opt_in_policy
    )
    assert r_inv.ai_status == "INVALID_RESPONSE_FALLBACK"
    assert r_inv.ai_warnings

    # Operator decision recorded with full audit history.
    target_id = next(e.mapping_id for e in r_inv.entries if e.original_column == "amt_billed_usd")
    updated = svc.record_decision(
        r_inv,
        target_id,
        actor_kind=ApprovalActorKind.OPERATOR,
        actor_ref="ops_alice",
        decision="CORRECT",
        canonical_fields=_canon(),
        corrected_canonical_field="invoice_amount",
        reason="Confirmed billed amount mapping",
    )
    assert updated.can_proceed_to_consolidation is True
    assert updated.audit_log[-1].actor_ref == "ops_alice"
