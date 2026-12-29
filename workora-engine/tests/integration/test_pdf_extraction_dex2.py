"""Integration tests covering all 16 DEX-2 §13 PDF scenarios, recovery, and security."""

from __future__ import annotations

import io
import json
import threading
import zlib
from pathlib import Path

import pytest

from tests.fixtures.doc_builders import build_png
from tests.fixtures.pdf_extraction_builders import (
    SAMPLE_TOUNICODE_CMAP,
    PdfPageSpec,
    build_rich_pdf,
    hline_cmd,
    image_cmd,
    rotated_text_cmd,
    text_cmd,
    vline_cmd,
)
from workora_engine.core.exceptions import ErrorCode, InputError
from workora_engine.core.logging import configure_logging
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.services.document_extraction import (
    DocumentExtractionStatus,
    DocumentIngestionConfig,
    DocumentMetadataStore,
    PageExtractionStatus,
    PageProcessingRecommendation,
    PdfExtractionConfig,
    StdlibPdfDocumentLoader,
    TableCandidateKind,
    build_ocr_handoff_list,
    extract_pdf_document,
    ingest_document_stream,
)
from workora_engine.storage.local import LocalStorageBackend

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _ingest_and_extract(
    tmp_path: Path,
    pdf_bytes: bytes,
    *,
    filename: str = "sample.pdf",
    extract_cfg: PdfExtractionConfig | None = None,
    ingest_cfg: DocumentIngestionConfig | None = None,
    resume_from: ExecutionId | None = None,
    execution_id: ExecutionId | None = None,
    cancel_event: threading.Event | None = None,
):
    job_id = JobId.generate()
    storage = LocalStorageBackend(tmp_path / "storage")
    meta = DocumentMetadataStore(tmp_path / "meta", context=_P181_CTX)
    ing = ingest_document_stream(
        io.BytesIO(pdf_bytes),
        original_filename=filename,
        job_id=job_id,
        storage=storage,
        metadata_store=meta,
        config=ingest_cfg or DocumentIngestionConfig(),
    )
    assert ing.eligible_for_processing is True, (filename, ing.status, ing.error_codes)
    res = extract_pdf_document(
        ing,
        storage=storage,
        config=extract_cfg or PdfExtractionConfig(),
        execution_id=execution_id,
        resume_from_execution_id=resume_from,
        cancel_event=cancel_event,
        measure_memory=True,
    )
    return res, ing, storage, meta


def test_scenarios_a_b_e_basic_multipage_header_footer_and_cmap(tmp_path: Path) -> None:
    p1 = (
        text_cmd(50, 760, "ACME CORPORATION HEADER")
        + text_cmd(50, 500, "Invoice Reference INV-2026-001 Total USD 1250.00", font="/F2")
        + b"BT /FU 12 Tf 1 0 0 1 50 470 Tm <0102030405> Tj ET\n"
        + text_cmd(50, 30, "Page 1 Footer Confidential")
    )
    p2 = text_cmd(50, 700, "Second page continuation notes and payment terms.")
    p3 = text_cmd(50, 700, "Third page appendix with additional summary details.")
    pdf = build_rich_pdf(
        [
            PdfPageSpec(p1, compress=True, tounicode_cmap=SAMPLE_TOUNICODE_CMAP),
            PdfPageSpec(p2, compress=True),
            PdfPageSpec(p3, compress=False),
        ]
    )
    res, ing, _storage, _meta = _ingest_and_extract(tmp_path, pdf, filename="multi.pdf")
    assert res.status is DocumentExtractionStatus.EXTRACTED
    assert res.total_pages == 3
    assert res.extracted_pages_count == 3
    assert [p.page_number for p in res.page_results] == [1, 2, 3]
    page1 = res.page_results[0]
    assert "INV-2026-001" in page1.extracted_text
    assert "INVWX" in page1.extracted_text  # decoded via ToUnicode bfchar + bfrange
    regions = {b.region for b in page1.text_blocks}
    assert {"HEADER", "BODY", "FOOTER"}.issubset(regions)
    assert page1.source_sha256 == ing.sha256
    assert page1.text_blocks[0].bbox.y1 > page1.text_blocks[0].bbox.y0
    # Zero internal paths leaked in public serialization.
    pub = res.to_public_dict()
    assert "storage_key" not in json.dumps(pub)
    assert str(tmp_path) not in json.dumps(pub)


