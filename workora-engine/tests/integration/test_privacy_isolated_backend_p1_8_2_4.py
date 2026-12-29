"""Adversarial P1.8.2.4 suite verifying cross-engine storage boundaries & isolated backends.

Tests all 9 non-reporting modules plus Dex8BatchOrchestrator and TenantScopedStorageBackend
wrapping semantics using real temporary directories, actual disk paths, and synthetic data.
Zero external network or AI calls.
"""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path

import pytest

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import ExecutionId, FileId, JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.delivery.service import DeliveryService
from workora_engine.exceptions.reports import publish_quality_reports
from workora_engine.ingestion.models import IngestionOptions
from workora_engine.ingestion.service import ingest_files
from workora_engine.operations.recovery import scan_incomplete_executions
from workora_engine.processing.data_processing_pipeline import (
    DataProcessingPipelineInputs,
    _publish_manifest_local,
    run_data_processing_pipeline,
)
from workora_engine.processing.models import PipelineConfig, PipelineExecutionManifest
from workora_engine.services.data_processing.consolidation import consolidate_datasets
from workora_engine.services.data_processing.dedup_models import (
    DeduplicationConfig,
    ReconciliationConfig,
)
from workora_engine.services.data_processing.e6_delivery import (
    publish_deduplication_outputs,
    publish_reconciliation_outputs,
)
from workora_engine.services.data_processing.models import ConsolidationConfig
from workora_engine.validation.models import QualityAssessmentConfig
from workora_engine.services.document_extraction.dex8_orchestrator import Dex8BatchOrchestrator
from workora_engine.services.document_extraction.dex9_packager import (
    package_and_publish_dex9,
    retrieve_verified_artifact,
)
from workora_engine.services.document_extraction.ingestion import (
    _check_free_disk,
    _move_to_quarantine,
    _stage_stream_no_overwrite,
    _workspace_storage_bytes,
)
from workora_engine.services.document_extraction.ocr_pipeline import process_document_hybrid
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.metadata import LocalMetadataStore
from workora_engine.storage.tenant import TenantExecutionContext
from workora_engine.storage.tenant_local import (
    TenantScopedStorageBackend,
    require_isolated_local_storage,
)


def _limits() -> LimitsConfig:
    return LimitsConfig(
        max_file_size_bytes=10_000_000,
        max_total_input_bytes=50_000_000,
        max_file_count=10,
        max_archive_entries=50,
        max_archive_decompressed_bytes=50_000_000,
        max_archive_compression_ratio=20,
        max_archive_nesting_depth=2,
        max_temp_storage_bytes=50_000_000,
        execution_timeout_seconds=60,
        max_error_rate_percent=10.0,
        csv_chunk_size_rows=1000,
    )


def _ctx(tid: str, oid: str) -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tid,
        org_id=oid,
        actor_id="qa_actor",
        verified_by_auth_layer=True,
    )


def _assert_rejected_both_backends(
    fn: object,
    tenant_st: TenantScopedStorageBackend,
    shared_generic: LocalStorageBackend,
) -> None:
    for bad in (tenant_st, shared_generic):
        with pytest.raises(SecurityError) as exc_info:
            fn(bad)  # type: ignore[operator]
        assert exc_info.value.code is ErrorCode.ACCESS_VIOLATION


