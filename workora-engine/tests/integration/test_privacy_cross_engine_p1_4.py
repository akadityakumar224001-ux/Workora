"""Cross-engine privacy integration & release-gate suite (WORKORA P1.4).

Exercises real execution paths across:
1. Data Processing & Consolidation (E3-E5 + E7 + ISM)
2. PDF & Invoice Extraction (DEX-1/2/4/5/6/7/8)
3. Reports & Business Intelligence (RBI-1/4/5/8)
plus shared storage, artifact registry, logging, exceptions, policy, consent,
audit, and AI gateway components.

Strictly local, synthetic canary data only, zero network egress, zero live AI.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import socket
import threading
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.logging import JsonLogFormatter
from workora_engine.core.models import ExecutionId, FileId, JobId, utc_now
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    PublicationStatus,
)
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.exceptions import QualityDimension
from workora_engine.ingestion import ingest_files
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
)
from workora_engine.processing.data_processing_pipeline import DataProcessingPipelineInputs
from workora_engine.schema import discover_schemas_from_ingestion
from workora_engine.schema.ism import (
    IntelligentSchemaMappingService,
    MappingProfileStore,
    NoOpAiMappingProvider,
)
from workora_engine.schema.models import CanonicalFieldSpec, InferredDataType, MappingPolicy
from workora_engine.services.data_processing import (
    ConsolidationConfig,
    FieldStandardisationConfig,
    OutputFormat,
    SourceRecord,
    UnmappedColumnPolicy,
    consolidate_datasets,
)
from workora_engine.services.document_extraction import (
    DocumentMetadataStore,
    analyze_document_dex4,
    extract_documents_dex5,
    extract_pdf_document,
    ingest_document_stream,
    validate_documents_dex6,
)
from workora_engine.services.document_extraction.dex7_models import (
    AuthenticatedReviewer,
    ReviewPermission,
    ReviewRole,
)
from workora_engine.services.document_extraction.dex7_security_and_audit import (
    require_permission,
)
from workora_engine.services.document_extraction.dex8_orchestrator import (
    resolve_dex_processing_mode,
)
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregationMethod,
    CalculationRequest,
    CalculationRequestId,
    CurrencyPolicyMode,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricId,
    MetricInputBinding,
    MetricRegistry,
    PeriodWindow,
    ReportingCalculationService,
    ReportingIngestionService,
    SourceInputSpec,
)
from workora_engine.services.reporting.report_service import resolve_rbi_processing_mode
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.validation import (
    QualityAssessmentConfig,
    QualityRule,
    RuleType,
    assess_data_quality,
)

# Synthetic-only canary values (never real customer data).
_CANARY_EMAIL = "synth.person@example.invalid"
_CANARY_PHONE = "+44 20 7946 0999"
_CANARY_PAN = "ABCDE9999F"
_CANARY_GSTIN = "27ABCDE9999F1Z5"
_CANARY_IBAN = "GB29NWBK60161331999999"
_CANARY_ACCOUNT = "998877665544"
_CANARY_NAME = "Jordan Synth"
_CANARY_SECRET = "sk-synth-canary-00000000"


def _block_network(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    attempts: list[str] = []

    def _deny(self: Any, addr: Any) -> None:
        attempts.append(str(addr))
        raise AssertionError(f"Outbound socket connection blocked: {addr}")

    monkeypatch.setattr(socket.socket, "connect", _deny)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny)
    return attempts


def _limits() -> LimitsConfig:
    return LimitsConfig(
        max_file_size_bytes=10 * 1024 * 1024,
        max_total_input_bytes=20 * 1024 * 1024,
        max_file_count=20,
        max_archive_entries=100,
        max_archive_decompressed_bytes=20 * 1024 * 1024,
        max_archive_compression_ratio=50.0,
        max_archive_nesting_depth=2,
        max_temp_storage_bytes=50 * 1024 * 1024,
        execution_timeout_seconds=30,
        max_error_rate_percent=10.0,
        csv_chunk_size_rows=1000,
    )


def _canon() -> tuple[CanonicalFieldSpec, ...]:
    return (
        CanonicalFieldSpec(
            name="customer_id",
            description="Customer identifier",
            expected_type=InferredDataType.IDENTIFIER,
            required=True,
        ),
        CanonicalFieldSpec(
            name="invoice_date",
            description="Invoice date",
            expected_type=InferredDataType.DATE,
            required=True,
        ),
        CanonicalFieldSpec(
            name="total_amount",
            description="Invoice total",
            expected_type=InferredDataType.DECIMAL,
            required=True,
        ),
    )


def _minimal_pdf(text: str) -> bytes:
    """Build a minimal valid digital PDF containing `text` (no external libraries)."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1", errors="replace")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        ),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


