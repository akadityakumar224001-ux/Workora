"""Integration & security tests covering all 26 DEX-1 §13 scenarios."""

from __future__ import annotations

import errno
import hashlib
import io
import os
import threading
from pathlib import Path
from unittest.mock import patch

from tests.fixtures.doc_builders import build_jpeg, build_pdf, build_png, build_tiff
from workora_engine.core.exceptions import ErrorCode
from workora_engine.core.logging import configure_logging
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.services.document_extraction import (
    DocumentIngestionConfig,
    DocumentMetadataStore,
    DocumentSubmission,
    DocumentValidationStatus,
    DuplicatePolicy,
    DuplicateRelation,
    ingest_document,
    ingest_document_stream,
    ingest_documents,
)
from workora_engine.storage.local import LocalStorageBackend

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _setup(tmp_path: Path) -> tuple[JobId, ExecutionId, LocalStorageBackend, DocumentMetadataStore]:
    job_id = JobId.generate()
    exec_id = ExecutionId.generate()
    storage = LocalStorageBackend(tmp_path / "storage")
    meta = DocumentMetadataStore(tmp_path / "doc_meta", context=_P181_CTX)
    return job_id, exec_id, storage, meta


def test_single_and_stream_ingestion_all_valid_formats(tmp_path: Path) -> None:
    job_id, exec_id, storage, meta = _setup(tmp_path)
    cfg = DocumentIngestionConfig()

    samples = [
        ("inv.2026.final.PDF", build_pdf(num_pages=2)),
        ("receipt scan.JPG", build_jpeg(width=64, height=48, orientation=1)),
        ("scan.png", build_png(width=32, height=32)),
        ("multi.tiff", build_tiff(frames=[(16, 16), (24, 24)])),
    ]
    for name, payload in samples:
        p = tmp_path / name
        p.write_bytes(payload)
        res = ingest_document(
            DocumentSubmission(source_path=p),
            job_id=job_id,
            execution_id=exec_id,
            storage=storage,
            metadata_store=meta,
            config=cfg,
        )
        assert res.eligible_for_processing is True
        assert res.status in {
            DocumentValidationStatus.ACCEPTED,
            DocumentValidationStatus.ACCEPTED_WITH_WARNINGS,
        }
        assert res.sha256 == hashlib.sha256(payload).hexdigest()
        # Public metadata must never leak internal storage keys or absolute paths.
        pub = res.to_public_dict()
        assert "storage_key" not in pub["metadata"]
        assert "quarantine_key" not in pub["metadata"]
        assert str(tmp_path) not in str(pub)
        # Internal stored file must use opaque <doc_id>.bin with mode 0o600.
        internal = meta.get_document(res.document_id)
        assert internal is not None
        assert internal["internal_storage_filename"] == f"{res.document_id}.bin"
        stored = storage.resolve_internal_path(internal["storage_key"])
        assert (os.stat(stored).st_mode & 0o777) == 0o600

    # Stream ingestion with missing filename allowed.
    pdf_bytes = build_pdf(label="stream-only")
    stream_res = ingest_document_stream(
        io.BytesIO(pdf_bytes),
        original_filename=None,
        job_id=job_id,
        storage=storage,
        metadata_store=meta,
        config=cfg,
    )
    assert stream_res.eligible_for_processing is True
    assert stream_res.metadata.original_filename == "unnamed_document"


