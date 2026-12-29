"""Integration tests for DEX-4 segmentation, DEX-2/DEX-3 integration, and reliability."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from tests.fixtures.pdf_extraction_builders import (
    PdfPageSpec,
    build_rich_pdf,
    hline_cmd,
    image_cmd,
    text_cmd,
    vline_cmd,
)
from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.logging import configure_logging
from workora_engine.core.models import JobId
from workora_engine.services.document_extraction import (
    BoundaryDecisionKind,
    BoundingBox,
    ClassificationStatus,
    Dex4Config,
    DocumentCategory,
    DocumentMetadataStore,
    LayoutStatus,
    OcrWord,
    RawOcrOutput,
    RenderedPageImage,
    analyze_document_dex4,
    analyze_documents_batch,
    extract_pdf_document,
    ingest_document_stream,
    process_document_hybrid,
)
from workora_engine.services.document_extraction.preprocessing import GrayImage, save_png_grayscale
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.storage.local import LocalStorageBackend

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _extract_dex2(tmp_path: Path, pdf_bytes: bytes, name: str = "bundle.pdf"):
    storage = LocalStorageBackend(tmp_path / "storage")
    meta = DocumentMetadataStore(context=_P181_CTX)
    ing = ingest_document_stream(
        io.BytesIO(pdf_bytes),
        original_filename=name,
        job_id=JobId.generate(),
        storage=storage,
        metadata_store=meta,
    )
    return extract_pdf_document(ing, storage=storage), ing, storage


def test_multidoc_mixed_bundle_blank_separator_and_attachment(tmp_path: Path) -> None:
    secret_marker = "CONFIDENTIAL_VENDOR_LINE_XYZ_99"
    log_buf = io.StringIO()
    configure_logging(level="INFO", component="test", stream=log_buf)

    # Page 1: Invoice from Alpha (Page 1 of 2) with table
    p1 = (
        text_cmd(50, 740, "ALPHA SUPPLIES LTD")
        + text_cmd(50, 710, "TAX INVOICE")
        + text_cmd(50, 680, "Invoice No: INV-1001")
        + text_cmd(50, 650, f"Bill To: Beta {secret_marker}")
        + hline_cmd(40, 560, 500)
        + text_cmd(50, 540, "Description")
        + text_cmd(260, 540, "Qty")
        + text_cmd(390, 540, "Total")
        + text_cmd(50, 515, "ItemA")
        + text_cmd(260, 515, "2")
        + text_cmd(390, 515, "100.00")
        + text_cmd(50, 490, "ItemB")
        + text_cmd(260, 490, "1")
        + text_cmd(390, 490, "50.00")
        + hline_cmd(40, 480, 500)
        + vline_cmd(40, 480, 560)
        + text_cmd(50, 40, "Page 1 of 2")
    )
    # Page 2: Continuation page WITHOUT repeated invoice title
    p2 = (
        text_cmd(50, 740, "ALPHA SUPPLIES LTD")
        + text_cmd(50, 680, "Invoice No: INV-1001 Continued")
        + text_cmd(50, 620, "Subtotal: 150.00")
        + text_cmd(50, 40, "Page 2 of 2")
    )
    # Page 3: Blank separator page
    p3 = b""
    # Page 4: Credit Note from Omega (Page 1 of 1)
    p4 = (
        text_cmd(50, 740, "OMEGA LOGISTICS INC")
        + text_cmd(50, 710, "CREDIT NOTE")
        + text_cmd(50, 680, "Credit Note No: CN-9001")
        + text_cmd(50, 650, "Original Invoice: INV-1001")
        + text_cmd(50, 40, "Page 1 of 1")
    )
    pdf = build_rich_pdf([PdfPageSpec(p1), PdfPageSpec(p2), PdfPageSpec(p3), PdfPageSpec(p4)])
    dex2, *_ = _extract_dex2(tmp_path, pdf)

    res = analyze_document_dex4(dex2, measure_memory=True)
    assert res.is_mixed_bundle is True
    assert len(res.derived_documents) == 2
    d1, d2 = res.derived_documents
    assert d1.classification.document_type is DocumentCategory.INVOICE
    assert d1.page_numbers == (1, 2, 3)  # Trailing blank separator stays traceable.
    assert d2.classification.document_type is DocumentCategory.CREDIT_NOTE
    assert d2.page_numbers == (4,)
    assert any(b.decision is BoundaryDecisionKind.SPLIT_HIGH_EVIDENCE for b in res.boundaries)
    assert any(b.decision is BoundaryDecisionKind.BLANK_SEPARATOR for b in res.boundaries)

    # Determinism: repeated run yields identical derived_document_ids and payload.
    res_repeat = analyze_document_dex4(dex2)
    assert [d.derived_document_id for d in res.derived_documents] == [
        d.derived_document_id for d in res_repeat.derived_documents
    ]
    # Privacy: zero extracted text in logs, zero internal paths in public dict.
    assert secret_marker not in log_buf.getvalue()
    assert str(tmp_path) not in json.dumps(res.to_public_dict())


def test_ambiguous_boundary_and_bad_page_sequence_preserved(tmp_path: Path) -> None:
    # Weak single signal (page number goes 3 -> 1 without distinct reference/vendor mismatch).
    p1 = text_cmd(50, 700, "TAX INVOICE") + text_cmd(50, 670, "Invoice Date: 2026-01-01") + text_cmd(50, 40, "Page 3 of 3")  # noqa: E501
    p2 = text_cmd(50, 700, "Some continuation text") + text_cmd(50, 40, "Page 2 of 3")
    pdf = build_rich_pdf([PdfPageSpec(p1), PdfPageSpec(p2)])
    dex2, *_ = _extract_dex2(tmp_path, pdf)
    res = analyze_document_dex4(dex2)
    # Non-monotonic sequence flags AMBIGUOUS_REVIEW_REQUIRED and keeps original grouping!
    assert len(res.derived_documents) == 1
    assert res.derived_documents[0].review_required is True
    assert res.boundaries[0].decision is BoundaryDecisionKind.AMBIGUOUS_REVIEW_REQUIRED
    assert res.overall_classification_status is ClassificationStatus.REVIEW_REQUIRED


def test_ocr_derived_dex3_layout_partial_failure_and_limits(tmp_path: Path) -> None:
    # Mixed PDF: page 1 scanned OCR (PURCHASE ORDER), page 2 unsupported filter failure.
    pdf = build_rich_pdf(
        [
            PdfPageSpec(image_cmd(0, 0, 612, 792), include_image_xobject=True),
            PdfPageSpec(b"", raw_stream_override=b"\x01\x02", filter_override="/JBIG2Decode"),
        ]
    )
    dex2, ing, storage = _extract_dex2(tmp_path, pdf)

    class _MockRenderer:
        renderer_name = "mock"

        def is_available(self) -> bool:
            return True

        def render_page(self, pdf_path, page_number, output_path, *, dpi, config):
            del pdf_path, config
            w, h = 200, 160
            save_png_grayscale(GrayImage(w, h, bytearray(b"\xff" * (w * h))), output_path)
            sha, size = compute_sha256_file(output_path)
            return RenderedPageImage(page_number, output_path, w, h, dpi, "L", sha, size)

    class _MockOcr:
        provider_name = "mock"

        def is_available(self) -> bool:
            return True

        def get_version(self) -> str:
            return "1.0"

        def list_languages(self) -> frozenset[str]:
            return frozenset({"eng"})

        def recognize(self, image_path, *, language, timeout_seconds):
            del image_path, language, timeout_seconds
            return RawOcrOutput(
                "mock",
                "1.0",
                "PURCHASE ORDER\nPO Number: PO-777\nShip To: Hub",
                (
                    OcrWord("PURCHASE", BoundingBox(20, 15, 80, 28), 94.0, 1, 1, 1),
                    OcrWord("ORDER", BoundingBox(85, 15, 130, 28), 95.0, 1, 1, 2),
                    OcrWord("PO", BoundingBox(20, 35, 38, 48), 92.0, 1, 2, 1),
                    OcrWord("Number:", BoundingBox(42, 35, 88, 48), 93.0, 1, 2, 2),
                    OcrWord("PO-777", BoundingBox(92, 35, 140, 48), 91.0, 1, 2, 3),
                    OcrWord("Ship", BoundingBox(20, 55, 50, 68), 90.0, 1, 3, 1),
                    OcrWord("To:", BoundingBox(54, 55, 72, 68), 90.0, 1, 3, 2),
                    OcrWord("Hub", BoundingBox(76, 55, 100, 68), 90.0, 1, 3, 3),
                ),
            )

    unified = process_document_hybrid(
        ing,
        storage=storage,
        dex2_result=dex2,
        ocr_engine=_MockOcr(),
        pdf_renderer=_MockRenderer(),
    )
    res = analyze_document_dex4(unified)
    assert res.pages[0].provenance == "LOCAL_OCR"
    assert res.pages[0].classification.document_type is DocumentCategory.PURCHASE_ORDER
    assert res.pages[1].layout_status is LayoutStatus.FAILED
    assert res.overall_layout_status is LayoutStatus.PARTIAL

    # Resource limit enforcement (`max_pages=1` rejects 2-page document).
    with pytest.raises(ProcessingError) as exc_lim:
        analyze_document_dex4(unified, config=Dex4Config(max_pages=1))
    assert exc_lim.value.code is ErrorCode.RESOURCE_LIMIT_EXCEEDED

    # Bounded batch API works across multiple docs.
    batch = analyze_documents_batch([dex2, unified], config=Dex4Config(max_concurrency=2))
    assert len(batch) == 2

    # Same-vendor two consecutive invoices split cleanly on new ref + page 1 reset.
    sv1 = (
        text_cmd(50, 740, "SAME VENDOR LTD")
        + text_cmd(50, 710, "TAX INVOICE")
        + text_cmd(50, 680, "Invoice No: INV-5001")
        + text_cmd(50, 40, "Page 1 of 1")
    )
    sv2 = (
        text_cmd(50, 740, "SAME VENDOR LTD")
        + text_cmd(50, 710, "TAX INVOICE")
        + text_cmd(50, 680, "Invoice No: INV-5002")
        + text_cmd(50, 40, "Page 1 of 1")
    )
    sv_dex2, *_ = _extract_dex2(tmp_path / "same_vendor", build_rich_pdf([PdfPageSpec(sv1), PdfPageSpec(sv2)]))  # noqa: E501
    sv_res = analyze_document_dex4(sv_dex2)
    assert len(sv_res.derived_documents) == 2
    assert sv_res.derived_documents[0].page_numbers == (1,)
    assert sv_res.derived_documents[1].page_numbers == (2,)