def test_scenarios_c_d_multicolumn_and_table_candidates(tmp_path: Path) -> None:
    # C: Two-column prose page
    col_stream = (
        text_cmd(50, 680, "Left column line one text here")
        + text_cmd(50, 660, "Left column line two text here")
        + text_cmd(50, 640, "Left column line three text here")
        + text_cmd(340, 680, "Right column line one text here")
        + text_cmd(340, 660, "Right column line two text here")
        + text_cmd(340, 640, "Right column line three text here")
    )
    pdf_col = build_rich_pdf([PdfPageSpec(col_stream)])
    res_col, *_ = _ingest_and_extract(tmp_path / "col", pdf_col)
    assert res_col.page_results[0].reading_order_mode == "MULTI_COLUMN"
    idx_left3 = res_col.page_results[0].extracted_text.index("Left column line three")
    idx_right1 = res_col.page_results[0].extracted_text.index("Right column line one")
    assert idx_left3 < idx_right1

    # D: Invoice table structure with ruling lines
    tbl_stream = (
        hline_cmd(40, 560, 540)
        + text_cmd(50, 540, "Description")
        + text_cmd(220, 540, "Qty")
        + text_cmd(300, 540, "Price")
        + text_cmd(390, 540, "Tax")
        + text_cmd(470, 540, "Total")
        + hline_cmd(40, 530, 540)
        + text_cmd(50, 510, "Consulting")
        + text_cmd(220, 510, "4")
        + text_cmd(300, 510, "100.00")
        + text_cmd(390, 510, "40.00")
        + text_cmd(470, 510, "440.00")
        + text_cmd(50, 490, "Hosting")
        + text_cmd(220, 490, "1")
        + text_cmd(300, 490, "200.00")
        + text_cmd(390, 490, "20.00")
        + text_cmd(470, 490, "220.00")
        + hline_cmd(40, 480, 540)
        + vline_cmd(40, 480, 560)
    )
    pdf_tbl = build_rich_pdf([PdfPageSpec(tbl_stream)])
    res_tbl, *_ = _ingest_and_extract(tmp_path / "tbl", pdf_tbl)
    p = res_tbl.page_results[0]
    assert len(p.table_candidates) == 1
    assert p.table_candidates[0].kind is TableCandidateKind.EXTRACTED_TABLE
    assert p.table_candidates[0].row_count == 3
    assert p.table_candidates[0].col_count == 5
    assert p.table_candidates[0].has_ruling_lines is True


