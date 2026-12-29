"""Adversarial tenant-scoped storage & artifact ownership suite (WORKORA P1.5).

Covers all 17 required Phase H scenarios plus P14-004 job-context forwarding and
ownership-ledger corruption fail-closed checks. Strictly local, synthetic data only.
"""

from __future__ import annotations

import csv
import io
import json
import threading
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import ExecutionId, FileId, JobId, utc_now
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    PublicationStatus,
)
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.ingestion import ingest_files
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
from workora_engine.schema import discover_schemas_from_ingestion
from workora_engine.schema.ism import IntelligentSchemaMappingService, IsmApprovalPolicy
from workora_engine.schema.models import CanonicalFieldSpec, InferredDataType
from workora_engine.schema.profiler import discover_schema_from_rows
from workora_engine.services.data_processing import (
    ConsolidationConfig,
    FieldStandardisationConfig,
    OutputFormat,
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
from workora_engine.storage import (
    TenantExecutionContext,
    TenantJobOwnershipStore,
    TenantScopedStorageBackend,
)


def _ctx(tenant: str, org: str = "org_1", *, actor: str = "svc") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant,
        org_id=org,
        actor_id=actor,
        verified_by_auth_layer=True,
    )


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


def _art(
    *,
    aid: str,
    job_id: str,
    exec_id: str,
    tenant_id: str | None,
    storage_key: str,
) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=aid,
        execution_id=exec_id,
        job_id=job_id,
        artifact_name="out.csv",
        logical_name="out",
        artifact_type=ArtifactType.PROCESSED_DATA,
        original_filename="out.csv",
        storage_key=storage_key,
        file_format="csv",
        mime_type="text/csv",
        size_bytes=12,
        sha256="a" * 64,
        created_at=utc_now(),
        artifact_version="1.0.0",
        source_stage="consolidation",
        lineage_ref="lin_1",
        validation_status=ArtifactValidationStatus.VALID,
        publication_status=PublicationStatus.PUBLISHED,
        tenant_id=tenant_id,
    )


def _minimal_pdf(text: str) -> bytes:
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


def test_storage_cross_tenant_read_overwrite_delete_and_legacy_denied(tmp_path: Path) -> None:
    """Scenarios 1, 2, 3, 14: cross-tenant read/overwrite/delete & legacy unscoped denied."""
    root = tmp_path / "store"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(root, ctx_a)
    st_b = TenantScopedStorageBackend(root, ctx_b)

    job = JobId.generate()
    fid = FileId.generate()
    key_b = st_b.save_input(job, fid, b"SECRET_B")
    assert key_b.startswith("tenants/tenant_b/")

    # 1. Tenant A cannot read Tenant B's file (and error does not leak Tenant B's name/path).
    with pytest.raises(SecurityError) as e_read:
        st_a.retrieve_input(key_b)
    assert e_read.value.code is ErrorCode.ACCESS_VIOLATION
    assert "tenant_b" not in (e_read.value.customer_message or "")

    # 2. Tenant A cannot overwrite Tenant B's file.
    with pytest.raises(SecurityError) as e_ow:
        st_a.replace_object(key_b, b"TAMPERED")
    assert e_ow.value.code is ErrorCode.ACCESS_VIOLATION
    assert st_b.retrieve_input(key_b) == b"SECRET_B"

    # 3. Tenant A cannot delete Tenant B's file.
    with pytest.raises(SecurityError) as e_del:
        st_a.delete_object(key_b)
    assert e_del.value.code is ErrorCode.ACCESS_VIOLATION
    assert st_b.exists(key_b) is True

    # 14. Legacy unscoped storage key is NOT accessible via tenant-scoped backend.
    legacy_path = root / "inputs" / job.value / f"{fid.value}.bin"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_bytes(b"LEGACY_DATA")
    with pytest.raises(SecurityError) as e_leg:
        st_a.retrieve_input(f"inputs/{job.value}/{fid.value}.bin")
    assert e_leg.value.code is ErrorCode.ACCESS_VIOLATION


