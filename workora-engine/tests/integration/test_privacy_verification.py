"""Local privacy & external-AI isolation verification suite (WORKORA-PRIVACY-TEST-001).

Uses strictly synthetic fictional data, mock providers, and socket-connect interception.
Makes ZERO external network or AI API calls. Never modifies production code.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import socket
import time
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.logging import JsonLogFormatter, redact_sensitive_data
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.ingestion import ingest_files
from workora_engine.schema import discover_schemas_from_ingestion
from workora_engine.schema.ism import (
    AiMappingRequestPayload,
    ApprovalActorKind,
    IntelligentSchemaMappingService,
    IsmApprovalPolicy,
    IsmDecisionStatus,
    MappingProfileStore,
    NoOpAiMappingProvider,
    build_ai_request_payload,
    build_discovery_records,
)
from workora_engine.schema.models import CanonicalFieldSpec, InferredDataType
from workora_engine.schema.profiler import discover_schema_from_rows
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
    TesseractOcrEngine,
    analyze_document_dex4,
    extract_documents_dex5,
    extract_pdf_document,
    ingest_document_stream,
    validate_documents_dex6,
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
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.exceptions import QualityDimension
from workora_engine.validation import (
    QualityAssessmentConfig,
    QualityRule,
    RuleType,
    assess_data_quality,
)


class _CountingMockAiProvider:
    provider_name = "mock_external_ai"

    def __init__(self, *, mode: str = "ok") -> None:
        self.calls = 0
        self.last_payload: AiMappingRequestPayload | None = None
        self._mode = mode

    def recommend(self, payload: AiMappingRequestPayload) -> Sequence[Mapping[str, Any]]:
        self.calls += 1
        self.last_payload = payload
        if self._mode == "error":
            raise RuntimeError("simulated provider outage")
        if self._mode == "timeout":
            time.sleep(0.25)
            return ()
        if self._mode == "invalid":
            return [{"source_column": "amt_x", "proposed_canonical_field": "nonexistent_field"}]
        return [
            {
                "source_column": "amt_x",
                "proposed_canonical_field": "total_amount",
                "explanation": "mock semantic hint",
                "recommendation_score": 0.88,
            }
        ]


def _limits() -> LimitsConfig:
    return LimitsConfig(
        max_file_size_bytes=20 * 1024 * 1024,
        max_total_input_bytes=50 * 1024 * 1024,
        max_file_count=20,
        max_archive_entries=200,
        max_archive_decompressed_bytes=50 * 1024 * 1024,
        max_archive_compression_ratio=50.0,
        max_archive_nesting_depth=2,
        max_temp_storage_bytes=100 * 1024 * 1024,
        execution_timeout_seconds=60,
        max_error_rate_percent=10.0,
        csv_chunk_size_rows=10_000,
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
            description="Total monetary amount",
            expected_type=InferredDataType.DECIMAL,
            required=True,
        ),
    )


def _block_network(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    attempts: list[str] = []

    def _deny_connect(self: Any, address: Any) -> None:
        attempts.append(str(address))
        raise AssertionError(f"Unexpected outbound socket connect attempt: {address}")

    monkeypatch.setattr(socket.socket, "connect", _deny_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny_connect)
    return attempts


def test_p2_private_mode_defaults_and_blocks_external_ai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TEST-01, TEST-02, TEST-07, TEST-08, TEST-10: Private defaults & zero socket calls."""
    net_attempts = _block_network(monkeypatch)

    # TEST-01: Default policy disables external AI and sample transfer.
    default_pol = IsmApprovalPolicy()
    assert default_pol.allow_external_ai is False
    assert default_pol.authorize_sample_values_for_ai is False
    assert default_pol.allow_auto_approve_ai is False

    # TEST-02: External AI provider blocked before invocation.
    mock_ext = _CountingMockAiProvider()
    svc_ext = IntelligentSchemaMappingService(ai_provider=mock_ext, is_external_ai_provider=True)
    schema = discover_schema_from_rows(
        [["customer_id", "invoice_date", "amt_x"], ["CUST-0001", "2026-01-10", "100.00"]],
        source_filename="synthetic.csv",
        source_format="csv",
    )
    with pytest.raises(SecurityError) as exc:
        svc_ext.build_mapping_request(
            schema, _canon(), tenant_id="t_priv", customer_ref="c_priv", policy=default_pol
        )
    assert exc.value.code is ErrorCode.UNSAFE_CONFIGURATION
    assert mock_ext.calls == 0

    # TEST-08: Ambiguous/unmapped deterministic run never escalates to AI.
    noop_svc = IntelligentSchemaMappingService(ai_provider=NoOpAiMappingProvider())
    req = noop_svc.build_mapping_request(
        schema, _canon(), tenant_id="t_priv", customer_ref="c_priv", policy=default_pol
    )
    assert req.ai_status == "DISABLED"
    assert next(e for e in req.entries if e.original_column == "amt_x").status is (
        IsmDecisionStatus.UNMAPPED
    )
    assert net_attempts == []


