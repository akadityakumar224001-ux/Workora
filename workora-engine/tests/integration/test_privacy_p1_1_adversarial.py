"""Adversarial security & enforcement verification for Privacy Foundation P1 (P1.1).

Strictly local, zero external network, zero external AI SDKs, synthetic data only.
Does NOT weaken or hide weaknesses — records real reproduced security findings.
"""

from __future__ import annotations

import builtins
import json
import socket
import threading
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, InputError, SecurityError
from workora_engine.core.security import resolve_safe_path, validate_identifier
from workora_engine.ingestion.xml_safety import (
    ArchiveBudget,
    read_bounded_xml_bytes,
    safe_xml_fromstring,
    validate_zip_central_directory,
)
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
    scrub_free_text,
)
from workora_engine.schema.ism import IntelligentSchemaMappingService, MappingProfileStore
from workora_engine.schema.models import CanonicalFieldSpec, InferredDataType
from workora_engine.schema.profiler import discover_schema_from_rows


def _deny_sockets(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    attempts: list[str] = []

    def _block(self: Any, addr: Any) -> None:
        attempts.append(str(addr))
        raise AssertionError(f"Outbound socket blocked: {addr}")

    monkeypatch.setattr(socket.socket, "connect", _block)
    monkeypatch.setattr(socket.socket, "connect_ex", _block)
    return attempts


def _setup_opt_in(
    ws: Path | None = None,
    *,
    tenant: str = "cust_a",
    org: str = "org_a",
    provider: str = "mock_ai",
) -> tuple[PrivacyAuditLog, PrivacyPolicyEngine, ConsentStore, AiDataGateway, Any]:
    audit = PrivacyAuditLog(persist_dir=ws)
    pe = PrivacyPolicyEngine(persist_dir=ws, audit_log=audit)
    cs = ConsentStore(persist_dir=ws, audit_log=audit)
    gw = AiDataGateway(policy_engine=pe, consent_store=cs, audit_log=audit)
    pe.save_policy(
        PrivacyPolicyScope(
            policy_id=new_policy_id(),
            level=PrivacyPolicyLevel.ORGANISATION,
            scope_ref=org,
            tenant_id=tenant,
            processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
            allowed_providers=frozenset({provider}),
            allowed_data_categories=frozenset({"schema_metadata"}),
            allowed_purposes=frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION}),
            max_classification_for_ai=DataClassification.INTERNAL,
            created_by="org_admin",
        )
    )
    c = cs.grant_consent(
        tenant_id=tenant,
        org_id=org,
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        approved_provider=provider,
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="cust_admin",
    )
    return audit, pe, cs, gw, c


def _make_req(
    *,
    tenant: str = "cust_a",
    org: str | None = "org_a",
    service: str = "DATA_PROCESSING",
    provider: str = "mock_ai",
    purpose: AiTaskPurpose = AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
    classification: DataClassification = DataClassification.INTERNAL,
    categories: frozenset[str] = frozenset({"schema_metadata"}),
    free_text: dict[str, str] | None = None,
    timeout: float = 0.5,
) -> AiGatewayRequest:
    return AiGatewayRequest(
        tenant_id=tenant,
        org_id=org,
        service_code=service,
        job_id="job_1",
        correlation_id="corr_1",
        provider_id=provider,
        task_purpose=purpose,
        data_categories=categories,
        classification=classification,
        payload_data={"cols": ["c1"]},
        free_text_fields=free_text or {},
        requested_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
        timeout_seconds=timeout,
    )