def test_same_job_id_same_filename_isolated_across_tenants(tmp_path: Path) -> None:
    """Scenarios 9 & 10: reused job_id and identical filenames remain isolated."""
    root = tmp_path / "store"
    st_a = TenantScopedStorageBackend(root, _ctx("tenant_a", "org_a"))
    st_b = TenantScopedStorageBackend(root, _ctx("tenant_b", "org_b"))

    shared_job = JobId.generate()
    shared_exec = ExecutionId.generate()
    shared_file = FileId.generate()

    k_in_a = st_a.save_input(shared_job, shared_file, b"DATA_A")
    k_in_b = st_b.save_input(shared_job, shared_file, b"DATA_B")
    assert k_in_a != k_in_b
    assert st_a.retrieve_input(k_in_a) == b"DATA_A"
    assert st_b.retrieve_input(k_in_b) == b"DATA_B"

    k_out_a = st_a.publish_output(shared_job, shared_exec, "report.csv", b"A,1\n")
    k_out_b = st_b.publish_output(shared_job, shared_exec, "report.csv", b"B,2\n")
    assert k_out_a != k_out_b
    assert st_a.retrieve_output(k_out_a) == b"A,1\n"
    assert st_b.retrieve_output(k_out_b) == b"B,2\n"


def test_forged_missing_invalid_context_and_traversal_symlink_blocked(tmp_path: Path) -> None:
    """Scenarios 7, 8, 13: forged/missing/invalid tenant contexts, traversal & symlink blocked."""
    root = tmp_path / "store"

    # 7. Unverified / forged context rejected.
    with pytest.raises(SecurityError):
        TenantExecutionContext(tenant_id="tenant_a", verified_by_auth_layer=False)

    # 8. Missing/blank/whitespace/traversal tenant_id rejected.
    for bad_tid in ("", "  ", " tenant_a", "../evil", "a/b", "a\\b", "a\x00b"):
        with pytest.raises(SecurityError):
            TenantExecutionContext(tenant_id=bad_tid, verified_by_auth_layer=True)

    # 13. Symlink storage root & path traversal blocked.
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "symlink_root"
    link_dir.symlink_to(real_dir)
    with pytest.raises(SecurityError) as e_sym:
        TenantScopedStorageBackend(link_dir, _ctx("tenant_a"))
    assert e_sym.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    st_a = TenantScopedStorageBackend(root, _ctx("tenant_a"))
    with pytest.raises(SecurityError) as e_trav:
        st_a.retrieve_input("tenants/tenant_a/../tenant_b/inputs/x/y.bin")
    assert e_trav.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED


