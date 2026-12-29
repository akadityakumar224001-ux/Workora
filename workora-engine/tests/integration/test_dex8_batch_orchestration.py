"""Comprehensive DEX-8 batch orchestration, isolation, retry, checkpoint & recovery tests."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from tests.fixtures.pdf_extraction_builders import (
    PdfPageSpec,
    build_rich_pdf,
    hline_cmd,
    text_cmd,
    vline_cmd,
)
from workora_engine.core.config import RetryConfig
from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.services.document_extraction import (
    AuthenticatedReviewer,
    BatchDocumentInput,
    BatchStatus,
    Dex8BatchConfig,
    Dex8BatchOrchestrator,
    Dex8DuplicatePolicy,
    Dex8Stage,
    DocumentCheckpointStore,
    DocumentExecStatus,
    HumanReviewService,
    ReviewRole,
)
from workora_engine.storage.local import LocalStorageBackend

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _valid_invoice_pdf(inv_no: str = "INV-2026-001", total: str = "120.00") -> bytes:
    p1 = (
        text_cmd(50, 750, "TAX INVOICE")
        + text_cmd(50, 725, "Vendor: Alpha Tech Ltd")
        + text_cmd(50, 685, "Bill To: Beta LLC")
        + text_cmd(50, 645, f"Invoice No: {inv_no}")
        + text_cmd(50, 605, "Invoice Date: 2026-02-14")
        + text_cmd(50, 585, "Due Date: 2026-03-16")
        + hline_cmd(40, 520, 540)
        + text_cmd(50, 500, "Description")
        + text_cmd(240, 500, "Qty")
        + text_cmd(320, 500, "Unit Price")
        + text_cmd(430, 500, "Total")
        + text_cmd(50, 478, "Hosting")
        + text_cmd(240, 478, "1")
        + text_cmd(320, 478, "100.00")
        + text_cmd(430, 478, "100.00")
        + hline_cmd(40, 465, 540)
        + vline_cmd(40, 465, 520)
        + text_cmd(50, 380, "Subtotal: GBP 100.00")
        + text_cmd(50, 360, "VAT @ 20%: GBP 20.00")
        + text_cmd(50, 340, f"Grand Total: GBP {total}")
        + text_cmd(50, 40, "Page 1 of 1")
    )
    return build_rich_pdf([PdfPageSpec(p1)])


def test_partial_batch_acceptance_review_cases_artifacts_and_isolation(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path / "storage")
    review_svc = HumanReviewService()
    sup = AuthenticatedReviewer("sup_1", ReviewRole.REVIEW_SUPERVISOR, "cust_a")
    orch = Dex8BatchOrchestrator(
        storage,
        tenant_context=_P181_CTX,
        config=Dex8BatchConfig(
            max_concurrent_documents=2,
            enable_review_cases=True,
        ),
        review_service=review_svc,
    )

    inputs = (
        BatchDocumentInput("good.pdf", _valid_invoice_pdf("INV-1", "120.00")),
        BatchDocumentInput("mismatch.pdf", _valid_invoice_pdf("INV-2", "199.00")),
        BatchDocumentInput("bad.exe", b"MZ\x90\x00not_a_pdf"),
        BatchDocumentInput("../../traversal.pdf", _valid_invoice_pdf("INV-3", "120.00")),
    )
    batch = orch.create_batch(
        inputs,
        customer_id="cust_a",
        batch_reference="march_batch",
        idempotency_key="idem_1",
    )
    assert batch.batch_status is BatchStatus.READY
    assert batch.accepted_documents == 2
    assert batch.rejected_documents == 2

    # Idempotent duplicate batch submission returns identical batch_id!
    dup = orch.create_batch(
        inputs,
        customer_id="cust_a",
        batch_reference="march_batch",
        idempotency_key="idem_1",
    )
    assert dup.batch_id == batch.batch_id

    # Cross-customer batch access blocked!
    with pytest.raises(SecurityError):
        orch.get_batch(batch.batch_id, customer_id="cust_b")

    res = orch.run_batch(batch.batch_id, customer_id="cust_a", review_actor=sup)
    assert res.batch_status is BatchStatus.PARTIALLY_COMPLETED
    assert res.completed_documents == 1
    assert res.review_required_documents == 1
    assert res.rejected_documents == 2
    assert res.manifest_output_key is not None
    assert res.failed_report_key is not None
    assert res.summary_output_key is not None
    assert res.quality_summary is not None
    assert res.quality_summary.critical_exception_count >= 1
    # DEX-7 review case created automatically for mismatch.pdf!
    rev_doc = next(d for d in res.documents if d.original_filename == "mismatch.pdf")
    assert rev_doc.processing_status is DocumentExecStatus.REVIEW_REQUIRED
    assert rev_doc.review_case_reference is not None
    # Verify manifest & progress reached 100% terminal honestly!
    prog = orch.get_progress(batch.batch_id, customer_id="cust_a")
    assert prog.percent_complete == 100.0
    # Failed report contains only rejected/failed docs, NOT good.pdf!
    failed_json = json.loads((storage.root_dir / res.failed_report_key).read_text(encoding="utf-8"))
    assert len(failed_json["failed_or_rejected"]) == 2
    # Dry-run cleanup deletes 0 files.
    assert orch.cleanup_temporary(batch.batch_id, customer_id="cust_a", dry_run=True)["deleted_count"] == 0  # noqa: E501


def test_failure_isolation_selective_retry_and_checkpoint_resume(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path / "storage")
    attempts: dict[str, int] = {}
    lock = threading.Lock()
    sleep_calls: list[float] = []
    target_transient_id = ""
    target_perm_id = ""

    def _hook(stage: Dex8Stage, doc_id: str) -> None:
        if stage is not Dex8Stage.CLASSIFICATION_LAYOUT:
            return
        with lock:
            attempts[doc_id] = attempts.get(doc_id, 0) + 1
            n = attempts[doc_id]
        if doc_id == target_transient_id and n == 1:
            raise InfrastructureError("Temp blip", code=ErrorCode.STORAGE_UNAVAILABLE)
        if doc_id == target_perm_id:
            raise InputError("Corrupt structure", code=ErrorCode.PDF_PARSE_ERROR)

    cfg = Dex8BatchConfig(
        max_concurrent_documents=1,
        retry_config=RetryConfig(
            max_retries=2,
            base_delay_seconds=0.01,
            max_delay_seconds=0.05,
            jitter_ratio=0.0,
            retry_window_seconds=10.0,
        ),
    )
    orch = Dex8BatchOrchestrator(
        storage,
        tenant_context=_P181_CTX,
        config=cfg,
        sleep_fn=sleep_calls.append,
        stage_hook=_hook,
    )
    batch = orch.create_batch(
        (
            BatchDocumentInput("ok.pdf", _valid_invoice_pdf("INV-10", "120.00")),
            BatchDocumentInput("transient.pdf", _valid_invoice_pdf("INV-11", "120.00")),
            BatchDocumentInput("permanent.pdf", _valid_invoice_pdf("INV-12", "120.00")),
        ),
        customer_id="cust_a",
        batch_reference="retry_batch",
        idempotency_key="idem_retry",
    )
    by_name = {d.original_filename: d.document_id for d in batch.documents}
    target_transient_id = by_name["transient.pdf"]
    target_perm_id = by_name["permanent.pdf"]

    res = orch.run_batch(batch.batch_id, customer_id="cust_a")
    doc_map = {d.original_filename: d for d in res.documents}
    assert res.batch_status is BatchStatus.PARTIALLY_COMPLETED
    assert doc_map["ok.pdf"].processing_status is DocumentExecStatus.COMPLETED
    assert doc_map["transient.pdf"].processing_status is DocumentExecStatus.COMPLETED
    assert doc_map["transient.pdf"].retry_count == 1
    assert len(sleep_calls) == 1
    # Permanent error MUST NOT be retried!
    assert doc_map["permanent.pdf"].processing_status is DocumentExecStatus.FAILED
    assert attempts[target_perm_id] == 1

    # Resume with permanent hook cleared -> ok/transient skipped (already COMPLETED),
    # permanent retries once cleanly and batch converges to COMPLETED!
    ok_att_before = attempts[by_name["ok.pdf"]]
    target_perm_id = ""
    res2 = orch.run_batch(batch.batch_id, customer_id="cust_a", resume=True)
    doc_map2 = {d.original_filename: d for d in res2.documents}
    assert res2.batch_status is BatchStatus.COMPLETED
    assert doc_map2["permanent.pdf"].processing_status is DocumentExecStatus.COMPLETED
    assert attempts[by_name["ok.pdf"]] == ok_att_before


def test_checkpoint_integrity_tamper_drift_and_cancellation(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path / "storage")
    store = DocumentCheckpointStore(storage)
    jid, eid = JobId.generate(), ExecutionId.generate()
    key, _cp = store.save(
        job_id=jid,
        execution_id=eid,
        batch_id="bat_1",
        document_id="doc_1",
        stage_name="VALIDATION",
        stage_version="v1",
        input_fingerprint="a" * 64,
        config_fingerprint="b" * 64,
        output_ref="outputs/x",
        payload={"ok": True},
    )
    assert store.load_and_verify(
        job_id=jid, execution_id=eid, document_id="doc_1", stage_name="VALIDATION",
        expected_stage_version="v1", expected_input_fingerprint="a" * 64,
        expected_config_fingerprint="b" * 64,
    ).valid is True
    # Changed stage_version / input / config invalidate checkpoint!
    assert store.load_and_verify(
        job_id=jid, execution_id=eid, document_id="doc_1", stage_name="VALIDATION",
        expected_stage_version="v2", expected_input_fingerprint="a" * 64,
        expected_config_fingerprint="b" * 64,
    ).valid is False
    # Tampered JSON invalidates SHA-256!
    p = storage.root_dir / key
    data = json.loads(p.read_text(encoding="utf-8"))
    data["payload"]["ok"] = False
    p.write_text(json.dumps(data), encoding="utf-8")
    assert store.load_and_verify(
        job_id=jid, execution_id=eid, document_id="doc_1", stage_name="VALIDATION",
        expected_stage_version="v1", expected_input_fingerprint="a" * 64,
        expected_config_fingerprint="b" * 64,
    ).valid is False

    # Graceful cancellation before execution marks batch CANCELLED & blocks schedule.
    orch = Dex8BatchOrchestrator(storage, tenant_context=_P181_CTX)
    b = orch.create_batch(
        (BatchDocumentInput("a.pdf", _valid_invoice_pdf("INV-9")),),
        customer_id="cust_a",
        batch_reference="cancel_me",
        idempotency_key="idem_cancel",
    )
    b_canc = orch.request_cancellation(b.batch_id, customer_id="cust_a")
    assert b_canc.batch_status is BatchStatus.CANCELLED
    b_after = orch.run_batch(b.batch_id, customer_id="cust_a")
    assert b_after.batch_status is BatchStatus.CANCELLED
    assert b_after.cancelled_documents == 1

    # Batch limits enforced & duplicate policy SKIP_DUPLICATE.
    orch_lim = Dex8BatchOrchestrator(
        storage,
        tenant_context=_P181_CTX,
        config=Dex8BatchConfig(
            max_batch_documents=2, duplicate_policy=Dex8DuplicatePolicy.SKIP_DUPLICATE
        ),
    )
    with pytest.raises(ProcessingError):
        orch_lim.create_batch(
            tuple(BatchDocumentInput(f"f{i}.pdf", b"%PDF-1.4") for i in range(3)),
            customer_id="cust_a",
            batch_reference="too_big",
            idempotency_key="idem_big",
        )
    same = _valid_invoice_pdf("INV-DUP", "120.00")
    b_dup = orch_lim.create_batch(
        (BatchDocumentInput("d1.pdf", same), BatchDocumentInput("d2.pdf", same)),
        customer_id="cust_a",
        batch_reference="dup_files",
        idempotency_key="idem_dup_skip",
    )
    assert b_dup.accepted_documents == 1
    assert b_dup.rejected_documents == 1