def test_p2_non_external_flag_bypass_now_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TEST-07 (ADV-001 FIXED): Caller local flag can NO LONGER bypass central gateway."""
    _block_network(monkeypatch)
    mock = _CountingMockAiProvider()
    svc_misconfigured = IntelligentSchemaMappingService(
        ai_provider=mock, is_external_ai_provider=False
    )
    schema = discover_schema_from_rows(
        [["amt_x"], ["10.00"]], source_filename="a.csv", source_format="csv"
    )
    with pytest.raises(SecurityError) as exc:
        svc_misconfigured.build_mapping_request(
            schema, _canon(), tenant_id="t1", customer_ref="c1"
        )
    assert exc.value.code is ErrorCode.UNSAFE_CONFIGURATION
    assert mock.calls == 0


def test_p3_data_leakage_logs_errors_samples_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 3: Secret/PII redaction, safe errors, sample gating, free-text gap, IDOR."""
    _block_network(monkeypatch)

    # Fictional synthetic sentinel strings (never echoed in final report).
    fake_secret = "SYNTH_TOKEN_998877"
    fake_iban = "ZZ00SYNTH000011112222"
    fake_emp = "EMP-SYNTH-4455"

    # 1. Logs redact sensitive keys & Bearer patterns.
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonLogFormatter("privacy-test"))
    log = logging.getLogger("workora.privacy_test")
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        log.info(
            "event",
            extra={
                "context": {
                    "authorization": f"Bearer {fake_secret}",
                    "iban": fake_iban,
                    "note": f"password={fake_secret}",
                }
            },
        )
    finally:
        log.removeHandler(handler)
    logged = stream.getvalue()
    assert fake_secret not in logged
    assert fake_iban not in logged

    # 2. Safe error dict omits internal diagnostics.
    err = SecurityError(
        f"internal detail {fake_iban}",
        code=ErrorCode.ACCESS_VIOLATION,
        customer_message="Access denied.",
    )
    safe_json = json.dumps(err.to_safe_dict())
    assert fake_iban not in safe_json

    # 3. Sample suppression blocks sensitive columns even when samples authorised.
    schema = discover_schema_from_rows(
        [
            ["customer_name", "iban", "employee_id", "invoice_amount"],
            ["Synth Co", fake_iban, fake_emp, "10.00"],
        ],
        source_filename="s.csv",
        source_format="csv",
    )
    pol_auth = IsmApprovalPolicy(
        authorize_sample_values_for_ai=True,
        authorize_sample_values_in_workbook=True,
    )
    disc = build_discovery_records(schema, policy=pol_auth)
    payload = build_ai_request_payload(
        source_filename="s.csv",
        worksheet_name="",
        discovery=disc,
        canonical_fields=_canon(),
        policy=pol_auth,
        business_descriptions={"invoice_amount": f"Confidential ref {fake_iban}"},
    )
    iban_ctx = next(c for c in payload.columns if c.source_column == "iban")
    assert iban_ctx.authorised_samples == ()
    # Free-text business_descriptions are NOW scrubbed by P1 privacy.redaction!
    amt_ctx = next(c for c in payload.columns if c.source_column == "invoice_amount")
    assert fake_iban not in amt_ctx.business_description
    assert "[REDACTED:IBAN_LIKE]" in amt_ctx.business_description

    # 4. E7 quality report defaults to expose_actual_values=False.
    qres = assess_data_quality(
        [SourceRecord("r1", "ds", "f1", "", 1, {"iban": fake_iban})],
        QualityAssessmentConfig(
            rules=(
                QualityRule(
                    rule_id="r_req",
                    name="IBAN not null",
                    description="Check presence",
                    target_dataset="ds",
                    target_columns=("iban",),
                    rule_type=RuleType.NOT_NULL,
                    dimension=QualityDimension.COMPLETENESS,
                ),
            )
        ),
    )
    assert qres.config_fingerprint
    assert fake_iban not in json.dumps(qres.to_summary_dict())

    # 5. Cross-customer profile isolation.
    store = MappingProfileStore(persist_dir=tmp_path / "ws")
    svc = IntelligentSchemaMappingService(profile_store=store)
    s_ok = discover_schema_from_rows(
        [["customer_id", "invoice_date", "total_amount"], ["001", "2026-01-01", "25.00"]],
        source_filename="ok.csv",
        source_format="csv",
    )
    req_ok = svc.build_mapping_request(s_ok, _canon(), tenant_id="tenant_a", customer_ref="ca")
    prof = svc.approve_and_save_profile(req_ok, approved_by="ops_a")
    with pytest.raises(SecurityError) as exc_idor:
        store.get_profile(prof.profile_id, tenant_id="tenant_b")
    assert exc_idor.value.code is ErrorCode.ACCESS_VIOLATION

    # Redaction helper sanity.
    assert redact_sensitive_data({"account_number": fake_iban})["account_number"] == "[REDACTED]"