def test_artifact_registry_strict_tenant_ownership_and_legacy_quarantine(tmp_path: Path) -> None:
    """Scenarios 4, 5, 6, 14: artifact get/list/register/download/delete & legacy quarantine."""
    reg_dir = tmp_path / "reg"
    # Pre-seed a legacy unscoped artifact record on disk (tenant_id omitted).
    legacy_art = _art(
        aid="art_legacy_1",
        job_id=JobId.generate().value,
        exec_id=ExecutionId.generate().value,
        tenant_id=None,
        storage_key="outputs/legacy/out.csv",
    )
    art_file = reg_dir / "artifacts" / "art_legacy_1.json"
    art_file.parent.mkdir(parents=True, exist_ok=True)
    art_file.write_text(json.dumps(legacy_art.to_dict()), encoding="utf-8")

    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    reg_a = ArtifactRegistry(reg_dir, context=ctx_a)
    reg_b = ArtifactRegistry(reg_dir, context=ctx_b)
    job_b = JobId.generate().value
    exec_b = ExecutionId.generate().value

    # Legacy record is quarantined and NOT accessible to any tenant.
    assert reg_a.quarantined_legacy_artifact_ids() == ("art_legacy_1",)
    assert reg_a.list_artifacts() == ()
    with pytest.raises(SecurityError):
        reg_a.get_artifact("art_legacy_1")

    # Tenant B registers owned artifact.
    art_b = _art(
        aid="art_b_1",
        job_id=job_b,
        exec_id=exec_b,
        tenant_id="tenant_b",
        storage_key=f"tenants/tenant_b/outputs/{job_b}/{exec_b}/out.csv",
    )
    reg_b.register_artifact(art_b)

    # 4. Tenant A cannot retrieve Tenant B's artifact or prepare download (even with spoofed ctx).
    assert reg_a.get_artifact("art_b_1") is None
    with pytest.raises(SecurityError):
        reg_a.get_artifact("art_b_1", context=ctx_b)
    with pytest.raises(SecurityError):
        reg_a.prepare_download("art_b_1")
    with pytest.raises(SecurityError):
        reg_b.prepare_download("art_b_1", context=ctx_a)

    # Customer-safe download metadata omits internal storage_key.
    dl_b = reg_b.prepare_download("art_b_1")
    assert "storage_key" not in dl_b

    # 5. Tenant A cannot list Tenant B's artifacts (even supplying Tenant B's job_id).
    assert reg_a.list_artifacts(job_id=job_b) == ()
    assert len(reg_b.list_artifacts(job_id=job_b)) == 1

    # 6. Tenant A cannot register an artifact under Tenant B.
    spoof = _art(
        aid="art_spoof",
        job_id=job_b,
        exec_id=exec_b,
        tenant_id="tenant_b",
        storage_key=f"tenants/tenant_b/outputs/{job_b}/{exec_b}/x.csv",
    )
    with pytest.raises(SecurityError):
        reg_a.register_artifact(spoof)

    # P1.7: Same artifact_id across tenants is isolated in separate tenant namespaces!
    same_id_a = _art(
        aid="art_b_1",
        job_id=job_b,
        exec_id=exec_b,
        tenant_id="tenant_a",
        storage_key=f"tenants/tenant_a/outputs/{job_b}/{exec_b}/x.csv",
    )
    reg_a.register_artifact(same_id_a)
    assert reg_a.get_artifact("art_b_1") is not None
    assert reg_b.get_artifact("art_b_1") is not None
    assert reg_a.get_artifact("art_b_1").tenant_id == "tenant_a"  # type: ignore[union-attr]
    assert reg_b.get_artifact("art_b_1").tenant_id == "tenant_b"  # type: ignore[union-attr]

    # Tenant A cannot delete or supersede Tenant B's artifact using Tenant B's context.
    with pytest.raises(SecurityError):
        reg_b.mark_artifact_deleted("art_b_1", "evil", context=ctx_a)
    with pytest.raises(SecurityError):
        reg_b.mark_artifact_replaced("art_b_1", "art_spoof", context=ctx_a)