def _setup_privacy(
    ws: Path | None = None,
    *,
    tenant: str = "tenant_a",
    org: str = "org_a",
    service: str = "DATA_PROCESSING",
    purpose: AiTaskPurpose = AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
    provider: str = "mock_gw_ai",
) -> tuple[PrivacyAuditLog, PrivacyPolicyEngine, ConsentStore, AiDataGateway]:
    audit = PrivacyAuditLog(persist_dir=ws)
    pe = PrivacyPolicyEngine(persist_dir=ws, audit_log=audit)
    pe.register_tenant_organisation(tenant, org)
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
            allowed_purposes=frozenset({purpose}),
            max_classification_for_ai=DataClassification.INTERNAL,
        )
    )
    cs.grant_consent(
        tenant_id=tenant,
        org_id=org,
        service_code=service,
        task_purpose=purpose,
        approved_provider=provider,
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="org_admin",
    )
    return audit, pe, cs, gw


# ---------------------------------------------------------------------------
# PHASE B — Cross-Engine Policy & Gateway Enforcement
# ---------------------------------------------------------------------------


def test_phase_b_all_three_engines_default_private_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    net_attempts = _block_network(monkeypatch)
    ws = tmp_path / "ws"
    storage = LocalStorageBackend(ws)

    # 1. Data Processing & Consolidation default mode + real deterministic run.
    dp_inputs = DataProcessingPipelineInputs(
        limits=_limits(),
        mapping_policy=MappingPolicy(schema_version="v1", canonical_fields=_canon()),
        consolidation_config=ConsolidationConfig(
            canonical_column_order=("customer_id", "invoice_date", "total_amount"),
            field_configs={
                "customer_id": FieldStandardisationConfig(
                    "customer_id", InferredDataType.IDENTIFIER, required=True
                ),
                "invoice_date": FieldStandardisationConfig(
                    "invoice_date", InferredDataType.DATE, required=True
                ),
                "total_amount": FieldStandardisationConfig(
                    "total_amount", InferredDataType.DECIMAL, required=True
                ),
            },
            unmapped_policy=UnmappedColumnPolicy.RETAIN_SEPARATE,
            output_formats=(OutputFormat.CSV,),
        ),
        quality_config=QualityAssessmentConfig(rules=()),
    )
    assert dp_inputs.effective_processing_mode is ProcessingMode.PRIVATE_NO_EXTERNAL_AI

    csv_path = tmp_path / "sales.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(
            [
                ["customer_id", "invoice_date", "total_amount"],
                ["C001", "2026-01-10", "120.50"],
                ["C002", "2026-01-11", "80.00"],
            ]
        )
    ing = ingest_files([csv_path], limits=_limits(), storage=storage)
    schema = discover_schemas_from_ingestion(ing, storage=storage, limits=_limits())[0]
    ism = IntelligentSchemaMappingService(
        profile_store=MappingProfileStore(persist_dir=ws),
        ai_provider=NoOpAiMappingProvider(),
    )
    mreq = ism.build_mapping_request(schema, _canon(), tenant_id="tenant_a", customer_ref="ca")
    assert mreq.ai_status == "DISABLED"
    cons_src = ism.prepare_e5_consolidation_source(
        file_metadata=ing.accepted_files[0], schema=schema, request=mreq
    )
    cons_res = consolidate_datasets(
        [cons_src],
        dp_inputs.consolidation_config,
        limits=_limits(),
        storage=storage,
    )
    assert cons_res.output_record_count == 2

    # 2. PDF & Invoice Extraction default mode + real deterministic pipeline (DEX-1..6).
    assert resolve_dex_processing_mode(None) is ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    pdf_bytes = _minimal_pdf("INVOICE INV-1001 Total 200.50 Date 2026-01-10")
    from workora_engine.storage import TenantExecutionContext

    priv_ctx = TenantExecutionContext(
        tenant_id="tenant_a", org_id="org_a", actor_id="pytest", verified_by_auth_layer=True
    )
    meta_store = DocumentMetadataStore(persist_dir=ws / "dex_meta", context=priv_ctx)
    dex_ing = ingest_document_stream(
        io.BytesIO(pdf_bytes),
        original_filename="inv.pdf",
        job_id=JobId.generate(),
        execution_id=ExecutionId.generate(),
        storage=storage,
        metadata_store=meta_store,
    )
    parsed = extract_pdf_document(dex_ing, storage=storage)
    classified = analyze_document_dex4(parsed)
    extracted = extract_documents_dex5(classified)
    validated = validate_documents_dex6(extracted)
    assert len(extracted.records) == 1 and len(validated.reports) == 1

    # 3. Reports & BI default mode + real deterministic calculation (RBI-1/4/5).
    assert resolve_rbi_processing_mode(None) is ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    rbi_ing = ReportingIngestionService(storage, tenant_context=priv_ctx).ingest_sources(
        [SourceInputSpec(path=csv_path, source_name="S", dataset_name="S")]
    )
    assert rbi_ing.sources[0].validation_status.value == "ACCEPTED"
    reg = MetricRegistry(persist_dir=ws / "rbi_metrics", context=priv_ctx)
    metric = MetricDefinition(
        metric_id=MetricId.generate(),
        name="rev",
        display_name="Total Revenue",
        description="Sum of total_amount",
        business_definition="Sum total_amount",
        category=MetricCategory.SALES,
        formula_expression="SUM(total_amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("S", "total_amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="txn",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="USD"
        ),
    )
    reg.register_metric(metric)
    approved = reg.approve_metric(metric.metric_id, approved_by="qa")
    calc = ReportingCalculationService(reg).execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=approved.metric_id,
            metric_version="1.0.0",
            reporting_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
        ),
        [{"total_amount": "120.50"}, {"total_amount": "80.00"}],
    )
    assert calc.overall_value == Decimal("200.50")
    assert net_attempts == []


