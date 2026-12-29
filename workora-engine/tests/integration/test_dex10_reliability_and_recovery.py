"""DEX-10 failure-injection, recovery, diagnostics, shutdown, backup & log-safety tests."""

from __future__ import annotations

import errno
import json
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.fixtures.pdf_extraction_builders import (
    PdfPageSpec,
    build_rich_pdf,
    hline_cmd,
    text_cmd,
    vline_cmd,
)
from tests.unit.test_dex6_financial_and_rules import _make_record
from workora_engine.core.config import RetryConfig
from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
)
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.operations.backup import (
    create_metadata_backup,
    restore_metadata_backup,
    verify_backup,
)
from workora_engine.services.document_extraction import (
    BatchDocumentInput,
    BatchStatus,
    Dex8BatchConfig,
    Dex8BatchOrchestrator,
    Dex8Stage,
    Dex9DocumentInput,
    Dex9ExportConfig,
    DexMetricsCollector,
    DexShutdownGuard,
    DocumentExecStatus,
    ExportFormat,
    classify_dex_failure,
    inspect_dex_batch_diagnostics,
    package_and_publish_dex9,
    sanitize_log_text,
    scan_and_clean_orphan_staging,
    validate_invoice_record,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _pdf(inv_no: str) -> bytes:
    p1 = (
        text_cmd(50, 750, "TAX INVOICE")
        + text_cmd(50, 725, "Vendor: Alpha Ltd")
        + text_cmd(50, 685, "Bill To: Beta LLC")
        + text_cmd(50, 645, f"Invoice No: {inv_no}")
        + text_cmd(50, 605, "Invoice Date: 2026-02-14")
        + text_cmd(50, 585, "Due Date: 2026-03-16")
        + hline_cmd(40, 520, 540)
        + text_cmd(50, 500, "Description")
        + text_cmd(320, 500, "Total")
        + text_cmd(50, 478, "Hosting")
        + text_cmd(320, 478, "100.00")
        + hline_cmd(40, 465, 540)
        + vline_cmd(40, 465, 520)
        + text_cmd(50, 380, "Subtotal: GBP 100.00")
        + text_cmd(50, 360, "VAT @ 20%: GBP 20.00")
        + text_cmd(50, 340, "Grand Total: GBP 120.00")
        + text_cmd(50, 40, "Page 1 of 1")
    )
    return build_rich_pdf([PdfPageSpec(p1)])


def test_log_injection_failure_classification_and_retry_exhaustion(tmp_path: Path) -> None:
    evil = "inv\n{\"injected\":true}\r\npassword=supersecret Bearer abc123"
    safe = sanitize_log_text(evil)
    assert "\n" not in safe and "\r" not in safe
    assert "supersecret" not in safe and "abc123" not in safe

    cls_int = classify_dex_failure(ProcessingError("bad", code=ErrorCode.CHECKPOINT_ERROR))
    assert cls_int.failure_class == "INTEGRITY" and cls_int.retryable is False
    cls_perm = classify_dex_failure(InputError("bad", code=ErrorCode.UNSUPPORTED_FORMAT))
    assert cls_perm.retryable is False
    cls_trans = classify_dex_failure(InfrastructureError("down", code=ErrorCode.STORAGE_UNAVAILABLE))  # noqa: E501
    assert cls_trans.retryable is True

    # Retry exhaustion stops cleanly at max_retries without infinite loop!
    storage = LocalStorageBackend(tmp_path / "st")
    calls = 0

    def _always_transient(stage: Dex8Stage, _doc_id: str) -> None:
        nonlocal calls
        if stage is Dex8Stage.INVOICE_EXTRACTION:
            calls += 1
            raise InfrastructureError("Flaky", code=ErrorCode.STORAGE_UNAVAILABLE)

    orch = Dex8BatchOrchestrator(
        storage,
        tenant_context=_P181_CTX,
        config=Dex8BatchConfig(
            max_concurrent_documents=1,
            retry_config=RetryConfig(
                max_retries=2,
                base_delay_seconds=0.0,
                max_delay_seconds=0.0,
                jitter_ratio=0.0,
                retry_window_seconds=10.0,
            ),
        ),
        sleep_fn=lambda _d: None,
        stage_hook=_always_transient,
    )
    b = orch.create_batch(
        (BatchDocumentInput("f1.pdf", _pdf("INV-1")),),
        customer_id="c1",
        batch_reference="exhaust",
        idempotency_key="idem_exhaust",
    )
    res = orch.run_batch(b.batch_id, customer_id="c1")
    assert calls == 3  # 1 initial + 2 retries!
    assert res.batch_status is BatchStatus.FAILED
    assert res.documents[0].retry_count == 2


def test_diagnostics_corrupt_checkpoint_corrupt_artifact_and_orphan_cleanup(
    tmp_path: Path,
) -> None:
    tenant_storage = TenantScopedStorageBackend(tmp_path / "st", _TEST_TENANT_CTX)
    storage = tenant_storage.as_isolated_backend()
    registry = ArtifactRegistry(tmp_path / "reg", context=_TEST_TENANT_CTX)
    orch = Dex8BatchOrchestrator(storage, tenant_context=_P181_CTX)
    metrics = DexMetricsCollector()

    batch = orch.create_batch(
        (BatchDocumentInput("ok.pdf", _pdf("INV-10")),),
        customer_id="c1",
        batch_reference="diag_b",
        idempotency_key="idem_diag",
    )
    res = orch.run_batch(batch.batch_id, customer_id="c1")
    metrics.record_batch(res)
    snap = metrics.snapshot()
    assert snap["total_batches"] == 1 and snap["succeeded_documents"] == 1
    m_path = metrics.export_json(tmp_path / "metrics.json")
    assert json.loads(m_path.read_text(encoding="utf-8"))["total_documents"] == 1

    # Publish a DEX-9 package, then corrupt one artifact & drop an orphaned staging dir!
    rec = _make_record()
    rep = validate_invoice_record(rec, reference_today=date(2026, 3, 1))
    pkg = package_and_publish_dex9(
        (Dex9DocumentInput("b1", "doc_1", "a" * 64, "COMPLETED", 1, "NATIVE", rec, rep),),
        job_id=JobId.generate(),
        execution_id=ExecutionId.generate(),
        storage=storage,
        registry=registry,
        config=Dex9ExportConfig(formats=(ExportFormat.CSV,)),
    )
    diag_ok = inspect_dex_batch_diagnostics(
        res,
        storage=tenant_storage,
        context=_TEST_TENANT_CTX,
        registry=registry,
        package_id=pkg.package_id,
    )
    assert diag_ok.package_integrity_passed is True
    assert not diag_ok.orphan_staging_dirs

    # Inject corrupted checkpoint, corrupted published artifact, and orphan stage dir.
    cp_files = list((storage.root_dir / "tmp").rglob("checkpoint_json"))
    assert cp_files
    cp_files[0].write_text("{\"meta\":{},\"payload\":{\"tampered\":true}}", encoding="utf-8")

    art = pkg.artifact_records[0]
    (storage.root_dir / art.storage_key).write_bytes(b"corrupt")
    orphan = storage.root_dir / ".dex9_stage_orphan"
    orphan.mkdir()
    (orphan / "partial.csv").write_text("half", encoding="utf-8")

    diag_bad = inspect_dex_batch_diagnostics(
        res,
        storage=tenant_storage,
        context=_TEST_TENANT_CTX,
        registry=registry,
        package_id=pkg.package_id,
    )
    assert diag_bad.package_integrity_passed is False
    assert any(f["status"] == "CORRUPTED" for f in diag_bad.checkpoint_findings)
    assert any(a.status == "CHECKSUM_MISMATCH" for a in diag_bad.artifact_findings)
    assert ".dex9_stage_orphan" in diag_bad.orphan_staging_dirs

    # Dry-run deletes 0, live cleanup removes orphan cleanly!
    dry = scan_and_clean_orphan_staging(tenant_storage, context=_TEST_TENANT_CTX, dry_run=True)
    assert dry.deleted_count == 0 and orphan.exists()
    live = scan_and_clean_orphan_staging(tenant_storage, context=_TEST_TENANT_CTX, dry_run=False)
    assert live.deleted_count == 1 and not orphan.exists()


def test_disk_full_staging_cleanup_shutdown_guard_and_backup_restore(tmp_path: Path) -> None:
    tenant_storage = TenantScopedStorageBackend(tmp_path / "st", _TEST_TENANT_CTX)
    storage = tenant_storage.as_isolated_backend()
    registry = ArtifactRegistry(tmp_path / "reg", context=_TEST_TENANT_CTX)
    rec = _make_record()
    rep = validate_invoice_record(rec, reference_today=date(2026, 3, 1))

    # Simulate ENOSPC (DISK_FULL) during CSV write -> zero orphaned .dex9_stage_* left!
    with patch("os.fsync", side_effect=OSError(errno.ENOSPC, "No space left on device")):
        with pytest.raises(InfrastructureError) as exc_info:
            package_and_publish_dex9(
                (Dex9DocumentInput("b1", "doc_1", "a" * 64, "COMPLETED", 1, "NATIVE", rec, rep),),
                job_id=JobId.generate(),
                execution_id=ExecutionId.generate(),
                storage=storage,
                registry=registry,
                config=Dex9ExportConfig(formats=(ExportFormat.CSV,)),
            )
    assert exc_info.value.code is ErrorCode.DISK_FULL
    assert (
        scan_and_clean_orphan_staging(tenant_storage, context=_TEST_TENANT_CTX, dry_run=True)
        .found_paths
        == ()
    )
    assert len(registry.list_packages()) == 0

    # Shutdown guard cancels active batch & blocks new batch registration!
    orch = Dex8BatchOrchestrator(storage, tenant_context=_P181_CTX)
    b = orch.create_batch(
        (BatchDocumentInput("s1.pdf", _pdf("INV-5")),),
        customer_id="c1",
        batch_reference="shut",
        idempotency_key="idem_shut",
    )
    guard = DexShutdownGuard()
    guard.register_batch(orch, b.batch_id, customer_id="c1")
    assert guard.trigger_graceful_shutdown("SIGTERM test") == 1
    b_after = orch.run_batch(b.batch_id, customer_id="c1")
    assert b_after.batch_status is BatchStatus.CANCELLED
    assert b_after.documents[0].processing_status is DocumentExecStatus.CANCELLED
    with pytest.raises(InfrastructureError) as shut_exc:
        guard.register_batch(orch, b.batch_id, customer_id="c1")
    assert shut_exc.value.code is ErrorCode.PROCESS_INTERRUPTED

    # E10 metadata backup -> verify -> restore round-trip!
    bkp_root = tmp_path / "backups"
    ws_src = tmp_path / "ws_src"
    (ws_src / "metadata").mkdir(parents=True)
    (ws_src / "metadata" / "job_meta.json").write_text("{\"ok\":true}", encoding="utf-8")
    bkp_res = create_metadata_backup(ws_src, bkp_root, label="dex10_test")
    ok, errs = verify_backup(bkp_root / bkp_res.backup_id)
    assert ok is True and not errs
    ws_dst = tmp_path / "ws_dst"
    ws_dst.mkdir()
    restore_res = restore_metadata_backup(bkp_root / bkp_res.backup_id, ws_dst)
    assert restore_res.restored_files == 1 and restore_res.rolled_back is False
    assert (ws_dst / "metadata" / "job_meta.json").read_text(encoding="utf-8") == "{\"ok\":true}"