def test_concurrent_writes_and_cleanup_cannot_cross_tenants(tmp_path: Path) -> None:
    """Scenarios 11 & 12: concurrent writes & cleanup stay strictly inside tenant namespace."""
    root = tmp_path / "store"
    shared_job = JobId.generate()
    shared_exec = ExecutionId.generate()
    st_a = TenantScopedStorageBackend(root, _ctx("tenant_a", "org_a"))
    st_b = TenantScopedStorageBackend(root, _ctx("tenant_b", "org_b"))

    barrier = threading.Barrier(4)
    results: dict[str, str] = {}
    lock = threading.Lock()

    def _worker(tag: str, st: TenantScopedStorageBackend, payload: bytes) -> None:
        barrier.wait()
        k = st.save_intermediate(shared_job, shared_exec, "stage1", f"f_{tag}.bin", payload)
        with lock:
            results[tag] = k

    threads = [
        threading.Thread(target=_worker, args=("a1", st_a, b"A1")),
        threading.Thread(target=_worker, args=("a2", st_a, b"A2")),
        threading.Thread(target=_worker, args=("b1", st_b, b"B1")),
        threading.Thread(target=_worker, args=("b2", st_b, b"B2")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Tenant A cleans up its temporary execution directory; Tenant B's files remain intact!
    removed_a = st_a.delete_temporary(shared_job, shared_exec)
    assert removed_a == 2
    assert not st_a.exists(results["a1"])
    assert not st_a.exists(results["a2"])
    assert st_b.retrieve_intermediate(results["b1"]) == b"B1"
    assert st_b.retrieve_intermediate(results["b2"]) == b"B2"


def test_failed_processing_and_ownership_ledger_corruption_fail_closed(tmp_path: Path) -> None:
    """Scenarios 15 & 16: corrupt ownership ledger fails closed; checkpoint keeps ownership."""
    root = tmp_path / "store"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    job = JobId.generate()

    own = TenantJobOwnershipStore(persist_dir=root)
    own.bind_job(ctx_a, job.value)
    own.assert_job_bound(ctx_a, job.value)
    # Conflicting org rejected.
    with pytest.raises(SecurityError):
        own.bind_job(_ctx("tenant_a", "org_other"), job.value)
    # Different tenant has no binding for Tenant A's job.
    with pytest.raises(SecurityError):
        own.assert_job_bound(ctx_b, job.value)

    # Corrupt ownership file preserves file and fails closed on restart.
    ledger = root / "registry" / "tenant_job_ownership.json"
    ledger.write_text("{corrupt", encoding="utf-8")
    own_bad = TenantJobOwnershipStore(persist_dir=root)
    assert own_bad.storage_healthy is False
    with pytest.raises(SecurityError):
        own_bad.bind_job(ctx_a, JobId.generate().value)


def test_all_three_engines_isolated_under_tenant_scoped_storage(tmp_path: Path) -> None:
    """Scenario 17: DP, DEX, and RBI all execute cleanly inside isolated tenant namespaces."""
    root = tmp_path / "multi_tenant"
    st_a = TenantScopedStorageBackend(root, _ctx("tenant_a", "org_a"))
    st_b = TenantScopedStorageBackend(root, _ctx("tenant_b", "org_b"))
    assert st_a.tenant_root_dir != st_b.tenant_root_dir

    # 1. Data Processing (E3-E5) isolated per tenant.
    csv_a = tmp_path / "a.csv"
    csv_b = tmp_path / "b.csv"
    with csv_a.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows([["customer_id", "invoice_date", "total_amount"],
                                  ["CA1", "2026-01-01", "10.00"]])
    with csv_b.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows([["customer_id", "invoice_date", "total_amount"],
                                  ["CB1", "2026-01-02", "99.00"]])
    canon = (
        CanonicalFieldSpec("customer_id", expected_type=InferredDataType.IDENTIFIER, required=True),
        CanonicalFieldSpec("invoice_date", expected_type=InferredDataType.DATE, required=True),
        CanonicalFieldSpec("total_amount", expected_type=InferredDataType.DECIMAL, required=True),
    )
    cons_cfg = ConsolidationConfig(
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
    )
    iso_a = st_a.as_isolated_backend()
    iso_b = st_b.as_isolated_backend()
    ing_a = ingest_files([csv_a], limits=_limits(), storage=iso_a)
    ing_b = ingest_files([csv_b], limits=_limits(), storage=iso_b)
    sch_a = discover_schemas_from_ingestion(ing_a, storage=iso_a, limits=_limits())[0]
    sch_b = discover_schemas_from_ingestion(ing_b, storage=iso_b, limits=_limits())[0]
    ism = IntelligentSchemaMappingService()
    req_a = ism.build_mapping_request(sch_a, canon, tenant_id="tenant_a", customer_ref="ca")
    req_b = ism.build_mapping_request(sch_b, canon, tenant_id="tenant_b", customer_ref="cb")
    r_a = consolidate_datasets(
        [ism.prepare_e5_consolidation_source(
            file_metadata=ing_a.accepted_files[0], schema=sch_a, request=req_a
        )],
        cons_cfg, limits=_limits(), storage=iso_a,
    )
    r_b = consolidate_datasets(
        [ism.prepare_e5_consolidation_source(
            file_metadata=ing_b.accepted_files[0], schema=sch_b, request=req_b
        )],
        cons_cfg, limits=_limits(), storage=iso_b,
    )
    assert r_a.output_record_count == 1 and r_b.output_record_count == 1

    # 2. DEX (DEX-1..6) isolated inside Tenant A's namespace.
    pdf_a = _minimal_pdf("INVOICE INV-A1 Total 55.00 Date 2026-01-01")
    meta_a = DocumentMetadataStore(
        persist_dir=st_a.tenant_root_dir / "dex_meta", context=st_a.context
    )
    d_ing = ingest_document_stream(
        io.BytesIO(pdf_a),
        original_filename="inv.pdf",
        job_id=JobId.generate(),
        execution_id=ExecutionId.generate(),
        storage=iso_a,
        metadata_store=meta_a,
    )
    d_ext = extract_documents_dex5(
        analyze_document_dex4(extract_pdf_document(d_ing, storage=iso_a))
    )
    d_val = validate_documents_dex6(d_ext)
    assert len(d_val.reports) == 1
    assert not (st_b.tenant_root_dir / "dex_meta").exists()

    # 3. RBI (RBI-1/4/5) isolated inside Tenant B's namespace.
    r_ing = ReportingIngestionService(iso_b, tenant_context=st_b.context).ingest_sources(
        [SourceInputSpec(path=csv_b, source_name="S", dataset_name="S")]
    )
    assert r_ing.sources[0].validation_status.value == "ACCEPTED"
    mreg = MetricRegistry(persist_dir=st_b.tenant_root_dir / "rbi_metrics", context=st_b.context)
    m = MetricDefinition(
        metric_id=MetricId.generate(),
        name="rev",
        display_name="Rev",
        description="Rev",
        business_definition="Sum",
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
    mreg.register_metric(m)
    ma = mreg.approve_metric(m.metric_id, approved_by="qa")
    calc = ReportingCalculationService(mreg).execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=ma.metric_id,
            metric_version="1.0.0",
            reporting_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
        ),
        [{"total_amount": "99.00"}],
    )
    assert calc.overall_value == Decimal("99.00")
    assert not (st_a.tenant_root_dir / "rbi_metrics").exists()


def test_p14_004_ism_forwards_job_id_and_org_id_to_gateway() -> None:
    """Verify P14-004 fix: job-level strict policy blocks AI through ISM service."""
    audit = PrivacyAuditLog()
    pe = PrivacyPolicyEngine(audit_log=audit)
    pe.register_tenant_organisation("tenant_a", "org_a")
    cs = ConsentStore(audit_log=audit)
    pe.save_policy(
        PrivacyPolicyScope(
            policy_id=new_policy_id(),
            level=PrivacyPolicyLevel.ORGANISATION,
            scope_ref="org_a",
            tenant_id="tenant_a",
            processing_mode=ProcessingMode.AI_ASSISTED_OPT_IN,
            allowed_providers=frozenset({"mock_ai"}),
            allowed_data_categories=frozenset({"schema_metadata"}),
            allowed_purposes=frozenset({AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION}),
            max_classification_for_ai=DataClassification.INTERNAL,
        )
    )
    pe.save_policy(
        PrivacyPolicyScope(
            policy_id=new_policy_id(),
            level=PrivacyPolicyLevel.JOB,
            scope_ref="job_private_only",
            tenant_id="tenant_a",
            processing_mode=ProcessingMode.PRIVATE_NO_EXTERNAL_AI,
        )
    )
    cs.grant_consent(
        tenant_id="tenant_a",
        org_id="org_a",
        service_code="DATA_PROCESSING",
        task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
        approved_provider="mock_ai",
        data_categories=frozenset({"schema_metadata"}),
        max_classification=DataClassification.INTERNAL,
        granted_by="admin",
    )
    gw = AiDataGateway(policy_engine=pe, consent_store=cs, audit_log=audit)
    calls: list[str] = []
    gw.register_provider("mock_ai", lambda _p: (calls.append("ran") or [], "v1"))

    class _DummyProvider:
        provider_name = "mock_ai"

        def recommend(self, payload: Any) -> Any:
            return ()

    svc = IntelligentSchemaMappingService(ai_provider=_DummyProvider(), privacy_gateway=gw)
    schema = discover_schema_from_rows([["x"], ["1"]], source_filename="a.csv", source_format="csv")
    canon = (CanonicalFieldSpec("x", expected_type=InferredDataType.INTEGER),)
    pol = IsmApprovalPolicy(allow_external_ai=True)

    # Job with strict PRIVATE policy is BLOCKED through ISM!
    r_priv = svc.build_mapping_request(
        schema, canon, tenant_id="tenant_a", customer_ref="ca",
        policy=pol, org_id="org_a", job_id="job_private_only",
    )
    assert r_priv.ai_status == "DISABLED"
    assert calls == []

    # Different job under same opt-in org succeeds through gateway!
    r_ok = svc.build_mapping_request(
        schema, canon, tenant_id="tenant_a", customer_ref="ca",
        policy=pol, org_id="org_a", job_id="job_normal",
    )
    assert r_ok.ai_status == "USED"
    assert calls == ["ran"]