def test_phase_b_gateway_required_and_engine_service_scoped_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_network(monkeypatch)
    calls: list[str] = []

    class _MockAdapter:
        provider_name = "mock_gw_ai"

        def recommend(self, payload: Any) -> Any:
            calls.append("direct_should_never_happen")
            return ()

    # Direct non-NoOp adapter without gateway ALWAYS fails closed.
    schema_svc = IntelligentSchemaMappingService(
        ai_provider=_MockAdapter(), is_external_ai_provider=False, privacy_gateway=None
    )
    from workora_engine.schema.profiler import discover_schema_from_rows

    schema = discover_schema_from_rows(
        [["customer_id"], ["C1"]], source_filename="s.csv", source_format="csv"
    )
    with pytest.raises(SecurityError) as exc:
        schema_svc.build_mapping_request(
            schema, _canon(), tenant_id="tenant_a", customer_ref="ca"
        )
    assert exc.value.code is ErrorCode.UNSAFE_CONFIGURATION
    assert calls == []

    # Authorised gateway enforces service-specific consent across DP, DEX, and RBI.
    _audit, _pe, _cs, gw = _setup_privacy(
        service="DATA_PROCESSING", purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION
    )
    gw.register_provider("mock_gw_ai", lambda _p: ({"ok": True}, "v1"))

    def _submit(service: str, purpose: AiTaskPurpose) -> Any:
        return gw.submit(
            AiGatewayRequest(
                tenant_id="tenant_a",
                org_id="org_a",
                service_code=service,
                job_id="j1",
                correlation_id="c1",
                provider_id="mock_gw_ai",
                task_purpose=purpose,
                data_categories=frozenset({"schema_metadata"}),
                classification=DataClassification.INTERNAL,
                payload_data={"k": "v"},
                requested_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
            )
        )

    assert _submit("DATA_PROCESSING", AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION).allowed is True
    assert _submit("DOCUMENT_EXTRACTION", AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION).allowed is False
    assert _submit("REPORTING_BI", AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION).allowed is False