def test_pdf_and_image_security_rejections_and_quarantine(tmp_path: Path) -> None:
    job_id, _exec_id, storage, meta = _setup(tmp_path)
    cfg = DocumentIngestionConfig(
        max_pdf_pages=3,
        max_document_size_bytes=50_000,
        max_image_width=1000,
        max_image_height=1000,
        max_image_pixels=50_000,
        max_tiff_frames=2,
    )

    bad_cases: list[tuple[str, bytes, ErrorCode]] = [
        ("empty.pdf", b"", ErrorCode.EMPTY_FILE),
        ("corrupt.pdf", b"%PDF-1.4\nnot valid pdf", ErrorCode.CORRUPTED_FILE),
        ("encrypted.pdf", build_pdf(encrypted=True), ErrorCode.PDF_ENCRYPTED),
        ("pw_indirect.pdf", build_pdf(encrypt_indirect=True), ErrorCode.PDF_ENCRYPTED),
        ("zero_pages.pdf", build_pdf(num_pages=0), ErrorCode.PDF_ZERO_PAGES),
        ("too_many_pages.pdf", build_pdf(num_pages=5), ErrorCode.PDF_PAGE_LIMIT_EXCEEDED),
        (
            "active_js.pdf",
            build_pdf(active_token="/OpenAction << /S /JavaScript /JS (1) >>"),
            ErrorCode.ACTIVE_CONTENT_DETECTED,
        ),
        ("corrupt.png", build_png(corrupt_crc=True), ErrorCode.IMAGE_CORRUPTED),
        ("trunc.jpg", build_jpeg(include_eoi=False), ErrorCode.IMAGE_CORRUPTED),
        ("wide.png", build_png(width=2000, height=10), ErrorCode.IMAGE_LIMIT_EXCEEDED),
        ("bomb.png", build_png(width=500, height=500), ErrorCode.IMAGE_LIMIT_EXCEEDED),
        (
            "too_many_frames.tiff",
            build_tiff(frames=[(10, 10), (10, 10), (10, 10)]),
            ErrorCode.IMAGE_LIMIT_EXCEEDED,
        ),
        ("wrong_ext.pdf", build_png(), ErrorCode.INVALID_FILE_SIGNATURE),
        ("oversized.pdf", b"%PDF-1.4\n" + b"X" * 60_000, ErrorCode.FILE_TOO_LARGE),
    ]

    for filename, payload, expected_code in bad_cases:
        p = tmp_path / filename
        p.write_bytes(payload)
        res = ingest_document(
            DocumentSubmission(source_path=p),
            job_id=job_id,
            storage=storage,
            metadata_store=meta,
            config=cfg,
        )
        assert res.eligible_for_processing is False, filename
        assert expected_code in res.error_codes, (filename, res.error_codes)
        assert res.status is DocumentValidationStatus.QUARANTINED, filename
        qrec = meta.get_quarantine_record(res.document_id)
        assert qrec is not None, filename
        assert expected_code.value in qrec["error_codes"]
        # Quarantine files must not exist under inputs/.
        internal = meta.get_document(res.document_id)
        assert internal is not None
        assert internal["storage_key"] is None
        if internal["quarantine_key"] is not None:
            qpath = storage.resolve_internal_path(internal["quarantine_key"])
            assert "quarantine" in str(qpath)
            assert (os.stat(qpath).st_mode & 0o777) == 0o600


def test_filenames_unicode_malicious_traversal_and_symlink(tmp_path: Path) -> None:
    job_id, _exec_id, storage, meta = _setup(tmp_path)
    cfg = DocumentIngestionConfig()

    # Unicode filenames preserved in display metadata, never used on disk.
    for uname in ("Facture_Été_2026 — Müller.pdf", "請求書_2026.pdf"):
        ures = ingest_document_stream(
            io.BytesIO(build_pdf(label=uname.encode("ascii", "ignore").decode() or "uni")),
            original_filename=uname,
            job_id=job_id,
            storage=storage,
            metadata_store=meta,
            config=cfg,
        )
        assert ures.eligible_for_processing is True
        assert ures.metadata.original_filename == uname
        internal = meta.get_document(ures.document_id)
        assert internal is not None
        assert uname not in internal["storage_key"]

    # Malicious / path traversal filenames rejected and quarantined.
    for bad_name in (
        "../../etc/passwd.pdf",
        "..\\secret.pdf",
        "sub/invoice.pdf",
        "CON.pdf",
        ".hidden.pdf",
        "bidi\u202efdp.exe",
        "nul\x00.pdf",
    ):
        bres = ingest_document_stream(
            io.BytesIO(build_pdf()),
            original_filename=bad_name,
            job_id=job_id,
            storage=storage,
            metadata_store=meta,
            config=cfg,
        )
        assert bres.eligible_for_processing is False, bad_name
        assert ErrorCode.PATH_TRAVERSAL_DETECTED in bres.error_codes, bad_name

    # Symlink input refused strictly.
    target = tmp_path / "real.pdf"
    target.write_bytes(build_pdf())
    link = tmp_path / "symlink.pdf"
    link.symlink_to(target)
    sres = ingest_document(
        DocumentSubmission(source_path=link),
        job_id=job_id,
        storage=storage,
        metadata_store=meta,
        config=cfg,
    )
    assert sres.eligible_for_processing is False
    assert ErrorCode.PATH_TRAVERSAL_DETECTED in sres.error_codes