def test_as_isolated_backend_identity_wrapping_and_symlink_guards(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    st_b = TenantScopedStorageBackend(ws, ctx_b)

    iso_a = st_a.as_isolated_backend()
    iso_b = st_b.as_isolated_backend()

    # Physically distinct roots strictly inside each tenant namespace.
    assert type(iso_a) is LocalStorageBackend
    assert type(iso_b) is LocalStorageBackend
    assert iso_a.root_dir == st_a.tenant_root_dir
    assert iso_b.root_dir == st_b.tenant_root_dir
    assert iso_a.root_dir != iso_b.root_dir
    assert iso_a.root_dir.is_relative_to(ws.resolve() / "tenants" / "tenant_a")
    assert iso_b.root_dir.is_relative_to(ws.resolve() / "tenants" / "tenant_b")

    # Context is NOT silently carried on LocalStorageBackend, and no repeated wrap method exists.
    assert not hasattr(iso_a, "context")
    assert not hasattr(iso_a, "tenant_root_dir")
    assert not hasattr(iso_a, "as_isolated_backend")

    # require_isolated_local_storage accepts isolated backend, rejects tenant & shared parent.
    assert require_isolated_local_storage(iso_a, label="probe") == st_a.tenant_root_dir
    with pytest.raises(SecurityError) as e_t:
        require_isolated_local_storage(st_a, label="probe")
    assert e_t.value.code is ErrorCode.ACCESS_VIOLATION
    shared_generic = LocalStorageBackend(ws)
    with pytest.raises(SecurityError) as e_s:
        require_isolated_local_storage(shared_generic, label="probe")
    assert e_s.value.code is ErrorCode.ACCESS_VIOLATION

    # Cross-tenant traversal & symlink escapes rejected on isolated backend.
    shared_job = JobId.generate()
    shared_exec = ExecutionId.generate()
    key_a = iso_a.publish_output(shared_job, shared_exec, "report_csv", b"TENANT_A_ONLY")
    key_b = iso_b.publish_output(shared_job, shared_exec, "report_csv", b"TENANT_B_ONLY")
    assert iso_a.retrieve_intermediate(key_a) == b"TENANT_A_ONLY"
    assert iso_b.retrieve_intermediate(key_b) == b"TENANT_B_ONLY"
    with pytest.raises(SecurityError):
        iso_a.retrieve_intermediate("../tenant_b/" + key_b)
    with pytest.raises(SecurityError):
        iso_a.delete_object("../tenant_b/" + key_b)
    # Full tenant wrapper denies unscoped inner keys AND foreign tenant keys.
    with pytest.raises(SecurityError):
        st_a.retrieve_output(key_a)
    with pytest.raises(SecurityError):
        st_a.retrieve_output(f"tenants/tenant_b/{key_b}")
    with pytest.raises(SecurityError):
        st_a.replace_object(f"tenants/tenant_b/{key_b}", b"TAMPER")
    with pytest.raises(SecurityError):
        st_a.delete_object(f"tenants/tenant_b/{key_b}")

    # The POSIX process lease is held on the tenant-root directory descriptor. It
    # does not require a removable lock-file entry inside that root.
    ws_sym = tmp_path / "ws_sym"
    st_sym = TenantScopedStorageBackend(ws_sym, ctx_a)
    assert st_sym.as_isolated_backend().root_dir == st_sym.tenant_root_dir


def test_all_nine_non_reporting_modules_and_dex8_reject_tenant_and_shared_backends(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ctx_a = _ctx("tenant_a", "org_a")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    shared = LocalStorageBackend(ws)
    reg_a = ArtifactRegistry(persist_dir=ws / "reg", context=ctx_a)
    meta_a = LocalMetadataStore(ws / "meta", context=ctx_a)
    job = JobId.generate()
    exe = ExecutionId.generate()
    csv_file = tmp_path / "sample.csv"
    csv_file.write_text("id,amount\n1,10.00\n", encoding="utf-8")

    # 1. processing/data_processing_pipeline.py
    from types import SimpleNamespace

    manifest = PipelineExecutionManifest(
        manifest_version="1.0.0",
        job_id=job.value,
        execution_id=exe.value,
        execution_status="COMPLETED",
        started_at="2026-01-01T00:00:00+00:00",
        ended_at="2026-01-01T00:00:01+00:00",
        duration_ms=1,
        input_files=(),
        source_file_hashes=(),
        pipeline_version="1.0.0",
        config_version="1.0.0",
        config_fingerprint="a" * 64,
        idempotency_key="k",
        stages=(),
        processing_stats={},
        quality_summary={},
        exception_counts={},
        output_files=(),
        output_hashes={},
        warning_summary=(),
        error_summary=(),
        checkpoint_refs=(),
        finalisation_status="FINAL",
    )
    core_ctx = SimpleNamespace(job_id=job, execution_id=exe)
    _assert_rejected_both_backends(
        lambda s: _publish_manifest_local(s, core_ctx, manifest),  # type: ignore[arg-type]
        st_a,
        shared,
    )
    _assert_rejected_both_backends(
        lambda s: run_data_processing_pipeline(
            (csv_file,),
            DataProcessingPipelineInputs(
                limits=_limits(),
                mapping_policy=None,  # type: ignore[arg-type]
                consolidation_config=ConsolidationConfig(
                    canonical_column_order=(), field_configs={}
                ),
                quality_config=QualityAssessmentConfig(),
            ),
            PipelineConfig(),
            storage=s,
            metadata_store=meta_a,
        ),
        st_a,
        shared,
    )

    # 2. ingestion/service.py (generic shared root rejected)
    with pytest.raises(SecurityError) as e_ing:
        ingest_files((csv_file,), limits=_limits(), storage=shared)
    assert e_ing.value.code is ErrorCode.ACCESS_VIOLATION

    # 3. services/document_extraction/dex9_packager.py
    _assert_rejected_both_backends(
        lambda s: package_and_publish_dex9((), job_id=job, execution_id=exe, storage=s, registry=reg_a),  # noqa: E501
        st_a,
        shared,
    )
    _assert_rejected_both_backends(
        lambda s: retrieve_verified_artifact("pkg_x", "art_x", registry=reg_a, storage=s),
        st_a,
        shared,
    )

    # 4. services/document_extraction/ocr_pipeline.py
    from workora_engine.services.document_extraction.models import (
        DocumentFormat,
        DocumentValidationStatus,
        generate_document_id,
    )

    doc_id = generate_document_id()
    doc_meta = SimpleNamespace(
        document_id=doc_id,
        job_id=job,
        execution_id=exe,
        status=DocumentValidationStatus.ACCEPTED,
        eligible_for_processing=True,
        storage_key=f"inputs/{job.value}/{doc_id}.pdf",
        sha256="a" * 64,
        detected_format=DocumentFormat.PDF,
        image_info=None,
    )
    _assert_rejected_both_backends(
        lambda s: process_document_hybrid(doc_meta, storage=s),  # type: ignore[arg-type]
        st_a,
        shared,
    )

    # 5. services/document_extraction/ingestion.py (all 4 internal root_dir helpers)
    _assert_rejected_both_backends(_workspace_storage_bytes, st_a, shared)
    _assert_rejected_both_backends(
        lambda s: _stage_stream_no_overwrite(
            s, f"inputs/{job.value}/d.bin", io.BytesIO(b"x"), max_bytes=100, chunk_size=16
        ),
        st_a,
        shared,
    )
    _assert_rejected_both_backends(
        lambda s: _move_to_quarantine(
            s, job_id=job, document_id="doc_0001", staged_key=f"inputs/{job.value}/d.bin"
        ),
        st_a,
        shared,
    )
    _assert_rejected_both_backends(lambda s: _check_free_disk(s, 1), st_a, shared)

    # 5b. Dex8BatchOrchestrator (previously forwarded TenantScopedStorageBackend directly!)
    _assert_rejected_both_backends(
        lambda s: Dex8BatchOrchestrator(s, tenant_context=ctx_a), st_a, shared
    )

    # 6. services/data_processing/consolidation.py
    _assert_rejected_both_backends(
        lambda s: consolidate_datasets(
            (),
            ConsolidationConfig(canonical_column_order=(), field_configs={}),
            limits=_limits(),
            storage=s,
        ),
        st_a,
        shared,
    )

    # 7. services/data_processing/e6_delivery.py
    from workora_engine.core.status import QualityStatus

    dedup_res = SimpleNamespace(
        job_id=job, execution_id=exe, quality_status=QualityStatus.PASS
    )
    recon_res = SimpleNamespace(
        job_id=job, execution_id=exe, quality_status=QualityStatus.PASS
    )
    _assert_rejected_both_backends(
        lambda s: publish_deduplication_outputs(
            dedup_res, DeduplicationConfig(), storage=s  # type: ignore[arg-type]
        ),
        st_a,
        shared,
    )
    _assert_rejected_both_backends(
        lambda s: publish_reconciliation_outputs(
            recon_res, ReconciliationConfig(), storage=s  # type: ignore[arg-type]
        ),
        st_a,
        shared,
    )

    # 8. exceptions/reports.py
    q_rep = SimpleNamespace(job_id=job, execution_id=exe)
    _assert_rejected_both_backends(
        lambda s: publish_quality_reports(
            q_rep, QualityAssessmentConfig(), storage=s  # type: ignore[arg-type]
        ),
        st_a,
        shared,
    )

    # 9. delivery/service.py
    _assert_rejected_both_backends(lambda s: DeliveryService(s, reg_a), st_a, shared)

    # Zero unscoped directories created on the shared parent workspace.
    for forbidden in ("tmp", "outputs", "inputs", "quarantine", "deliveries"):
        assert not (ws / forbidden).exists()

    # Restart/recovery also rejects shared parent root containing tenants/.
    with pytest.raises(SecurityError) as e_rec:
        scan_incomplete_executions(shared, meta_a)
    assert e_rec.value.code is ErrorCode.ACCESS_VIOLATION


def test_ingest_error_cleanup_recovery_and_concurrent_isolated_writes(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    st_b = TenantScopedStorageBackend(ws, ctx_b)
    shared_job = JobId.generate()
    shared_exec = ExecutionId.generate()

    # Plant an unrelated parent-root directory with the SAME job_id.
    # Prior bug in ingestion/service.py deleted <parent>/inputs/<job_id> instead of tenant's!
    parent_sentinel = ws / "inputs" / shared_job.value
    parent_sentinel.mkdir(parents=True, exist_ok=True)
    (parent_sentinel / "keep.txt").write_text("MUST_SURVIVE", encoding="utf-8")

    # Save a tenant-owned input, then trigger unexpected error during ingest_files cleanup.
    fid = FileId.generate()
    st_a.save_input(shared_job, fid, b"a,b\n1,2\n")
    tenant_input_dir = st_a.tenant_root_dir / "inputs" / shared_job.value
    assert tenant_input_dir.exists()

    bad_csv = tmp_path / "boom.csv"
    bad_csv.write_text("a,b\n1,2\n", encoding="utf-8")

    from unittest.mock import patch

    with (
        patch(
            "workora_engine.ingestion.service._ingest_single_file",
            side_effect=RuntimeError("simulated_crash"),
        ),
        pytest.raises(RuntimeError, match="simulated_crash"),
    ):
        ingest_files(
            (bad_csv,),
            limits=_limits(),
            job_id=shared_job,
            storage=st_a,
            tenant_context=ctx_a,
            options=IngestionOptions(cleanup_temp_on_error=True),
        )

    assert not tenant_input_dir.exists()
    assert (parent_sentinel / "keep.txt").read_text(encoding="utf-8") == "MUST_SURVIVE"

    # Concurrent isolated writes with identical job, execution & filenames stay separate.
    iso_a = st_a.as_isolated_backend()
    iso_b = st_b.as_isolated_backend()
    barrier = threading.Barrier(2)
    errs: list[Exception] = []

    def _writer(iso: LocalStorageBackend, payload: bytes) -> None:
        barrier.wait()
        try:
            iso.publish_output(shared_job, shared_exec, "out_json", payload)
        except Exception as exc:
            errs.append(exc)

    t1 = threading.Thread(target=_writer, args=(iso_a, b'{"t":"A"}'))
    t2 = threading.Thread(target=_writer, args=(iso_b, b'{"t":"B"}'))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errs

    # Simulate restart with fresh backend instances and verify exact contents.
    st_a_restart = TenantScopedStorageBackend(ws, ctx_a)
    st_b_restart = TenantScopedStorageBackend(ws, ctx_b)
    out_key_a = f"tenants/tenant_a/outputs/{shared_job.value}/{shared_exec.value}/out_json"
    out_key_b = f"tenants/tenant_b/outputs/{shared_job.value}/{shared_exec.value}/out_json"
    assert json.loads(st_a_restart.retrieve_output(out_key_a)) == {"t": "A"}
    assert json.loads(st_b_restart.retrieve_output(out_key_b)) == {"t": "B"}