# ---------------------------------------------------------------------------
# PHASE C — Tenant & Organisation Isolation
# ---------------------------------------------------------------------------


def test_phase_c_tenant_isolation_and_shared_storage_collision_check(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    audit, pe, cs, gw = _setup_privacy(ws, tenant="tenant_a", org="org_a")
    gw.register_provider("mock_gw_ai", lambda _p: ({"ok": True}, "v1"))

    # Profile store tenant isolation.
    pstore = MappingProfileStore(persist_dir=ws)
    ism = IntelligentSchemaMappingService(profile_store=pstore)
    from workora_engine.schema.profiler import discover_schema_from_rows

    s = discover_schema_from_rows(
        [["customer_id", "invoice_date", "total_amount"], ["C1", "2026-01-01", "10.00"]],
        source_filename="a.csv",
        source_format="csv",
    )
    mreq = ism.build_mapping_request(s, _canon(), tenant_id="tenant_a", customer_ref="ca")
    prof = ism.approve_and_save_profile(mreq, approved_by="admin_a")
    with pytest.raises(SecurityError) as exc_prof:
        pstore.get_profile(prof.profile_id, tenant_id="tenant_b")
    assert exc_prof.value.code is ErrorCode.ACCESS_VIOLATION

    # Audit tenant isolation.
    assert audit.list_events(tenant_id="tenant_b") == ()

    # DEX-7 RBAC & IDOR tenant guard.
    rev_b = AuthenticatedReviewer(
        actor_id="rev_b",
        role=ReviewRole.REVIEWER,
        tenant_id="tenant_b",
        verified_by_auth_layer=True,
    )
    with pytest.raises(SecurityError) as exc_dex7:
        require_permission(
            rev_b, ReviewPermission.VIEW_ASSIGNED, case_tenant_id="tenant_a"
        )
    assert exc_dex7.value.code is ErrorCode.ACCESS_VIOLATION

    # Conflicting org binding rejected.
    with pytest.raises(SecurityError) as exc_org:
        pe.evaluate(tenant_id="tenant_a", service_code="DATA_PROCESSING", org_id="org_forged")
    assert exc_org.value.code is ErrorCode.ACCESS_VIOLATION

    # REAL ARCHITECTURAL FINDING (documented in WORKORA-PRIVACY-006):
    # Shared LocalStorageBackend and ArtifactRegistry key by job_id WITHOUT tenant_id.
    storage = LocalStorageBackend(ws / "shared_store")
    same_job = JobId.generate()
    same_file = FileId.generate()
    key_a = storage.save_input(same_job, same_file, b"TENANT_A_DATA")
    key_b = storage.save_input(same_job, same_file, b"TENANT_B_DATA")
    assert key_a == key_b
    assert storage.retrieve_input(key_a) == b"TENANT_B_DATA"  # Demonstrates shared-root collision.

    # P1.7: ArtifactRegistry requires verified TenantExecutionContext; legacy unscoped
    # records on disk are quarantined and never exposed to any tenant query.
    from workora_engine.storage import TenantExecutionContext

    ctx_a = TenantExecutionContext(
        tenant_id="tenant_a", org_id="org_a", verified_by_auth_layer=True
    )
    art = ArtifactRecord(
        artifact_id="art_1",
        execution_id=ExecutionId.generate().value,
        job_id=same_job.value,
        artifact_name="out.csv",
        logical_name="out",
        artifact_type=ArtifactType.PROCESSED_DATA,
        original_filename="out.csv",
        storage_key=key_a,
        file_format="csv",
        mime_type="text/csv",
        size_bytes=13,
        sha256="0" * 64,
        created_at=utc_now(),
        artifact_version="1.0.0",
        source_stage="consolidation",
        lineage_ref="lin_1",
        validation_status=ArtifactValidationStatus.VALID,
        publication_status=PublicationStatus.PUBLISHED,
        tenant_id=None,
    )
    art_dir = ws / "shared_artifacts" / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "art_1.json").write_text(json.dumps(art.to_dict()), encoding="utf-8")
    art_reg = ArtifactRegistry(ws / "shared_artifacts", context=ctx_a)
    assert art_reg.quarantined_legacy_artifact_ids() == ("art_1",)
    assert art_reg.list_artifacts(job_id=same_job.value, context=ctx_a) == ()