def test_area1_gateway_bypass_and_provider_overwrite_findings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Area 1 (ADV-001 & ADV-002): Mandatory gateway & duplicate-provider protection."""
    _deny_sockets(monkeypatch)
    calls: list[str] = []

    class _LocalFlaggedMock:
        provider_name = "unregistered_mock"

        def recommend(self, payload: Any) -> Any:
            calls.append("direct_bypass")
            return ()

    # ADV-001: Omitting privacy_gateway ALWAYS rejects non-NoOp providers (even if flag=False).
    svc = IntelligentSchemaMappingService(
        ai_provider=_LocalFlaggedMock(), is_external_ai_provider=False
    )
    schema = discover_schema_from_rows([["x"], ["1"]], source_filename="a.csv", source_format="csv")
    with pytest.raises(SecurityError) as exc_bypass:
        svc.build_mapping_request(
            schema,
            (CanonicalFieldSpec(name="x", expected_type=InferredDataType.INTEGER),),
            tenant_id="cust_a",
            customer_ref="cust_a",
        )
    assert exc_bypass.value.code is ErrorCode.UNSAFE_CONFIGURATION
    assert calls == []

    # ADV-002: Duplicate register_provider() rejected; explicit replace_provider() audited.
    audit, _pe, _cs, gw, _c = _setup_opt_in()
    hit: list[str] = []
    gw.register_provider("mock_ai", lambda _p: (hit.append("orig"), "v1"))
    with pytest.raises(SecurityError) as exc_dup:
        gw.register_provider("mock_ai", lambda _p: (hit.append("overwritten"), "v2"))
    assert exc_dup.value.code is ErrorCode.UNSAFE_CONFIGURATION

    resp1 = gw.submit(_make_req())
    assert resp1.allowed is True
    assert hit == ["orig"]

    gw.replace_provider(
        "mock_ai",
        lambda _p: (hit.append("replaced"), "v2"),
        authorised_by="sec_admin",
        reason="Approved provider rotation",
    )
    resp2 = gw.submit(_make_req())
    assert resp2.allowed is True
    assert hit == ["orig", "replaced"]
    assert any(e.event_type == "PROVIDER_REPLACED" for e in audit.list_events())


def test_area2_policy_omitted_org_id_and_corrupt_disk_file(tmp_path: Path) -> None:
    """Area 2 (ADV-003 & ADV-004): Org policy always enforced & corrupt file fails closed."""
    ws = tmp_path / "ws"
    pe = PrivacyPolicyEngine(persist_dir=ws)
    pe.register_tenant_organisation("cust_a", "org_a")
    # Org strictly enforces PRIVATE_NO_EXTERNAL_AI.
    pe.save_policy(
        PrivacyPolicyScope(
            policy_id="ppol_org_strict",
            level=PrivacyPolicyLevel.ORGANISATION,
            scope_ref="org_a",
            tenant_id="cust_a",
            processing_mode=ProcessingMode.PRIVATE_NO_EXTERNAL_AI,
        )
    )
    # Customer tries to opt in.
    pe.save_policy(
        PrivacyPolicyScope(
            policy_id="ppol_cust_open",
            level=PrivacyPolicyLevel.CUSTOMER,
            scope_ref="cust_a",
            tenant_id="cust_a",
            processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
            allowed_providers=frozenset({"mock_ai"}),
            allowed_data_categories=frozenset({"schema_metadata"}),
            allowed_purposes=frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION}),
            max_classification_for_ai=DataClassification.INTERNAL,
        )
    )
    # With org_id supplied -> org wins (PRIVATE).
    eff_with_org = pe.evaluate(tenant_id="cust_a", service_code="DATA_PROCESSING", org_id="org_a")
    assert eff_with_org.processing_mode is ProcessingMode.PRIVATE_NO_EXTERNAL_AI

    # ADV-003: Omitting org_id=None STILL enforces tenant's ORGANISATION restriction!
    eff_no_org = pe.evaluate(tenant_id="cust_a", service_code="DATA_PROCESSING", org_id=None)
    assert eff_no_org.processing_mode is ProcessingMode.PRIVATE_NO_EXTERNAL_AI

    # ADV-003: Conflicting supplied org_id raises SecurityError(ACCESS_VIOLATION).
    with pytest.raises(SecurityError) as exc_org:
        pe.evaluate(tenant_id="cust_a", service_code="DATA_PROCESSING", org_id="org_spoofed")
    assert exc_org.value.code is ErrorCode.ACCESS_VIOLATION

    # ADV-004: Corrupted policy JSON preserved untouched; evaluate() fails closed.
    bad_file = ws / "registry" / "privacy_policies" / "corrupt_v1.json"
    bad_file.write_text("{broken-json", encoding="utf-8")
    pe_corrupt = PrivacyPolicyEngine(persist_dir=ws)
    assert pe_corrupt.storage_healthy is False
    assert "corrupt_v1.json" in pe_corrupt.corrupted_files
    assert bad_file.exists() and bad_file.read_text(encoding="utf-8") == "{broken-json"
    eff_corrupt = pe_corrupt.evaluate(
        tenant_id="cust_a", service_code="DATA_PROCESSING", org_id="org_a"
    )
    assert eff_corrupt.processing_mode is ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    assert eff_corrupt.source_policy_refs == ("CORRUPT_STORAGE_FAIL_CLOSED",)


def test_area2_four_level_most_restrictive_and_stale_versions() -> None:
    """Area 2: Verify 4-level intersection & latest-version precedence."""
    org = PrivacyPolicyScope(
        "p_org",
        PrivacyPolicyLevel.ORGANISATION,
        "org_a",
        "cust_a",
        processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
        allowed_providers=frozenset({"p1", "p2"}),
        allowed_data_categories=frozenset({"schema_metadata", "samples"}),
        allowed_purposes=frozenset(
            {AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION, AiTaskPurpose.REPORT_NARRATIVE_SUMMARY}
        ),
        max_classification_for_ai=DataClassification.CONFIDENTIAL,
        allow_sample_values=True,
    )
    cust = PrivacyPolicyScope(
        "p_cust",
        PrivacyPolicyLevel.CUSTOMER,
        "cust_a",
        "cust_a",
        processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
        allowed_providers=frozenset({"p2", "p3"}),
        allowed_data_categories=frozenset({"schema_metadata"}),
        allowed_purposes=frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION}),
        max_classification_for_ai=DataClassification.INTERNAL,
        allow_sample_values=False,
    )
    eff = resolve_effective_policy(
        tenant_id="cust_a",
        org_id="org_a",
        service_code="DATA_PROCESSING",
        policies=(org, cust),
    )
    assert eff.allowed_providers == frozenset({"p2"})
    assert eff.allowed_data_categories == frozenset({"schema_metadata"})
    assert eff.allowed_purposes == frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION})
    assert eff.max_classification_for_ai is DataClassification.INTERNAL
    assert eff.allow_sample_values is False

    # Stale v1 opt-in overridden by newer v2 private.
    pe = PrivacyPolicyEngine()
    pe.save_policy(
        PrivacyPolicyScope(
            "p_ver",
            PrivacyPolicyLevel.CUSTOMER,
            "cust_a",
            "cust_a",
            policy_version=1,
            processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
            allowed_providers=frozenset({"p1"}),
            allowed_data_categories=frozenset({"schema_metadata"}),
            allowed_purposes=frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION}),
        )
    )
    pe.save_policy(
        PrivacyPolicyScope(
            "p_ver",
            PrivacyPolicyLevel.CUSTOMER,
            "cust_a",
            "cust_a",
            policy_version=2,
            processing_mode=ProcessingMode.PRIVATE_NO_EXTERNAL_AI,
        )
    )
    assert (
        pe.evaluate(tenant_id="cust_a", service_code="DATA_PROCESSING").processing_mode
        is ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    )


def test_area3_consent_scope_restart_and_parallel_grant_gap(tmp_path: Path) -> None:
    """Area 3: Scope isolation, restart after revoke, corrupt disk, and dual-grant finding."""
    ws = tmp_path / "ws"
    _audit, _pe, cs, gw, c1 = _setup_opt_in(ws)
    gw.register_provider("mock_ai", lambda _p: ({"ok": True}, "v1"))

    # Wrong purpose / provider / service / customer all denied.
    assert gw.submit(_make_req(purpose=AiTaskPurpose.DOCUMENT_FIELD_ASSIST)).allowed is False
    assert gw.submit(_make_req(provider="other_ai")).allowed is False
    assert gw.submit(_make_req(service="REPORTING_BI")).allowed is False
    assert gw.submit(_make_req(tenant="cust_b")).allowed is False

    # Expired consent denied.
    c_exp = cs.grant_consent(
        tenant_id="cust_exp",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        approved_provider="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="admin",
        expires_at=datetime.now(UTC) - timedelta(seconds=5),
    )
    assert c_exp.consent_id
    assert cs.check_active_consent(
        tenant_id="cust_exp",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        provider_id="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        classification=DataClassification.INTERNAL,
    )[1] == "CONSENT_EXPIRED"

    # Revoke persists across restart!
    cs.revoke_consent(c1.consent_id, tenant_id="cust_a", revoked_by="admin", reason="stop")
    cs_restart = ConsentStore(persist_dir=ws)
    assert cs_restart.check_active_consent(
        tenant_id="cust_a",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        provider_id="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        classification=DataClassification.INTERNAL,
    )[1] == "CONSENT_REVOKED"

    # ADV-005: Granting c3 in the same canonical scope auto-supersedes (revokes) c2!
    c2 = cs_restart.grant_consent(
        tenant_id="cust_a",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        approved_provider="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="admin",
    )
    c3 = cs_restart.grant_consent(
        tenant_id="cust_a",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        approved_provider="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="admin",
    )
    c2_hist = cs_restart.get_history(c2.consent_id, tenant_id="cust_a")
    assert c2_hist[-1].status.value == "REVOKED"

    # Revoking c3 with revoke_scope=True denies the entire canonical scope.
    cs_restart.revoke_consent(c3.consent_id, tenant_id="cust_a", revoked_by="admin", reason="off")
    active_after, code_after = cs_restart.check_active_consent(
        tenant_id="cust_a",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        provider_id="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        classification=DataClassification.INTERNAL,
    )
    assert active_after is None and code_after == "CONSENT_REVOKED"

    # ADV-004: Corrupt consent JSON preserved untouched; check_active_consent() fails closed.
    bad_consent = ws / "registry" / "privacy_consents" / "bad_v1.json"
    bad_consent.write_text("{bad", encoding="utf-8")
    cs_corrupt = ConsentStore(persist_dir=ws)
    assert cs_corrupt.storage_healthy is False
    assert bad_consent.exists() and bad_consent.read_text(encoding="utf-8") == "{bad"
    assert cs_corrupt.check_active_consent(
        tenant_id="cust_a",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        provider_id="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        classification=DataClassification.INTERNAL,
    ) == (None, "CONSENT_STORAGE_CORRUPTED")


def test_area4_audit_tamper_delete_reorder_truncation_and_concurrency(tmp_path: Path) -> None:
    """Area 4: Hash-chain detects modify/delete/reorder, NOT tail truncation (no anchor)."""
    ws = tmp_path / "ws"
    audit = PrivacyAuditLog(persist_dir=ws)

    def _writer(idx: int) -> None:
        audit.record(
            event_type="AI_TRANSFER_DENIED",
            tenant_id="cust_a",
            service_code="DATA_PROCESSING",
            actor_ref=f"w{idx}",
            decision="DENY",
            reason_code="TEST",
        )

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert audit.verify_chain()[0] is True

    log_file = ws / "registry" / "privacy_audit" / "privacy_audit.jsonl"
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 8

    # 1. Modify middle line -> DETECTED.
    mod_ws = tmp_path / "mod"
    (mod_ws / "registry" / "privacy_audit").mkdir(parents=True)
    mod_lines = list(lines)
    obj = json.loads(mod_lines[3])
    obj["decision"] = "ALLOW"
    mod_lines[3] = json.dumps(obj)
    (mod_ws / "registry" / "privacy_audit" / "privacy_audit.jsonl").write_text(
        "\n".join(mod_lines) + "\n", encoding="utf-8"
    )
    assert PrivacyAuditLog(persist_dir=mod_ws).verify_chain()[0] is False

    # 2. Delete middle line -> DETECTED.
    del_ws = tmp_path / "del"
    (del_ws / "registry" / "privacy_audit").mkdir(parents=True)
    del_lines = lines[:2] + lines[3:]
    (del_ws / "registry" / "privacy_audit" / "privacy_audit.jsonl").write_text(
        "\n".join(del_lines) + "\n", encoding="utf-8"
    )
    assert PrivacyAuditLog(persist_dir=del_ws).verify_chain()[0] is False

    # 3. Reorder two lines -> DETECTED.
    re_ws = tmp_path / "re"
    (re_ws / "registry" / "privacy_audit").mkdir(parents=True)
    re_lines = list(lines)
    re_lines[1], re_lines[2] = re_lines[2], re_lines[1]
    (re_ws / "registry" / "privacy_audit" / "privacy_audit.jsonl").write_text(
        "\n".join(re_lines) + "\n", encoding="utf-8"
    )
    assert PrivacyAuditLog(persist_dir=re_ws).verify_chain()[0] is False

    # 4. ADV-006: Tail truncation (dropping last line) IS NOW DETECTED via separate checkpoint!
    tr_ws = tmp_path / "tr"
    (tr_ws / "registry" / "privacy_audit").mkdir(parents=True)
    (tr_ws / "registry" / "privacy_audit_checkpoint").mkdir(parents=True)
    cp_src = ws / "registry" / "privacy_audit_checkpoint" / "audit_checkpoint.json"
    (tr_ws / "registry" / "privacy_audit_checkpoint" / "audit_checkpoint.json").write_text(
        cp_src.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tr_ws / "registry" / "privacy_audit" / "privacy_audit.jsonl").write_text(
        "\n".join(lines[:-1]) + "\n", encoding="utf-8"
    )
    tr_ok, tr_msg = PrivacyAuditLog(persist_dir=tr_ws).verify_chain()
    assert tr_ok is False and "Tail truncation" in tr_msg

    # 5. ADV-004: Corrupt audit line preserved untouched & verify_chain() fails closed.
    bad_ws = tmp_path / "bad"
    (bad_ws / "registry" / "privacy_audit").mkdir(parents=True)
    bad_log = bad_ws / "registry" / "privacy_audit" / "privacy_audit.jsonl"
    bad_log.write_text("{not-json\n", encoding="utf-8")
    bad_audit = PrivacyAuditLog(persist_dir=bad_ws)
    assert bad_audit.storage_healthy is False
    assert bad_audit.verify_chain()[0] is False
    assert bad_log.read_text(encoding="utf-8") == "{not-json\n"


def test_area5_redaction_evasion_limits_and_audit_hygiene() -> None:
    """Area 5 (ADV-008): Obfuscated email/IBAN/digits caught; bare name limitation honest."""
    # Standard patterns caught.
    s_std, c_std, _ = scrub_free_text("mail=a@b.co ssn=123-45-6789 tok=Bearer XYZ123456")
    assert "a@b.co" not in s_std and "123-45-6789" not in s_std and "XYZ123456" not in s_std
    assert c_std["EMAIL"] == 1 and c_std["TAX_ID_US_SSN"] == 1 and c_std["BEARER_TOKEN"] == 1

    # ADV-008 remediations: previously missed evasions are now redacted & flagged uncertain.
    out_obf, c_obf, u_obf = scrub_free_text("alice [at] example [dot] com")
    assert "alice" not in out_obf and c_obf["OBFUSCATED_EMAIL"] == 1 and u_obf is True

    out_iban, c_iban, _u_iban = scrub_free_text("gb29nwbk60161331926819")
    assert "gb29nwbk60161331926819" not in out_iban and c_iban["IBAN_LIKE"] == 1

    out_acct, c_acct, u_acct = scrub_free_text("987654321012")
    assert "987654321012" not in out_acct and c_acct["NUMERIC_ACCOUNT_CANDIDATE"] == 1
    assert u_acct is True

    # Honest documented limitation: bare unlabelled person name without honorific is NOT caught.
    bare_name = "John Smith authorised transfer"
    out_name, _c_name, _u_name = scrub_free_text(bare_name)
    assert out_name == bare_name

    # Audit events contain zero raw free-text content.
    audit, _pe, _cs, gw, _c = _setup_opt_in()
    gw.register_provider("mock_ai", lambda _p: ({"ok": True}, "v1"))
    sentinel = "a@b.co"
    gw.submit(_make_req(free_text={"note": f"private {sentinel}"}))
    dump = json.dumps([e.to_dict() for e in audit.list_events()])
    assert sentinel not in dump


def test_area6_repeated_timeouts_daemon_thread_accumulation() -> None:
    """Area 6 (ADV-007): Bounded bulkhead opens circuit & stops spawning extra threads."""
    _audit, pe, cs, _gw, _c = _setup_opt_in()
    gw = AiDataGateway(
        policy_engine=pe,
        consent_store=cs,
        max_abandoned_workers=2,
    )
    gw.register_provider("mock_ai", lambda _p: (time.sleep(0.35), "v1"))
    t0 = time.monotonic()
    statuses: list[str] = []
    reasons: list[str] = []
    for _ in range(5):
        resp = gw.submit(_make_req(timeout=0.03))
        statuses.append(resp.status)
        reasons.append(resp.reason_code)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.3
    assert statuses == ["UNAVAILABLE_FALLBACK"] * 5
    # First 2 hit timeout and saturate the bulkhead; next 3 fail fast with circuit open!
    assert reasons[:2] == ["PROVIDER_TIMEOUT", "PROVIDER_TIMEOUT"]
    assert reasons[2:] == ["PROVIDER_CIRCUIT_OPEN"] * 3
    assert gw.abandoned_worker_count <= 2
    # Wait for the 2 short mock sleeps to drain and confirm counter recovers cleanly.
    time.sleep(0.45)
    assert gw.abandoned_worker_count == 0


def test_area7_xml_xxe_dtd_entity_expansion_and_no_defusedxml_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Area 7: Block DTD/XXE/billion-laughs/UTF-16-null/ZIP-bomb & fallback without defusedxml."""
    payloads = [
        b'<!DOCTYPE foo [<!ENTITY x "a">]><r>&x;</r>',
        b'<!DOCTYPE lol [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><r>&lol2;</r>',
        "<!DOCTYPE foo>".encode("utf-16-le"),
    ]
    for p in payloads:
        with pytest.raises(SecurityError) as exc:
            safe_xml_fromstring(p)
        assert exc.value.code is ErrorCode.MALICIOUS_FILE_DETECTED

    # Simulate defusedxml unavailable -> raw-byte DTD/ENTITY guard STILL blocks!
    real_import = builtins.__import__

    def _no_defusedxml(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("defusedxml"):
            raise ImportError("simulated missing defusedxml")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_defusedxml)
    with pytest.raises(SecurityError) as exc2:
        safe_xml_fromstring(b'<!DOCTYPE foo [<!ENTITY x "boom">]><r>&x;</r>')
    assert exc2.value.code is ErrorCode.MALICIOUS_FILE_DETECTED
    monkeypatch.setattr(builtins, "__import__", real_import)

    # Malformed XML rejected.
    with pytest.raises(Exception):
        safe_xml_fromstring(b"<unclosed><tag>")

    # Oversized XML & ZIP bomb ratio rejected.
    bomb = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b"A" * 200_000)
    limits = LimitsConfig(
        max_file_size_bytes=5_000_000,
        max_total_input_bytes=5_000_000,
        max_file_count=5,
        max_archive_entries=20,
        max_archive_decompressed_bytes=500_000,
        max_archive_compression_ratio=5.0,
        max_archive_nesting_depth=2,
        max_temp_storage_bytes=10_000_000,
        execution_timeout_seconds=10,
        max_error_rate_percent=5.0,
        csv_chunk_size_rows=100,
    )
    with zipfile.ZipFile(bomb, "r") as zf:
        with pytest.raises(SecurityError) as exc_b:
            validate_zip_central_directory(zf, limits)
        assert exc_b.value.code is ErrorCode.ARCHIVE_BOMB_DETECTED

    big_xml = tmp_path / "big.xlsx"
    with zipfile.ZipFile(big_xml, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("xl/workbook.xml", b"<workbook>" + b"x" * 2000 + b"</workbook>")
    with zipfile.ZipFile(big_xml, "r") as zf:
        info = zf.getinfo("xl/workbook.xml")
        budget = ArchiveBudget(max_total_bytes=10_000, max_compression_ratio=50.0)
        with pytest.raises((SecurityError, InputError)):
            read_bounded_xml_bytes(zf, info, budget, max_entry_bytes=500)


def test_area8_tenant_isolation_and_manipulated_identifiers(tmp_path: Path) -> None:
    """Area 8: Cross-tenant rejection on policies, consents, profiles, audit & IDs."""
    ws = tmp_path / "ws"
    audit, pe, cs, _gw, c = _setup_opt_in(ws, tenant="cust_a", org="org_a")
    pstore = MappingProfileStore(persist_dir=ws)
    svc = IntelligentSchemaMappingService(profile_store=pstore)
    s = discover_schema_from_rows([["x"], ["1"]], source_filename="a.csv", source_format="csv")
    req = svc.build_mapping_request(
        s, (CanonicalFieldSpec(name="x", expected_type=InferredDataType.INTEGER),),
        tenant_id="cust_a", customer_ref="cust_a",
    )
    prof = svc.approve_and_save_profile(req, approved_by="admin_a")

    with pytest.raises(SecurityError) as e_c:
        cs.revoke_consent(c.consent_id, tenant_id="cust_b", revoked_by="attacker", reason="x")
    assert e_c.value.code is ErrorCode.ACCESS_VIOLATION

    with pytest.raises(SecurityError) as e_p:
        pstore.get_profile(prof.profile_id, tenant_id="cust_b")
    assert e_p.value.code is ErrorCode.ACCESS_VIOLATION

    assert audit.list_events(tenant_id="cust_b") == ()

    # Manipulated identifiers rejected.
    for bad in ("../cust_b", "cust_a\x00cust_b", "a/b", "a\\b"):
        with pytest.raises(SecurityError) as e_id:
            validate_identifier(bad)
        assert e_id.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED
    for bad_rel in ("../cust_b", "cust_a\x00cust_b", "a\\b", "/etc/passwd"):
        with pytest.raises(SecurityError) as e_rp:
            resolve_safe_path(ws, bad_rel)
        assert e_rp.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED
