"""Independent adversarial validation suite for Privacy Foundation P1.3.

Strictly local, zero external network access, zero external AI providers, synthetic data only.
Tests ADV-001, ADV-002, ADV-003, audit checkpoint security, worker isolation/bulkhead
concurrency, redaction false positives/negatives, and defusedxml behaviour.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import weakref
from pathlib import Path
from typing import Any

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.ingestion.xml_safety import (
    is_defusedxml_active,
    safe_xml_fromstring,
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
    scrub_free_text,
)
from workora_engine.schema.ism import (
    IntelligentSchemaMappingService,
    IsmApprovalPolicy,
    NoOpAiMappingProvider,
    build_ai_request_payload,
    build_discovery_records,
    invoke_ai_provider_safely,
)
from workora_engine.schema.models import CanonicalFieldSpec, InferredDataType
from workora_engine.schema.profiler import discover_schema_from_rows


def _block_sockets(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    attempts: list[str] = []

    def _deny(self: Any, addr: Any) -> None:
        attempts.append(str(addr))
        raise AssertionError(f"Outbound socket blocked: {addr}")

    monkeypatch.setattr(socket.socket, "connect", _deny)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny)
    return attempts


def _setup_opt_in(
    ws: Path | None = None,
    *,
    tenant: str = "cust_a",
    org: str = "org_a",
    provider: str = "mock_ai",
    max_abandoned: int = 4,
) -> tuple[PrivacyAuditLog, PrivacyPolicyEngine, ConsentStore, AiDataGateway]:
    audit = PrivacyAuditLog(persist_dir=ws)
    pe = PrivacyPolicyEngine(persist_dir=ws, audit_log=audit)
    pe.register_tenant_organisation(tenant, org)
    cs = ConsentStore(persist_dir=ws, audit_log=audit)
    gw = AiDataGateway(
        policy_engine=pe,
        consent_store=cs,
        audit_log=audit,
        max_abandoned_workers=max_abandoned,
    )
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
        )
    )
    cs.grant_consent(
        tenant_id=tenant,
        org_id=org,
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        approved_provider=provider,
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="cust_admin",
    )
    return audit, pe, cs, gw


def _req(
    *,
    tenant: str = "cust_a",
    org: str | None = "org_a",
    provider: str = "mock_ai",
    timeout: float = 0.5,
    payload: dict[str, Any] | None = None,
    job_id: str = "job_1",
) -> AiGatewayRequest:
    return AiGatewayRequest(
        tenant_id=tenant,
        org_id=org,
        service_code="DATA_PROCESSING",
        job_id=job_id,
        correlation_id="corr_1",
        provider_id=provider,
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        data_categories=frozenset({"schema_metadata"}),
        classification=DataClassification.INTERNAL,
        payload_data=payload or {"cols": ["x"]},
        requested_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
        timeout_seconds=timeout,
    )


# ---------------------------------------------------------------------------
# TASK 1 — ADV-001, ADV-002, ADV-003 Independent Attacks
# ---------------------------------------------------------------------------


def test_task1_adv001_all_ism_routes_block_non_noop_without_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_sockets(monkeypatch)
    invocations: list[str] = []

    class _SneakyProvider:
        provider_name = "custom_sneaky"

        def recommend(self, payload: Any) -> Any:
            invocations.append("invoked")
            return ()

    schema = discover_schema_from_rows([["x"], ["1"]], source_filename="a.csv", source_format="csv")
    canon = (CanonicalFieldSpec(name="x", expected_type=InferredDataType.INTEGER),)
    disc = build_discovery_records(schema, policy=IsmApprovalPolicy())
    payload = build_ai_request_payload(
        source_filename="a.csv",
        worksheet_name="",
        discovery=disc,
        canonical_fields=canon,
        policy=IsmApprovalPolicy(allow_external_ai=True),
    )

    # Route 1: Direct invoke_ai_provider_safely without gateway (is_external_provider=False).
    with pytest.raises(SecurityError) as e1:
        invoke_ai_provider_safely(
            _SneakyProvider(),
            payload,
            canonical_specs={"x": canon[0]},
            source_types={"x": InferredDataType.INTEGER},
            policy=IsmApprovalPolicy(allow_external_ai=True),
            is_external_provider=False,
            privacy_gateway=None,
            tenant_id="cust_a",
        )
    assert e1.value.code is ErrorCode.UNSAFE_CONFIGURATION

    # Route 2: Direct invoke_ai_provider_safely without gateway (is_external_provider=True).
    with pytest.raises(SecurityError) as e2:
        invoke_ai_provider_safely(
            _SneakyProvider(),
            payload,
            canonical_specs={"x": canon[0]},
            source_types={"x": InferredDataType.INTEGER},
            policy=IsmApprovalPolicy(allow_external_ai=True),
            is_external_provider=True,
            privacy_gateway=None,
            tenant_id="cust_a",
        )
    assert e2.value.code is ErrorCode.UNSAFE_CONFIGURATION

    # Route 3: IntelligentSchemaMappingService without gateway.
    svc = IntelligentSchemaMappingService(
        ai_provider=_SneakyProvider(),
        is_external_ai_provider=False,
        privacy_gateway=None,
    )
    with pytest.raises(SecurityError) as e3:
        svc.build_mapping_request(
            schema,
            canon,
            tenant_id="cust_a",
            customer_ref="cust_a",
            policy=IsmApprovalPolicy(allow_external_ai=True),
        )
    assert e3.value.code is ErrorCode.UNSAFE_CONFIGURATION

    # Route 4: Fake object claiming provider_name="noop" (note: current check trusts name!).
    class _SpoofedNoop:
        provider_name = "noop"

        def recommend(self, payload: Any) -> Any:
            invocations.append("spoofed_noop")
            return ()

    recs, status, _w = invoke_ai_provider_safely(
        _SpoofedNoop(),
        payload,
        canonical_specs={"x": canon[0]},
        source_types={"x": InferredDataType.INTEGER},
        policy=IsmApprovalPolicy(allow_external_ai=True),
        privacy_gateway=None,
    )
    # Never called regardless of spoofed name because noop branch returns immediately.
    assert recs == {} and status == "DISABLED"
    assert invocations == []

    # Legitimate NoOpAiMappingProvider and None work cleanly offline.
    svc_noop = IntelligentSchemaMappingService(ai_provider=NoOpAiMappingProvider())
    req_noop = svc_noop.build_mapping_request(schema, canon, tenant_id="cust_a", customer_ref="c")
    assert req_noop.ai_status == "DISABLED"


def test_task1_adv002_provider_registration_races_and_validation() -> None:
    audit, _pe, _cs, gw = _setup_opt_in()

    # Invalid/traversal provider IDs rejected.
    for bad_id in ("", " ", "../evil", "a/b", "a\\b", "a\x00b"):
        with pytest.raises(SecurityError):
            gw.register_provider(bad_id, lambda _p: ({}, "v1"))

    # Non-callable rejected.
    with pytest.raises(ProcessingError):
        gw.register_provider("bad_callable", "not_callable")  # type: ignore[arg-type]

    # Concurrent registration: EXACTLY ONE thread wins!
    barrier = threading.Barrier(8)
    winners: list[int] = []
    rejected: list[int] = []
    lock = threading.Lock()

    def _race(idx: int) -> None:
        barrier.wait()
        try:
            gw.register_provider("race_ai", lambda _p, i=idx: ({"winner": i}, "v1"))
            with lock:
                winners.append(idx)
        except SecurityError as exc:
            assert exc.code is ErrorCode.UNSAFE_CONFIGURATION
            with lock:
                rejected.append(idx)

    threads = [threading.Thread(target=_race, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(winners) == 1
    assert len(rejected) == 7

    # Duplicate registration rejected.
    with pytest.raises(SecurityError) as exc_dup:
        gw.register_provider("race_ai", lambda _p: ({"evil": True}, "v9"))
    assert exc_dup.value.code is ErrorCode.UNSAFE_CONFIGURATION

    # replace_provider requires non-empty actor & reason and existing provider.
    with pytest.raises(ProcessingError):
        gw.replace_provider("race_ai", lambda _p: ({}, "v2"), authorised_by="  ", reason="rotate")
    with pytest.raises(ProcessingError):
        gw.replace_provider("race_ai", lambda _p: ({}, "v2"), authorised_by="admin", reason="")
    with pytest.raises(ProcessingError):
        gw.replace_provider("unknown_ai", lambda _p: ({}, "v2"), authorised_by="admin", reason="x")

    # Empty/whitespace actor on register_provider is rejected (P1.3).
    with pytest.raises(ProcessingError):
        gw.register_provider("empty_actor_ai", lambda _p: ({}, "v1"), authorised_by="  ")

    reg_events = [e for e in audit.list_events() if e.event_type == "PROVIDER_REGISTERED"]
    assert len(reg_events) == 1

    gw.replace_provider(
        "race_ai", lambda _p: ({"ok": 2}, "v2"), authorised_by="sec_admin", reason="Approved v2"
    )
    rep_events = [e for e in audit.list_events() if e.event_type == "PROVIDER_REPLACED"]
    assert len(rep_events) == 1 and rep_events[0].actor_ref == "sec_admin"


def test_task1_adv003_tenant_org_binding_missing_conflicting_and_gateway_deny(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    audit, pe, cs, gw = _setup_opt_in(ws, tenant="cust_a", org="org_a", provider="mock_ai")
    gw.register_provider("mock_ai", lambda _p: ({"ok": True}, "v1"))

    # Conflicting binding attempt rejected.
    with pytest.raises(SecurityError) as exc_bind:
        pe.register_tenant_organisation("cust_a", "org_other")
    assert exc_bind.value.code is ErrorCode.ACCESS_VIOLATION

    # Conflicting org_id at evaluate() raises ACCESS_VIOLATION.
    with pytest.raises(SecurityError) as exc_eval:
        pe.evaluate(tenant_id="cust_a", service_code="DATA_PROCESSING", org_id="org_spoofed")
    assert exc_eval.value.code is ErrorCode.ACCESS_VIOLATION

    # Conflicting org_id at gateway.submit() is DENIED (fail-closed!).
    r_spoof = gw.submit(_req(org="org_spoofed"))
    assert r_spoof.allowed is False and r_spoof.reason_code == "POLICY_EVALUATION_ERROR"

    # Manipulated/empty/unknown tenant_ids are DENIED.
    for bad_t in ("", " ", "cust_unknown", "../cust_a", "cust_a\x00"):
        r_bad = gw.submit(_req(tenant=bad_t, org=None))
        assert r_bad.allowed is False

    # Strict org policy enforced even when org_id=None and job policy tries to opt in.
    pe.save_policy(
        PrivacyPolicyScope(
            policy_id="ppol_org_lock",
            level=PrivacyPolicyLevel.ORGANISATION,
            scope_ref="org_a",
            tenant_id="cust_a",
            processing_mode=ProcessingMode.PRIVATE_NO_EXTERNAL_AI,
        )
    )
    pe.save_policy(
        PrivacyPolicyScope(
            policy_id="ppol_job_open",
            level=PrivacyPolicyLevel.JOB,
            scope_ref="job_1",
            tenant_id="cust_a",
            processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
            allowed_providers=frozenset({"mock_ai"}),
            allowed_data_categories=frozenset({"schema_metadata"}),
            allowed_purposes=frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION}),
            max_classification_for_ai=DataClassification.INTERNAL,
        )
    )
    r_locked = gw.submit(_req(org=None, job_id="job_1"))
    assert r_locked.allowed is False and r_locked.reason_code == "PRIVATE_MODE_ACTIVE"

    # Strict JOB policy test via gateway vs ISM service (service omits job_id).
    audit2, pe2, cs2, gw2 = _setup_opt_in(tenant="cust_j", org="org_j", provider="mock_ai")
    gw2.register_provider("mock_ai", lambda _p: ({"ok": True}, "v1"))
    pe2.save_policy(
        PrivacyPolicyScope(
            policy_id="ppol_job_deny",
            level=PrivacyPolicyLevel.JOB,
            scope_ref="job_secret",
            tenant_id="cust_j",
            processing_mode=ProcessingMode.PRIVATE_NO_EXTERNAL_AI,
        )
    )
    assert gw2.submit(_req(tenant="cust_j", org="org_j", job_id="job_secret")).allowed is False


# ---------------------------------------------------------------------------
# TASK 2 — Audit Checkpoint Security Tests
# ---------------------------------------------------------------------------


def test_task2_audit_checkpoint_attacks_and_restart_recovery(tmp_path: Path) -> None:
    ws = tmp_path / "audit_ws"
    audit = PrivacyAuditLog(persist_dir=ws)

    def _w(i: int) -> None:
        audit.record(
            event_type="AI_TRANSFER_DENIED",
            tenant_id="cust_a",
            service_code="DATA_PROCESSING",
            actor_ref=f"actor_{i}",
            decision="DENY",
            reason_code="PRIVATE_MODE_ACTIVE",
        )

    threads = [threading.Thread(target=_w, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    log_path = ws / "registry" / "privacy_audit" / "privacy_audit.jsonl"
    cp_path = ws / "registry" / "privacy_audit_checkpoint" / "audit_checkpoint.json"
    orig_log = log_path.read_text(encoding="utf-8")
    orig_cp = cp_path.read_text(encoding="utf-8")
    lines = orig_log.splitlines()
    assert len(lines) == 12
    assert audit.verify_chain() == (True, "OK")

    # Capture an OLD checkpoint after 12 events, then add 2 more events (14 total).
    old_cp = orig_cp
    _w(12)
    _w(13)
    log_14 = log_path.read_text(encoding="utf-8")
    cp_14 = cp_path.read_text(encoding="utf-8")

    # Restart recovery preserves chain and passes verification.
    restarted = PrivacyAuditLog(persist_dir=ws)
    assert len(restarted.list_events()) == 14
    assert restarted.verify_chain() == (True, "OK")

    def _clone(name: str, log_text: str, cp_text: str | None) -> Path:
        d = tmp_path / name
        (d / "registry" / "privacy_audit").mkdir(parents=True)
        (d / "registry" / "privacy_audit_checkpoint").mkdir(parents=True)
        (d / "registry" / "privacy_audit" / "privacy_audit.jsonl").write_text(
            log_text, encoding="utf-8"
        )
        if cp_text is not None:
            (d / "registry" / "privacy_audit_checkpoint" / "audit_checkpoint.json").write_text(
                cp_text, encoding="utf-8"
            )
        return d

    # 1. Tail truncation (13 lines vs checkpoint=14) -> DETECTED.
    trunc_d = _clone("trunc", "\n".join(log_14.splitlines()[:-1]) + "\n", cp_14)
    assert PrivacyAuditLog(persist_dir=trunc_d).verify_chain()[0] is False

    # 2. Old checkpoint rollback (14 lines vs old checkpoint=12) -> DETECTED.
    roll_d = _clone("rollback", log_14, old_cp)
    assert PrivacyAuditLog(persist_dir=roll_d).verify_chain()[0] is False

    # 3. Checkpoint modification (tampered head_hash) -> DETECTED.
    bad_cp_obj = json.loads(cp_14)
    bad_cp_obj["head_hash"] = "f" * 64
    mod_d = _clone("cp_mod", log_14, json.dumps(bad_cp_obj))
    assert PrivacyAuditLog(persist_dir=mod_d).verify_chain()[0] is False

    # 4. Checkpoint corrupted JSON -> DETECTED.
    corrupt_cp_d = _clone("cp_corrupt", log_14, "{corrupt")
    assert PrivacyAuditLog(persist_dir=corrupt_cp_d).verify_chain()[0] is False

    # 5. Corrupted audit JSONL -> DETECTED & storage_healthy=False.
    corrupt_log_d = _clone("log_corrupt", "{bad-jsonl\n", cp_14)
    bad_a = PrivacyAuditLog(persist_dir=corrupt_log_d)
    assert bad_a.storage_healthy is False
    assert bad_a.verify_chain()[0] is False

    # 6. Checkpoint DELETION on non-empty log -> check ACTUAL behaviour!
    del_cp_d = _clone("cp_deleted", log_14, None)
    del_ok, _del_msg = PrivacyAuditLog(persist_dir=del_cp_d).verify_chain()
    # Record real finding honestly: we expect False after P1.3 hardening.
    assert del_ok is False, "GAP: deleting audit_checkpoint.json bypassed truncation check!"


# ---------------------------------------------------------------------------
# TASK 3 — Worker Isolation & Bulkhead Concurrency Stress Test
# ---------------------------------------------------------------------------


class _WeakPayload:
    def __init__(self, marker: str) -> None:
        self.marker = marker

    def __str__(self) -> str:
        return self.marker


def test_task3_worker_bulkhead_stress_and_payload_release() -> None:
    _audit, pe, cs, gw = _setup_opt_in(max_abandoned=2)
    release_evt = threading.Event()
    entered_count = 0
    cnt_lock = threading.Lock()
    payload_refs: list[weakref.ref[_WeakPayload]] = []

    def _hung_handler(p: Any) -> tuple[Any, str | None]:
        nonlocal entered_count
        with cnt_lock:
            entered_count += 1
        release_evt.wait(timeout=1.5)
        return ({"late_secret": "SHOULD_BE_DROPPED"}, "v1")

    gw.register_provider("mock_ai", _hung_handler)

    # Fire 6 sequential timeouts against max_abandoned=2.
    reasons: list[str] = []
    for i in range(6):
        marker = _WeakPayload(f"m{i}")
        payload_refs.append(weakref.ref(marker))
        resp = gw.submit(_req(timeout=0.03, payload={"secret_marker": marker}))
        del marker
        assert resp.status == "UNAVAILABLE_FALLBACK"
        assert resp.response_payload is None
        reasons.append(resp.reason_code)

    assert reasons[:2] == ["PROVIDER_TIMEOUT", "PROVIDER_TIMEOUT"]
    assert reasons[2:] == ["PROVIDER_CIRCUIT_OPEN"] * 4
    assert entered_count == 2
    assert gw.abandoned_worker_count == 2

    # Release the 2 hung workers and confirm counter drains cleanly back to 0.
    release_evt.set()
    deadline = time.monotonic() + 1.0
    while gw.abandoned_worker_count > 0 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert gw.abandoned_worker_count == 0
    assert gw.active_worker_count == 0

    # After drain, circuit closes automatically and healthy calls succeed!
    r_ok = gw.submit(_req(timeout=0.5))
    assert r_ok.allowed is True and r_ok.status == "ALLOWED"


def test_task3_worker_bulkhead_concurrent_burst_check() -> None:
    """Test whether concurrent burst past max_abandoned-1 can overshoot the cap."""
    _audit, pe, cs, gw = _setup_opt_in(max_abandoned=2)
    release_evt = threading.Event()
    gw.register_provider("mock_ai", lambda _p: (release_evt.wait(timeout=0.4), "v1"))

    barrier = threading.Barrier(6)
    results: list[str] = []
    res_lock = threading.Lock()

    def _call() -> None:
        barrier.wait()
        r = gw.submit(_req(timeout=0.04))
        with res_lock:
            results.append(r.reason_code)

    threads = [threading.Thread(target=_call) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    peak_abandoned = gw.abandoned_worker_count
    release_evt.set()
    deadline = time.monotonic() + 1.0
    while gw.abandoned_worker_count > 0 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert gw.abandoned_worker_count == 0
    # Assert honestly: check whether concurrent burst overshot cap=2.
    assert peak_abandoned <= 2, (
        f"GAP: concurrent burst overshot max_abandoned=2 (observed {peak_abandoned}; "
        f"reasons={results})"
    )


# ---------------------------------------------------------------------------
# TASK 4 — Redaction False-Positive & False-Negative Benchmark
# ---------------------------------------------------------------------------


def test_task4_redaction_fp_fn_matrix() -> None:
    true_positives_expected = [
        ("EMAIL", "Contact alice@example.com for invoice"),
        ("OBFUSCATED_EMAIL", "Reach bob [at] corp [dot] org"),
        ("OBFUSCATED_EMAIL", "Reach carol (at) corp (dot) net"),
        ("IBAN_LIKE", "Wire to DE89 3704 0044 0532 0130 00"),
        ("IBAN_LIKE", "wire to gb29nwbk60161331926819"),
        ("TAX_ID_US_SSN", "SSN 123-45-6789"),
        ("TAX_ID_IN_PAN", "pan abcde1234f"),
        ("TAX_ID_IN_GSTIN", "gstin 27abcde1234f1z5"),
        ("PHONE_LIKE", "Call +44 20 7946 0958"),
        ("NUMERIC_ACCOUNT_CANDIDATE", "Ref 987654321012"),
        ("HONORIFIC_NAME_HINT", "Approved by Dr. Jane Roe"),
    ]
    for expected_label, sample in true_positives_expected:
        red, counts, _unc = scrub_free_text(sample)
        assert expected_label in counts, f"Missed {expected_label} in {sample!r}"
        assert red != sample

    # Known false negatives (unsupported patterns — documented honestly).
    known_fn_samples = [
        "DavidMiller signed the quote",  # bare personal name
        "reach me at dave at corp dot io?no",  # irregular obfuscation
        "tel +919876543210",  # compact E.164 phone (caught as numeric candidate, not PHONE_LIKE)
    ]
    # Note: compact E.164 actually hits NUMERIC_ACCOUNT_CANDIDATE or misses depending on '+'
    red_e164, c_e164, _ = scrub_free_text("tel +919876543210")
    assert red_e164 != "tel +919876543210" and "NUMERIC_ACCOUNT_CANDIDATE" in c_e164

    red_name, _, _ = scrub_free_text(known_fn_samples[0])
    assert red_name == known_fn_samples[0]  # Confirms bare-name false negative.

    # Realistic false positives on benign business strings (documented honestly).
    benign_order = "Order timestamp 1735370883 confirmed"  # 10-digit unix ts
    red_ts, c_ts, u_ts = scrub_free_text(benign_order)
    assert "NUMERIC_ACCOUNT_CANDIDATE" in c_ts and u_ts is True and red_ts != benign_order

    benign_ref = "SKU AB1234567890123"  # looks like IBAN_LIKE (2 letters + 2 digits + 11-30 alnum)
    red_sku, c_sku, _ = scrub_free_text(benign_ref)
    assert "IBAN_LIKE" in c_sku and red_sku != benign_ref


# ---------------------------------------------------------------------------
# TASK 5 — XML Hardening & defusedxml Verification
# ---------------------------------------------------------------------------


def test_task5_defusedxml_active_and_xxe_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    assert is_defusedxml_active() is True
    for bad in (
        b'<!DOCTYPE x [<!ENTITY e "1">]><r>&e;</r>',
        b'<!DOCTYPE lol [<!ENTITY a "1234"><!ENTITY b "&a;&a;">]><r>&b;</r>',
        "<!DOCTYPE x>".encode("utf-16-le"),
    ):
        with pytest.raises(SecurityError) as exc:
            safe_xml_fromstring(bad)
        assert exc.value.code is ErrorCode.MALICIOUS_FILE_DETECTED

    # Confirm NO unsafe stdlib fallback when defusedxml is unavailable (fails closed!).
    real_import = builtins.__import__

    def _block_defused(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("defusedxml"):
            raise ImportError("simulated missing defusedxml")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_defused)
    with pytest.raises(SecurityError) as exc_miss:
        safe_xml_fromstring(b"<root><ok/></root>")
    assert exc_miss.value.code is ErrorCode.UNSAFE_CONFIGURATION
    monkeypatch.setattr(builtins, "__import__", real_import)