# ---------------------------------------------------------------------------
# PHASE D — Consent & Policy Lifecycle
# ---------------------------------------------------------------------------


def test_phase_d_consent_lifecycle_concurrency_restart_and_policy_precedence(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    audit, pe, cs, gw = _setup_privacy(ws, tenant="tenant_a", org="org_a")
    gw.register_provider("mock_gw_ai", lambda _p: ({"ok": True}, "v1"))

    # Concurrent grants in the same scope preserve deterministic active state & history.
    barrier = threading.Barrier(6)
    granted_ids: list[str] = []
    lock = threading.Lock()

    def _grant(idx: int) -> None:
        barrier.wait()
        rec = cs.grant_consent(
            tenant_id="tenant_a",
            org_id="org_a",
            service_code="DATA_PROCESSING",
            task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
            approved_provider="mock_gw_ai",
            data_categories=frozenset({"schema_metadata"}),
            max_classification=DataClassification.INTERNAL,
            granted_by=f"admin_{idx}",
        )
        with lock:
            granted_ids.append(rec.consent_id)

    threads = [threading.Thread(target=_grant, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Exactly ONE active consent remains after superseding prior ones in same scope.
    active_count = sum(
        1
        for cid in granted_ids
        if cs.get_history(cid, tenant_id="tenant_a")[-1].status.value == "ACTIVE"
    )
    assert active_count == 1

    # Revoke active consent -> persists across restart.
    last_active = next(
        cid
        for cid in granted_ids
        if cs.get_history(cid, tenant_id="tenant_a")[-1].status.value == "ACTIVE"
    )
    cs.revoke_consent(last_active, tenant_id="tenant_a", revoked_by="admin", reason="stop")
    cs_restarted = ConsentStore(persist_dir=ws, audit_log=audit)
    assert cs_restarted.check_active_consent(
        tenant_id="tenant_a",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        provider_id="mock_gw_ai",
        data_categories=frozenset({"schema_metadata"}),
        classification=DataClassification.INTERNAL,
    ) == (None, "CONSENT_REVOKED")

    # Expired consent denied.
    cs_restarted.grant_consent(
        tenant_id="tenant_exp",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        approved_provider="mock_gw_ai",
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="admin",
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    assert cs_restarted.check_active_consent(
        tenant_id="tenant_exp",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        provider_id="mock_gw_ai",
        data_categories=frozenset({"schema_metadata"}),
        classification=DataClassification.INTERNAL,
    ) == (None, "CONSENT_EXPIRED")

    # Most-restrictive policy overrides active consent.
    eff = resolve_effective_policy(
        tenant_id="tenant_a",
        service_code="DATA_PROCESSING",
        policies=(
            PrivacyPolicyScope(
                "p1",
                PrivacyPolicyLevel.ORGANISATION,
                "org_a",
                "tenant_a",
                processing_mode=ProcessingMode.PRIVATE_NO_EXTERNAL_AI,
            ),
            PrivacyPolicyScope(
                "p2",
                PrivacyPolicyLevel.JOB,
                "job_1",
                "tenant_a",
                processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
                allowed_providers=frozenset({"mock_gw_ai"}),
                allowed_data_categories=frozenset({"schema_metadata"}),
                allowed_purposes=frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION}),
            ),
        ),
    )
    assert eff.processing_mode is ProcessingMode.PRIVATE_NO_EXTERNAL_AI


# ---------------------------------------------------------------------------
# PHASE E — Data Leakage Testing Across Logs, Exceptions, Audit, Quality & ZIP
# ---------------------------------------------------------------------------


def test_phase_e_canary_leakage_across_logs_exceptions_audit_and_quality(
    tmp_path: Path,
) -> None:
    # 1. Safe exception dict omits all internal canary values.
    err = SecurityError(
        f"internal {_CANARY_EMAIL} {_CANARY_PAN} {_CANARY_GSTIN} {_CANARY_IBAN} {_CANARY_SECRET}",
        code=ErrorCode.ACCESS_VIOLATION,
        customer_message="Access denied.",
    )
    safe_dump = json.dumps(err.to_safe_dict())
    for canary in (_CANARY_EMAIL, _CANARY_PAN, _CANARY_GSTIN, _CANARY_IBAN, _CANARY_SECRET):
        assert canary not in safe_dump

    # 2. Structured JSON log formatting redacts secrets AND PII embedded in log messages.
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonLogFormatter())
    lg = logging.getLogger("workora.p14_canary")
    lg.addHandler(handler)
    lg.setLevel(logging.DEBUG)
    try:
        lg.debug(
            f"diag token={_CANARY_SECRET} email={_CANARY_EMAIL} pan={_CANARY_PAN} "
            f"gstin={_CANARY_GSTIN} iban={_CANARY_IBAN} phone={_CANARY_PHONE} "
            f"acct={_CANARY_ACCOUNT} name={_CANARY_NAME}",
            extra={"context": {"api_key": _CANARY_SECRET, "note": _CANARY_EMAIL}},
        )
    finally:
        lg.removeHandler(handler)
    log_out = stream.getvalue()
    assert _CANARY_SECRET not in log_out
    # Check whether free-text PII is redacted in diagnostic logs (P1.4 fix target!).
    assert _CANARY_EMAIL not in log_out
    assert _CANARY_PAN not in log_out
    assert _CANARY_GSTIN not in log_out
    assert _CANARY_IBAN not in log_out

    # 3. E7 quality summary omits raw canary values by default.
    qres = assess_data_quality(
        [
            SourceRecord(
                "r1",
                "ds",
                "f1",
                "",
                1,
                {"email": _CANARY_EMAIL, "iban": _CANARY_IBAN, "pan": _CANARY_PAN},
            )
        ],
        QualityAssessmentConfig(
            rules=(
                QualityRule(
                    rule_id="r_nn",
                    name="email present",
                    description="check",
                    target_dataset="ds",
                    target_columns=("email",),
                    rule_type=RuleType.NOT_NULL,
                    dimension=QualityDimension.COMPLETENESS,
                ),
            )
        ),
    )
    q_dump = json.dumps(qres.to_summary_dict())
    for canary in (_CANARY_EMAIL, _CANARY_IBAN, _CANARY_PAN):
        assert canary not in q_dump

    # 4. Audit log contains zero raw free-text canary values.
    audit, _pe, _cs, gw = _setup_privacy(tmp_path / "ws")
    gw.register_provider("mock_gw_ai", lambda _p: ({"ok": True}, "v1"))
    gw.submit(
        AiGatewayRequest(
            tenant_id="tenant_a",
            org_id="org_a",
            service_code="DATA_PROCESSING",
            job_id="j1",
            correlation_id="c1",
            provider_id="mock_gw_ai",
            task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
            data_categories=frozenset({"schema_metadata"}),
            classification=DataClassification.INTERNAL,
            payload_data={"cols": ["c1"]},
            free_text_fields={
                "note": (
                    f"{_CANARY_EMAIL} {_CANARY_PAN} {_CANARY_GSTIN} "
                    f"{_CANARY_IBAN} {_CANARY_SECRET}"
                )
            },
            requested_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
        )
    )
    aud_dump = json.dumps([e.to_dict() for e in audit.list_events()])
    for canary in (_CANARY_EMAIL, _CANARY_PAN, _CANARY_GSTIN, _CANARY_IBAN, _CANARY_SECRET):
        assert canary not in aud_dump


# ---------------------------------------------------------------------------
# PHASE F — Fail-Closed Audit & Storage Failure Behaviour
# ---------------------------------------------------------------------------


def test_phase_f_gateway_fails_closed_when_audit_storage_corrupted(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    audit, pe, cs, gw = _setup_privacy(ws)
    gw.register_provider("mock_gw_ai", lambda _p: ({"should_not_run": True}, "v1"))

    # Corrupt audit JSONL on disk and reload audit store.
    log_file = ws / "registry" / "privacy_audit" / "privacy_audit.jsonl"
    log_file.write_text("{corrupt-audit\n", encoding="utf-8")
    corrupt_audit = PrivacyAuditLog(persist_dir=ws)
    assert corrupt_audit.storage_healthy is False

    gw_bad = AiDataGateway(policy_engine=pe, consent_store=cs, audit_log=corrupt_audit)
    gw_bad.register_provider("mock_gw_ai", lambda _p: ({"should_not_run": True}, "v1"))
    resp = gw_bad.submit(
        AiGatewayRequest(
            tenant_id="tenant_a",
            org_id="org_a",
            service_code="DATA_PROCESSING",
            job_id="j1",
            correlation_id="c1",
            provider_id="mock_gw_ai",
            task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
            data_categories=frozenset({"schema_metadata"}),
            classification=DataClassification.INTERNAL,
            payload_data={"cols": ["c1"]},
            requested_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
        )
    )
    # Must FAIL CLOSED when mandatory audit storage is corrupted!
    assert resp.allowed is False and resp.reason_code == "AUDIT_STORAGE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# PHASE G — File, Temporary & Artifact Privacy
# ---------------------------------------------------------------------------


def test_phase_g_temp_cleanup_symlink_traversal_and_zip_isolation(tmp_path: Path) -> None:
    ws = tmp_path / "store"
    storage = LocalStorageBackend(ws)
    job = JobId.generate()
    exe = ExecutionId.generate()

    # Temporary file isolation & cleanup.
    tmp_key = storage.save_intermediate(job, exe, "stage1", "work.json", b'{"tmp": 1}')
    assert storage.exists(tmp_key)
    removed = storage.delete_temporary(job, exe)
    assert removed == 1
    assert not storage.exists(tmp_key)

    # Path traversal rejected.
    with pytest.raises(SecurityError) as exc_trav:
        storage.exists("../outside.txt")
    assert exc_trav.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    # Symlink root rejected.
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link_root"
    link_dir.symlink_to(real_dir)
    with pytest.raises(SecurityError) as exc_sym:
        LocalStorageBackend(link_dir)
    assert exc_sym.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    # ZIP package traversal / symlink sanity via xml_safety.
    bad_zip = tmp_path / "bad.xlsx"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.xml", b"<x/>")
    from workora_engine.ingestion.xml_safety import validate_zip_central_directory

    with zipfile.ZipFile(bad_zip, "r") as zf:
        with pytest.raises(SecurityError) as exc_z:
            validate_zip_central_directory(zf, _limits())
        assert exc_z.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED
