"""Comprehensive unit & security tests for Workora Privacy Foundation (P1)."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.ingestion.xml_safety import is_defusedxml_active, safe_xml_fromstring
from workora_engine.privacy import (
    AiDataGateway,
    AiGatewayRequest,
    AiTaskPurpose,
    ConsentStore,
    DataClassification,
    PrivacyAuditLog,
    PrivacyPolicyEngine,
    PrivacyPolicyLevel,
    PrivacyPolicyScope,
    ProcessingMode,
    new_policy_id,
    resolve_effective_policy,
    scrub_free_text_mapping,
)
from workora_engine.schema.ism import (
    IntelligentSchemaMappingService,
    IsmApprovalPolicy,
    IsmDecisionStatus,
    validate_ai_response,
)
from workora_engine.schema.models import CanonicalFieldSpec, InferredDataType
from workora_engine.schema.profiler import discover_schema_from_rows
from workora_engine.services.document_extraction.dex8_orchestrator import (
    resolve_dex_processing_mode,
)
from workora_engine.services.reporting.report_service import resolve_rbi_processing_mode


def _grant_opt_in(
    pe: PrivacyPolicyEngine,
    cs: ConsentStore,
    *,
    tenant: str = "t1",
    org: str = "org1",
    service: str = "DATA_PROCESSING",
    provider: str = "mock_ai",
    purpose: AiTaskPurpose = AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
    max_class: DataClassification = DataClassification.INTERNAL,
    categories: frozenset[str] = frozenset({"schema_metadata"}),
    allow_samples: bool = False,
    expires_at: datetime | None = None,
) -> Any:
    pe.save_policy(
        PrivacyPolicyScope(
            policy_id=new_policy_id(),
            level=PrivacyPolicyLevel.ORGANISATION,
            scope_ref=org,
            tenant_id=tenant,
            processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
            allowed_providers=frozenset({provider}),
            allowed_data_categories=categories,
            allowed_purposes=frozenset({purpose}),
            max_classification_for_ai=max_class,
            allow_sample_values=allow_samples,
            created_by="org_admin",
        )
    )
    return cs.grant_consent(
        tenant_id=tenant,
        org_id=org,
        service_code=service,
        task_purpose=purpose,
        approved_provider=provider,
        data_categories=categories,
        max_classification=max_class,
        allow_sample_values=allow_samples,
        granted_by="cust_admin",
        expires_at=expires_at,
    )


def test_policy_inheritance_most_restrictive_wins_and_job_cannot_override() -> None:
    org_priv = PrivacyPolicyScope(
        policy_id="ppol_org",
        level=PrivacyPolicyLevel.ORGANISATION,
        scope_ref="org1",
        tenant_id="t1",
        processing_mode=ProcessingMode.PRIVATE_NO_EXTERNAL_AI,
    )
    job_perm = PrivacyPolicyScope(
        policy_id="ppol_job",
        level=PrivacyPolicyLevel.JOB,
        scope_ref="job1",
        tenant_id="t1",
        processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
        allowed_providers=frozenset({"mock_ai"}),
        allowed_data_categories=frozenset({"schema_metadata"}),
        allowed_purposes=frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION}),
        max_classification_for_ai=DataClassification.CONFIDENTIAL,
        allow_sample_values=True,
    )
    eff = resolve_effective_policy(
        tenant_id="t1",
        org_id="org1",
        service_code="DATA_PROCESSING",
        job_id="job1",
        policies=(org_priv, job_perm),
        requested_job_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
    )
    assert eff.processing_mode is ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    assert eff.allows_external_ai is False
    assert eff.allowed_providers == frozenset()
    assert eff.allow_sample_values is False

    # Cross-tenant policy mixing rejected.
    other = PrivacyPolicyScope(
        policy_id="ppol_x",
        level=PrivacyPolicyLevel.CUSTOMER,
        scope_ref="t2",
        tenant_id="t2",
    )
    with pytest.raises(SecurityError) as exc:
        resolve_effective_policy(
            tenant_id="t1", service_code="DATA_PROCESSING", policies=(org_priv, other)
        )
    assert exc.value.code is ErrorCode.ACCESS_VIOLATION


def test_gateway_blocks_private_missing_expired_revoked_unapproved_and_restricted(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    audit = PrivacyAuditLog(persist_dir=ws)
    pe = PrivacyPolicyEngine(persist_dir=ws, audit_log=audit)
    cs = ConsentStore(persist_dir=ws, audit_log=audit)
    gw = AiDataGateway(policy_engine=pe, consent_store=cs, audit_log=audit)
    calls = {"n": 0}

    def _mock_handler(payload: Any) -> tuple[Any, str]:
        calls["n"] += 1
        return {"ok": True}, "mock-v1"

    gw.register_provider("mock_ai", _mock_handler)

    def _req(
        *,
        provider: str = "mock_ai",
        classification: DataClassification = DataClassification.INTERNAL,
        mode: ProcessingMode = ProcessingMode.AI_ASSISTED_OPT_IN,
    ) -> AiGatewayRequest:
        return AiGatewayRequest(
            tenant_id="t1",
            org_id="org1",
            service_code="DATA_PROCESSING",
            job_id="j1",
            correlation_id="corr1",
            provider_id=provider,
            task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
            data_categories=frozenset({"schema_metadata"}),
            classification=classification,
            payload_data={"cols": ["a"]},
            requested_mode=mode,
        )

    # 1. Default private mode blocks.
    assert gw.submit(_req()).reason_code == "PRIVATE_MODE_ACTIVE"
    assert calls["n"] == 0

    # 2. Expired consent blocks.
    c_exp = _grant_opt_in(
        pe, cs, expires_at=datetime.now(UTC) - timedelta(seconds=10)
    )
    assert gw.submit(_req()).reason_code == "CONSENT_EXPIRED"

    # 3. Active consent allows approved provider & internal classification.
    c_ok = cs.grant_consent(
        tenant_id="t1",
        org_id="org1",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        approved_provider="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="cust_admin",
    )
    resp_ok = gw.submit(_req())
    assert resp_ok.allowed is True and resp_ok.status == "ALLOWED"
    assert resp_ok.model_version == "mock-v1"
    assert calls["n"] == 1

    # 4. Unapproved provider & RESTRICTED data blocked!
    assert gw.submit(_req(provider="rogue_ai")).reason_code == "PROVIDER_NOT_ALLOWLISTED"
    assert (
        gw.submit(_req(classification=DataClassification.RESTRICTED)).reason_code
        == "DATA_CLASSIFICATION_RESTRICTED"
    )
    assert calls["n"] == 1

    # 5. Revoked consent blocks immediately while preserving history!
    cs.revoke_consent(c_ok.consent_id, tenant_id="t1", revoked_by="cust_admin", reason="stop")
    assert gw.submit(_req()).reason_code == "CONSENT_REVOKED"
    assert len(cs.get_history(c_ok.consent_id, tenant_id="t1")) == 2
    assert c_exp.consent_id != c_ok.consent_id
    assert calls["n"] == 1

    # 6. Cross-tenant consent access denied & audit hash chain intact across restart!
    with pytest.raises(SecurityError):
        cs.get_history(c_ok.consent_id, tenant_id="t_other")
    audit_reloaded = PrivacyAuditLog(persist_dir=ws)
    ok, msg = audit_reloaded.verify_chain()
    assert ok is True, msg


def test_gateway_fail_closed_concurrent_revocation_and_nonblocking_timeout() -> None:
    class _BrokenPolicy(PrivacyPolicyEngine):
        def evaluate(self, **kwargs: Any) -> Any:
            raise RuntimeError("policy db down")

    class _BrokenConsent(ConsentStore):
        def check_active_consent(self, **kwargs: Any) -> Any:
            raise RuntimeError("consent store down")

    cs_ok = ConsentStore()
    pe_ok = PrivacyPolicyEngine()
    gw_bad_pol = AiDataGateway(policy_engine=_BrokenPolicy(), consent_store=cs_ok)
    req = AiGatewayRequest(
        tenant_id="t1",
        org_id="org1",
        service_code="DATA_PROCESSING",
        job_id="j1",
        correlation_id="c1",
        provider_id="mock_ai",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        data_categories=frozenset({"schema_metadata"}),
        classification=DataClassification.INTERNAL,
        payload_data={"cols": ["x"]},
        requested_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
        timeout_seconds=0.05,
    )
    assert gw_bad_pol.submit(req).reason_code == "POLICY_EVALUATION_ERROR"

    _grant_opt_in(pe_ok, cs_ok)
    gw_bad_cs = AiDataGateway(policy_engine=pe_ok, consent_store=_BrokenConsent())
    assert gw_bad_cs.submit(req).reason_code == "CONSENT_STORE_ERROR"

    # Non-blocking daemon timeout returns way before hung 1.5s sleep!
    gw_hung = AiDataGateway(policy_engine=pe_ok, consent_store=cs_ok)
    gw_hung.register_provider("mock_ai", lambda _p: (time.sleep(1.5), "v1"))
    t0 = time.monotonic()
    resp_to = gw_hung.submit(req)
    elapsed = time.monotonic() - t0
    assert resp_to.status == "UNAVAILABLE_FALLBACK"
    assert resp_to.reason_code == "PROVIDER_TIMEOUT"
    assert elapsed < 0.4

    # Concurrent revocation thread safety (fresh consent scoped exclusively to this check).
    cs_rev = ConsentStore()
    c = cs_rev.grant_consent(
        tenant_id="t1",
        org_id="org1",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        approved_provider="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="admin",
    )

    def _revoke() -> None:
        cs_rev.revoke_consent(c.consent_id, tenant_id="t1", revoked_by="admin", reason="mid-run")

    threads = [threading.Thread(target=_revoke)]
    for th in threads:
        th.start()
        th.join()
    active, code = cs_rev.check_active_consent(
        tenant_id="t1",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        provider_id="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        classification=DataClassification.INTERNAL,
    )
    assert active is None and code == "CONSENT_REVOKED"


def test_pii_redaction_ism_gateway_enum_warning_xml_and_engine_modes() -> None:
    # Free-text PII scrubbing preserves original dict & flags uncertain patterns!
    orig = {
        "d1": "Contact alice@example.com or Mr. John Smith, IBAN GB29NWBK60161331926819",
        "d2": "Clean business description",
    }
    cleaned, summary = scrub_free_text_mapping(orig)
    assert "alice@example.com" in orig["d1"]  # Original unmutated!
    assert "alice@example.com" not in cleaned["d1"]
    assert "GB29NWBK60161331926819" not in cleaned["d1"]
    assert summary.fields_redacted == 1
    assert summary.review_required is True
    assert "alice@example.com" not in str(summary.to_dict())

    # ISM routes cleanly through AiDataGateway (blocks in private mode).
    pe = PrivacyPolicyEngine()
    cs = ConsentStore()
    gw = AiDataGateway(policy_engine=pe, consent_store=cs)
    svc = IntelligentSchemaMappingService(privacy_gateway=gw)
    schema = discover_schema_from_rows(
        [["amt_x"], ["10.00"]], source_filename="a.csv", source_format="csv"
    )
    req = svc.build_mapping_request(
        schema,
        (
            CanonicalFieldSpec(
                name="total_amount",
                expected_type=InferredDataType.DECIMAL,
                required=True,
            ),
        ),
        tenant_id="t1",
        customer_ref="c1",
        policy=IsmApprovalPolicy(allow_external_ai=True),
    )
    assert req.ai_status == "DISABLED"
    assert req.entries[0].status is IsmDecisionStatus.UNMAPPED

    # Invalid enum strings now emit explicit warnings (no silent coercion!).
    _recs, warns = validate_ai_response(
        [
            {
                "source_column": "amt_x",
                "proposed_canonical_field": "total_amount",
                "semantic_compatibility": "SUPER_HIGH_FAKE",
                "data_type_compatibility": "MAYBE_OK",
            }
        ],
        allowed_source_columns=frozenset({"amt_x"}),
        canonical_specs={
            "total_amount": CanonicalFieldSpec(
                name="total_amount", expected_type=InferredDataType.DECIMAL
            )
        },
        source_types={"amt_x": InferredDataType.DECIMAL},
        provider_name="mock",
    )
    assert len(warns) == 2

    # Engine defaults remain PRIVATE_NO_EXTERNAL_AI.
    assert resolve_dex_processing_mode(None) is ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    assert resolve_rbi_processing_mode(None) is ProcessingMode.PRIVATE_NO_EXTERNAL_AI

    # XML hardening: defusedxml active & XXE/DOCTYPE rejected!
    assert is_defusedxml_active() is True
    with pytest.raises(SecurityError) as exc_xxe:
        safe_xml_fromstring(b'<!DOCTYPE foo [<!ENTITY x "boom">]><root>&x;</root>')
    assert exc_xxe.value.code is ErrorCode.MALICIOUS_FILE_DETECTED