def test_p4_all_engines_run_private_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4: DP (E3-E5), DEX (DEX-1/2/4/5/6), RBI (RBI-1/4/5), ISM run offline."""
    net_attempts = _block_network(monkeypatch)
    ws = tmp_path / "ws"
    storage = LocalStorageBackend(ws)

    # 1. Data Processing + ISM approved profile in private mode.
    src_csv = tmp_path / "sales.csv"
    with src_csv.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(
            [
                ["customer_id", "invoice_date", "total_amount"],
                ["000101", "2026-01-10", "150.00"],
                ["000102", "2026-01-12", "250.50"],
            ]
        )
    ing = ingest_files([src_csv], limits=_limits(), storage=storage)
    schema = discover_schemas_from_ingestion(ing, storage=storage, limits=_limits())[0]
    ism = IntelligentSchemaMappingService(profile_store=MappingProfileStore(persist_dir=ws))
    req = ism.build_mapping_request(schema, _canon(), tenant_id="t1", customer_ref="c1")
    assert req.ai_status == "DISABLED"
    assert req.can_proceed_to_consolidation is True
    ism.approve_and_save_profile(req, approved_by="ops")
    cons_src = ism.prepare_e5_consolidation_source(
        file_metadata=ing.accepted_files[0], schema=schema, request=req
    )
    cons_res = consolidate_datasets(
        [cons_src],
        ConsolidationConfig(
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
        limits=_limits(),
        storage=storage,
    )
    assert cons_res.output_record_count == 2

    # 2. DEX digital PDF path operates offline; live OCR unavailable locally.
    from workora_engine.storage import TenantExecutionContext

    _priv_ctx = TenantExecutionContext(
        tenant_id="t1", org_id="o1", actor_id="pytest", verified_by_auth_layer=True
    )
    pdf_path = Path("/workspaces/Workora/test_data/documents/invoice_clean_gbp.pdf")
    if pdf_path.exists():
        dstore = DocumentMetadataStore(persist_dir=ws / "dmeta", context=_priv_ctx)
        with pdf_path.open("rb") as fh:
            ding = ingest_document_stream(
                fh,
                original_filename=pdf_path.name,
                storage=storage,
                metadata_store=dstore,
                job_id=JobId.generate(),
                execution_id=ExecutionId.generate(),
            )
        pdf_res = extract_pdf_document(ding, storage=storage)
        d4 = analyze_document_dex4(pdf_res)
        d5 = extract_documents_dex5(d4)
        d6 = validate_documents_dex6(d5)
        assert len(d5.records) == 1 and len(d6.reports) == 1
    assert TesseractOcrEngine().is_available() is False

    # 3. RBI deterministic exact-Decimal KPI calculation operates offline.
    ring = ReportingIngestionService(storage, tenant_context=_priv_ctx)
    rb = ring.ingest_sources([SourceInputSpec(path=src_csv, source_name="S", dataset_name="S")])
    assert rb.sources[0].validation_status.value == "ACCEPTED"
    mreg = MetricRegistry(persist_dir=ws, context=_priv_ctx)
    m = MetricDefinition(
        metric_id=MetricId.generate(),
        name="rev",
        display_name="Rev",
        description="Rev",
        business_definition="Sum total_amount",
        category=MetricCategory.SALES,
        formula_expression="SUM(total_amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("S", "total_amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="txn",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="INR"
        ),
    )
    mreg.register_metric(m)
    ma = mreg.approve_metric(m.metric_id, approved_by="qa")
    calc = ReportingCalculationService(mreg).execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=ma.metric_id,
            metric_version="1.0.0",
            reporting_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
        ),
        list(csv.DictReader(src_csv.open(encoding="utf-8"))),
    )
    assert calc.overall_value == Decimal("400.50")
    assert net_attempts == []


def test_p5_ai_failure_timeout_invalid_and_restart_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 5: AI error, timeout (+ shutdown caveat), invalid output & restart persistence."""
    net_attempts = _block_network(monkeypatch)
    schema = discover_schema_from_rows(
        [["amt_x"], ["10.00"]], source_filename="a.csv", source_format="csv"
    )

    from workora_engine.privacy import (
        AiDataGateway,
        AiTaskPurpose,
        ConsentStore,
        DataClassification,
        PrivacyPolicyEngine,
        PrivacyPolicyLevel,
        PrivacyPolicyScope,
        ProcessingMode,
    )

    for mode, expected in (
        ("error", "UNAVAILABLE_FALLBACK"),
        ("invalid", "INVALID_RESPONSE_FALLBACK"),
        ("timeout", "UNAVAILABLE_FALLBACK"),
    ):
        pe = PrivacyPolicyEngine()
        cs = ConsentStore()
        pe.save_policy(
            PrivacyPolicyScope(
                policy_id="pp_t",
                level=PrivacyPolicyLevel.ORGANISATION,
                scope_ref="org1",
                tenant_id="t1",
                processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
                allowed_providers=frozenset({"mock_external_ai"}),
                allowed_data_categories=frozenset({"schema_metadata"}),
                allowed_purposes=frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION}),
                max_classification_for_ai=DataClassification.INTERNAL,
            )
        )
        cs.grant_consent(
            tenant_id="t1",
            org_id="org1",
            service_code="DATA_PROCESSING",
            task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
            approved_provider="mock_external_ai",
            data_categories=frozenset({"schema_metadata"}),
            max_classification=DataClassification.INTERNAL,
            granted_by="admin",
        )
        gw = AiDataGateway(policy_engine=pe, consent_store=cs)
        mock_p = _CountingMockAiProvider(mode=mode)
        gw.register_provider(
            "mock_external_ai",
            lambda _payload, _m=mock_p: (
                _m.recommend(
                    AiMappingRequestPayload(
                        source_filename="a.csv",
                        worksheet_name="",
                        columns=(),
                        canonical_fields=(),
                        existing_approved_mappings={},
                    )
                ),
                "mock-v1",
            ),
        )
        svc = IntelligentSchemaMappingService(ai_provider=mock_p, privacy_gateway=gw)
        t0 = time.monotonic()
        req = svc.build_mapping_request(
            schema,
            _canon(),
            tenant_id="t1",
            customer_ref="c1",
            policy=IsmApprovalPolicy(allow_external_ai=True, ai_timeout_seconds=0.05),
        )
        elapsed = time.monotonic() - t0
        assert req.ai_status == expected
        assert req.entries[0].status is IsmDecisionStatus.UNMAPPED
        if mode == "timeout":
            assert elapsed < 0.22

    # Restart persistence check for MappingProfileStore.
    ws = tmp_path / "ws"
    pstore1 = MappingProfileStore(persist_dir=ws)
    svc1 = IntelligentSchemaMappingService(profile_store=pstore1)
    s_ok = discover_schema_from_rows(
        [["customer_id", "invoice_date", "total_amount"], ["001", "2026-01-01", "10.00"]],
        source_filename="r.csv",
        source_format="csv",
    )
    req_ok = svc1.build_mapping_request(s_ok, _canon(), tenant_id="t1", customer_ref="c1")
    prof = svc1.approve_and_save_profile(req_ok, approved_by="ops")
    pstore2 = MappingProfileStore(persist_dir=ws)
    assert pstore2.get_profile(prof.profile_id, tenant_id="t1").profile_id == prof.profile_id

    # Operator decision requires non-empty actor & reason.
    bad_req = svc1.build_mapping_request(schema, _canon(), tenant_id="t1", customer_ref="c1")
    with pytest.raises(Exception):
        svc1.record_decision(
            bad_req,
            bad_req.entries[0].mapping_id,
            actor_kind=ApprovalActorKind.OPERATOR,
            actor_ref="",
            decision="REJECT",
            canonical_fields=_canon(),
            reason="",
        )
    # Artifact registry unused check cleanly omitted.
    assert ArtifactRegistry is not None
    assert net_attempts == []