def test_scenarios_f_g_h_i_j_k_o_mixed_scanned_blank_font_overlap_rotated_repeated(
    tmp_path: Path,
) -> None:
    # Page 1 (F + K): normal + rotated text -> ambiguous reading order
    p_rot_ambig = text_cmd(50, 600, "Normal horizontal invoice heading") + rotated_text_cmd(
        100, 400, "WATERMARK"
    )
    # Page 2 (G): mixed native text + large embedded image (>=15% page area)
    p_mixed = text_cmd(50, 700, "Header text on mixed scan page") + image_cmd(50, 100, 500, 500)
    # Page 3 (H): scanned-image-only page
    p_scan = image_cmd(0, 0, 612, 792)
    # Page 4 (I): blank page
    p_blank = b""
    # Page 5 (J): CID/Identity-H font without /ToUnicode
    p_badfont = b"BT /FCID 12 Tf 1 0 0 1 50 700 Tm <00100011001200130014> Tj ET\n"
    # Page 6 (O): repeated text blocks
    p_repeat = b"".join(text_cmd(50, 700 - i * 24, "DUPLICATE HEADER LINE") for i in range(6))

    pdf = build_rich_pdf(
        [
            PdfPageSpec(p_rot_ambig),
            PdfPageSpec(p_mixed, include_image_xobject=True),
            PdfPageSpec(p_scan, include_image_xobject=True),
            PdfPageSpec(p_blank),
            PdfPageSpec(p_badfont, cid_font_no_cmap=True),
            PdfPageSpec(p_repeat),
        ]
    )
    res, *_ = _ingest_and_extract(tmp_path, pdf)
    assert res.total_pages == 6
    pages = {p.page_number: p for p in res.page_results}

    # F & K
    assert pages[1].quality.rotated_block_count == 1
    assert pages[1].reading_order_mode == "AMBIGUOUS_SOURCE_ORDER"
    assert pages[1].quality.reading_order_ambiguous is True
    # G
    assert pages[2].recommendation is PageProcessingRecommendation.MIXED_CONTENT_REVIEW
    assert 2 in res.mixed_review_pages
    # H
    assert pages[3].status is PageExtractionStatus.NO_NATIVE_TEXT
    assert pages[3].recommendation is PageProcessingRecommendation.OCR_CANDIDATE
    assert 3 in res.ocr_candidate_pages
    # I
    assert pages[4].status is PageExtractionStatus.NO_NATIVE_TEXT
    assert pages[4].recommendation is PageProcessingRecommendation.BLANK_OR_EMPTY
    assert 4 in res.blank_pages
    # J
    assert pages[5].quality.unusual_font_encoding is True
    assert pages[5].quality.replacement_char_count > 0
    assert pages[5].status is PageExtractionStatus.REVIEW_REQUIRED
    assert pages[5].recommendation is PageProcessingRecommendation.OCR_CANDIDATE
    # O
    assert pages[6].quality.repeated_block_ratio >= 0.50
    assert any("repeated" in w.lower() for w in pages[6].warnings)

    # DEX-3 handoff list contains pages 2, 3, and 5 cleanly.
    handoffs = build_ocr_handoff_list(res)
    assert [h.page_number for h in handoffs] == [2, 3, 5]


def test_scenarios_l_m_p_corrupt_encrypted_partial_failure_and_zip_bomb(tmp_path: Path) -> None:
    # M: Encrypted PDF refused cleanly by loader.
    enc_path = tmp_path / "enc.pdf"
    enc_path.write_bytes(build_rich_pdf([PdfPageSpec(text_cmd(50, 700, "secret"))], encrypted=True))
    with pytest.raises(InputError) as exc_enc:
        StdlibPdfDocumentLoader().open(enc_path, PdfExtractionConfig())
    assert exc_enc.value.code is ErrorCode.PDF_ENCRYPTED

    # L: Corrupted PDF refused cleanly by loader.
    corrupt_path = tmp_path / "bad.pdf"
    corrupt_path.write_bytes(b"%PDF-1.4\ntruncated")
    with pytest.raises(InputError) as exc_bad:
        StdlibPdfDocumentLoader().open(corrupt_path, PdfExtractionConfig())
    assert exc_bad.value.code is ErrorCode.CORRUPTED_FILE

    # P: Partial page extraction failure (page 2 uses unsupported filter /JBIG2Decode).
    pdf_partial = build_rich_pdf(
        [
            PdfPageSpec(text_cmd(50, 700, "Page one valid digital invoice content")),
            PdfPageSpec(
                b"",
                raw_stream_override=b"\x00\x01\x02",
                filter_override="/JBIG2Decode",
            ),
            PdfPageSpec(text_cmd(50, 700, "Page three still extracted cleanly")),
        ]
    )
    res_p, *_ = _ingest_and_extract(tmp_path / "partial", pdf_partial)
    assert res_p.status is DocumentExtractionStatus.PARTIAL_EXTRACTION
    assert res_p.failed_pages == (2,)
    assert res_p.page_results[1].errors[0].code is ErrorCode.PDF_UNSUPPORTED_FILTER
    assert "Page one" in res_p.page_results[0].extracted_text
    assert "Page three" in res_p.page_results[2].extracted_text

    # FlateDecode decompression bomb capped safely.
    bomb_stream = zlib.compress(b"A" * 50_000)
    pdf_bomb = build_rich_pdf(
        [PdfPageSpec(b"", raw_stream_override=bomb_stream, filter_override="/FlateDecode")]
    )
    res_b, *_ = _ingest_and_extract(
        tmp_path / "bomb",
        pdf_bomb,
        extract_cfg=PdfExtractionConfig(max_decompressed_stream_bytes=4096, max_total_decompressed_bytes=8192),  # noqa: E501
    )
    assert res_b.status is DocumentExtractionStatus.EXTRACTION_FAILED
    assert res_b.page_results[0].errors[0].code is ErrorCode.RESOURCE_LIMIT_EXCEEDED