def test_duplicate_classification_policies_and_persistence_reload(tmp_path: Path) -> None:
    job_id, _exec_id, storage, meta = _setup(tmp_path)
    p1 = build_pdf(label="doc-one")
    p2 = build_pdf(label="doc-two")

    first = ingest_document_stream(
        io.BytesIO(p1),
        original_filename="invoice.pdf",
        job_id=job_id,
        storage=storage,
        metadata_store=meta,
        config=DocumentIngestionConfig(duplicate_policy=DuplicatePolicy.MARK_DUPLICATE),
    )
    assert first.duplicate_relation is DuplicateRelation.NEW_DOCUMENT
    assert first.eligible_for_processing is True

    # Reload metadata store from disk to verify cross-submission duplicate detection.
    reloaded = DocumentMetadataStore(tmp_path / "doc_meta", context=_P181_CTX)

    identical = ingest_document_stream(
        io.BytesIO(p1),
        original_filename="invoice.pdf",
        job_id=job_id,
        storage=storage,
        metadata_store=reloaded,
        config=DocumentIngestionConfig(duplicate_policy=DuplicatePolicy.MARK_DUPLICATE),
    )
    assert identical.duplicate_relation is DuplicateRelation.IDENTICAL_CONTENT
    assert identical.duplicate_of_document_id == first.document_id
    assert identical.status is DocumentValidationStatus.DUPLICATE_CONTENT
    assert identical.eligible_for_processing is False

    renamed_same = ingest_document_stream(
        io.BytesIO(p1),
        original_filename="copy_of_invoice.pdf",
        job_id=job_id,
        storage=storage,
        metadata_store=reloaded,
        config=DocumentIngestionConfig(duplicate_policy=DuplicatePolicy.ALLOW_WITH_WARNING),
    )
    assert renamed_same.duplicate_relation is DuplicateRelation.DIFFERENT_FILENAME_SAME_CONTENT
    assert renamed_same.status is DocumentValidationStatus.ACCEPTED_WITH_WARNINGS
    assert renamed_same.eligible_for_processing is True

    same_name_diff = ingest_document_stream(
        io.BytesIO(p2),
        original_filename="invoice.pdf",
        job_id=job_id,
        storage=storage,
        metadata_store=reloaded,
        config=DocumentIngestionConfig(duplicate_policy=DuplicatePolicy.REJECT),
    )
    assert same_name_diff.duplicate_relation is DuplicateRelation.SAME_FILENAME_DIFFERENT_CONTENT
    assert same_name_diff.status is DocumentValidationStatus.ACCEPTED_WITH_WARNINGS
    assert same_name_diff.eligible_for_processing is True

    rejected_dup = ingest_document_stream(
        io.BytesIO(p1),
        original_filename="dup_reject.pdf",
        job_id=job_id,
        storage=storage,
        metadata_store=reloaded,
        config=DocumentIngestionConfig(
            duplicate_policy=DuplicatePolicy.REJECT, quarantine_rejected_documents=False
        ),
    )
    assert rejected_dup.status is DocumentValidationStatus.REJECTED
    assert rejected_dup.eligible_for_processing is False

    # Expected SHA-256 mismatch quarantined.
    mismatch = ingest_document_stream(
        io.BytesIO(p2),
        original_filename="bad_sum.pdf",
        job_id=job_id,
        storage=storage,
        metadata_store=reloaded,
        expected_sha256="0" * 64,
    )
    assert mismatch.status is DocumentValidationStatus.QUARANTINED
    assert ErrorCode.HASH_MISMATCH in mismatch.error_codes


def test_bulk_ingestion_partial_acceptance_and_interruption(tmp_path: Path) -> None:
    job_id, exec_id, storage, meta = _setup(tmp_path)
    cfg = DocumentIngestionConfig(max_concurrency=3, max_documents_per_batch=10)
    shared = build_pdf(label="dup-in-batch")

    submissions = [
        DocumentSubmission(stream=io.BytesIO(shared), original_filename="a.pdf"),
        DocumentSubmission(stream=io.BytesIO(build_png()), original_filename="b.png"),
        DocumentSubmission(stream=io.BytesIO(b"not a pdf"), original_filename="bad.pdf"),
        DocumentSubmission(stream=io.BytesIO(shared), original_filename="a.pdf"),
        DocumentSubmission(
            stream=io.BytesIO(build_pdf(active_token="/JS (x)")), original_filename="evil.pdf"
        ),
    ]
    batch = ingest_documents(
        submissions,
        job_id=job_id,
        execution_id=exec_id,
        storage=storage,
        metadata_store=meta,
        config=cfg,
        measure_memory=True,
    )
    assert batch.total_documents == 5
    assert batch.accepted_count + batch.accepted_with_warnings_count == 2
    assert batch.duplicate_count == 1
    assert batch.quarantined_count == 2
    assert batch.interrupted is False
    assert batch.peak_traced_memory_bytes is not None

    # Audit trail exists for every document.
    for res in batch.results:
        trail = meta.get_audit_trail(res.document_id)
        assert len(trail) >= 2

    # Interruption event stops unstarted items cleanly.
    cancel = threading.Event()
    cancel.set()
    interrupted = ingest_documents(
        [DocumentSubmission(stream=io.BytesIO(build_pdf()), original_filename="late.pdf")],
        job_id=job_id,
        storage=storage,
        metadata_store=meta,
        config=cfg,
        cancel_event=cancel,
    )
    assert interrupted.interrupted is True
    assert interrupted.failed_count == 1
    assert ErrorCode.PROCESS_INTERRUPTED in interrupted.results[0].error_codes