def test_scenario_n_large_pdf_checkpoint_resume_cancellation_and_security(
    tmp_path: Path,
) -> None:
    secret_text = "INVOICE_SECRET_TOKEN_9911"
    log_buf = io.StringIO()
    configure_logging(level="INFO", component="test", stream=log_buf)

    pages = [
        PdfPageSpec(
            text_cmd(50, 720 - (i % 10) * 18, f"Large page {i} {secret_text}"),
            compress=True,
        )
        for i in range(1, 26)
    ]
    large_pdf = build_rich_pdf(pages)
    exec1 = ExecutionId.generate()
    res1, ing, storage, _meta = _ingest_and_extract(tmp_path, large_pdf, execution_id=exec1)
    assert res1.status is DocumentExtractionStatus.EXTRACTED
    assert res1.total_pages == 25
    assert res1.peak_traced_memory_bytes is not None
    # Zero extracted content in logs!
    assert secret_text not in log_buf.getvalue()

    # Resume from verified checkpoints (no re-parsing needed).
    exec2 = ExecutionId.generate()
    res2 = extract_pdf_document(
        ing,
        storage=storage,
        execution_id=exec2,
        resume_from_execution_id=exec1,
    )
    assert res2.status is DocumentExtractionStatus.EXTRACTED
    assert len(res2.resumed_from_checkpoint_pages) == 25
    # Deterministic text match between runs.
    assert [p.extracted_text for p in res1.page_results] == [
        p.extracted_text for p in res2.page_results
    ]

    # Cancel event marks remaining pages failed cleanly (never false EXTRACTED).
    cancel = threading.Event()
    cancel.set()
    res_cancel = extract_pdf_document(ing, storage=storage, cancel_event=cancel)
    assert res_cancel.status is DocumentExtractionStatus.EXTRACTION_FAILED
    assert res_cancel.errors[0].code is ErrorCode.PROCESS_INTERRUPTED

    # DEX-1 non-PDF rejected from extract_pdf_document.
    png_ing = ingest_document_stream(
        io.BytesIO(build_png()),
        original_filename="scan.png",
        job_id=JobId.generate(),
        storage=storage,
        metadata_store=DocumentMetadataStore(context=_P181_CTX),
    )
    with pytest.raises(InputError) as exc_npdf:
        extract_pdf_document(png_ing, storage=storage)
    assert exc_npdf.value.code is ErrorCode.UNSUPPORTED_FORMAT

    # Staged PDF tampering caught by SHA-256 re-verification.
    assert ing.metadata.storage_key is not None
    staged = storage.resolve_internal_path(ing.metadata.storage_key)
    staged.write_bytes(staged.read_bytes() + b"\n%tampered")
    tamper_res = extract_pdf_document(ing, storage=storage)
    assert tamper_res.status is DocumentExtractionStatus.EXTRACTION_FAILED
    assert tamper_res.errors[0].code is ErrorCode.HASH_MISMATCH