def test_interrupted_write_permission_error_disk_full_and_no_content_in_logs(
    tmp_path: Path,
) -> None:
    job_id, _exec_id, storage, meta = _setup(tmp_path)
    cfg = DocumentIngestionConfig()
    log_buf = io.StringIO()
    configure_logging(level="INFO", component="test", stream=log_buf)

    secret_marker = "CONFIDENTIAL_INVOICE_LINE_ITEM_XYZ"

    # Interrupted read mid-stream leaves no .docstage_ temp files.
    class FailingStream(io.RawIOBase):
        def __init__(self) -> None:
            self._calls = 0

        def readable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            self._calls += 1
            if self._calls == 1:
                return f"%PDF-1.4\n{secret_marker}".encode()
            raise OSError("Simulated stream interruption")

    res_int = ingest_document_stream(
        FailingStream(),  # type: ignore[arg-type]
        original_filename="interrupted.pdf",
        job_id=job_id,
        storage=storage,
        metadata_store=meta,
        config=cfg,
    )
    assert res_int.status is DocumentValidationStatus.FAILED
    assert ErrorCode.STORAGE_UNAVAILABLE in res_int.error_codes
    leftovers = list((tmp_path / "storage").rglob(".docstage_*"))
    assert leftovers == []
    assert secret_marker not in log_buf.getvalue()

    # Permission error simulation.
    src_file = tmp_path / "perm.pdf"
    src_file.write_bytes(build_pdf())
    with patch.object(Path, "open", side_effect=PermissionError("denied")):
        res_perm = ingest_document(
            DocumentSubmission(source_path=src_file),
            job_id=job_id,
            storage=storage,
            metadata_store=meta,
            config=cfg,
        )
    assert res_perm.status is DocumentValidationStatus.FAILED
    assert ErrorCode.PERMISSION_DENIED in res_perm.error_codes

    # Disk-space failure simulation (ENOSPC) strictly during document staging write.
    import tempfile as _real_tempfile

    orig_ntf = _real_tempfile.NamedTemporaryFile

    def _enospc_on_stage(*args: object, **kwargs: object) -> object:
        if kwargs.get("prefix") == ".docstage_":
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_ntf(*args, **kwargs)  # type: ignore[arg-type,call-overload]

    with patch(
        "workora_engine.services.document_extraction.ingestion.tempfile.NamedTemporaryFile",
        side_effect=_enospc_on_stage,
    ):
        res_full = ingest_document_stream(
            io.BytesIO(build_pdf()),
            original_filename="nospace.pdf",
            job_id=job_id,
            storage=storage,
            metadata_store=meta,
            config=cfg,
        )
    assert res_full.status is DocumentValidationStatus.FAILED
    assert ErrorCode.DISK_FULL in res_full.error_codes

    # Workspace max_storage_bytes cap check.
    tiny_cfg = DocumentIngestionConfig(
        max_document_size_bytes=1024, max_batch_bytes=2048, max_storage_bytes=1024
    )
    big_ok = build_pdf(label="cap-test", extra_stream_payload=b"P" * 300)
    assert 520 < len(big_ok) < 1024
    # First write fills > 50% of cap, second exceeds max_storage_bytes.
    storage2 = LocalStorageBackend(tmp_path / "storage_cap")
    meta2 = DocumentMetadataStore(context=_P181_CTX)
    r1 = ingest_document_stream(
        io.BytesIO(big_ok),
        original_filename="one.pdf",
        job_id=job_id,
        storage=storage2,
        metadata_store=meta2,
        config=tiny_cfg,
    )
    assert r1.eligible_for_processing is True
    r2 = ingest_document_stream(
        io.BytesIO(build_pdf(label="cap-test-2", extra_stream_payload=b"Q" * 300)),
        original_filename="two.pdf",
        job_id=job_id,
        storage=storage2,
        metadata_store=meta2,
        config=tiny_cfg,
    )
    assert r2.status is DocumentValidationStatus.FAILED
    assert ErrorCode.DISK_FULL in r2.error_codes
