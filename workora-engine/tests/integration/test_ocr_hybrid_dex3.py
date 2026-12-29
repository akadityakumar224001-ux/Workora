"""Integration tests for DEX-3 hybrid routing, mocked OCR pipeline, recovery, and security."""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path

from tests.fixtures.pdf_extraction_builders import PdfPageSpec, build_rich_pdf, image_cmd, text_cmd
from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.logging import configure_logging
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.services.document_extraction import (
    BoundingBox,
    DocumentExtractionStatus,
    DocumentMetadataStore,
    HybridRouteDecision,
    OcrConfig,
    OcrLanguageConfig,
    OcrStatus,
    OcrWord,
    RawOcrOutput,
    RenderedPageImage,
    extract_pdf_document,
    ingest_document_stream,
    process_document_hybrid,
)
from workora_engine.services.document_extraction.preprocessing import (
    GrayImage,
    save_png_grayscale,
)
from workora_engine.storage.local import LocalStorageBackend

from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _make_blank_or_bar_png(path: Path, *, blank: bool = False) -> tuple[int, int, str, int]:
    w, h = 100, 80
    px = bytearray(b"\xff" * (w * h))
    if not blank:
        for y in (20, 40, 60):
            for x in range(10, 90):
                px[y * w + x] = 25
    save_png_grayscale(GrayImage(w, h, px), path)
    sha, size = compute_sha256_file(path)
    return w, h, sha, size


class _FakeRenderer:
    renderer_name = "fake_renderer"

    def is_available(self) -> bool:
        return True

    def render_page(
        self, pdf_path: Path, page_number: int, output_path: Path, *, dpi: int, config: OcrConfig
    ) -> RenderedPageImage:
        del pdf_path, config
        w, h, sha, size = _make_blank_or_bar_png(output_path)
        return RenderedPageImage(page_number, output_path, w, h, dpi, "L", sha, size)


class _FakeOcrEngine:
    provider_name = "fake_ocr"

    def __init__(self, page_outputs: dict[int, RawOcrOutput | Exception]) -> None:
        self._outputs = page_outputs
        self.calls = 0
        self._lock = threading.Lock()

    def is_available(self) -> bool:
        return True

    def get_version(self) -> str:
        return "mock-1.0"

    def list_languages(self) -> frozenset[str]:
        return frozenset({"eng", "hin"})

    def recognize(
        self, image_path: Path, *, language: OcrLanguageConfig, timeout_seconds: float
    ) -> RawOcrOutput:
        del language, timeout_seconds
        with self._lock:
            self.calls += 1
        # Extract page number from filename p0001_prep.png / p0001_render.png if present.
        name = image_path.name
        pnum = 1
        if name.startswith("p") and name[1:5].isdigit():
            pnum = int(name[1:5])
        outcome = self._outputs.get(
            pnum,
            RawOcrOutput(
                "fake_ocr",
                "mock-1.0",
                f"SCANNED INVOICE PAGE {pnum} TOTAL 500.00",
                (
                    OcrWord("SCANNED", BoundingBox(10, 10, 40, 20), 92.0, 1, 1, 1),
                    OcrWord("INVOICE", BoundingBox(45, 10, 80, 20), 95.0, 1, 1, 2),
                    OcrWord("500.00", BoundingBox(10, 30, 50, 40), 90.0, 1, 2, 1),
                ),
            ),
        )
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_scenarios_i_j_l_hybrid_routing_and_no_duplication(tmp_path: Path) -> None:
    secret = "SECRET_OCR_CONTENT_7788"
    log_buf = io.StringIO()
    configure_logging(level="INFO", component="test", stream=log_buf)

    # Page 1: pure digital native text -> OCR MUST BE SKIPPED!
    # Page 2: image-only scanned page -> OCR_REQUIRED
    # Page 3: mixed native + large image -> MIXED_CONTENT_REVIEW (both preserved!)
    # Page 4: blank page -> BLANK_OR_EMPTY (OCR skipped!)
    pdf = build_rich_pdf(
        [
            PdfPageSpec(text_cmd(50, 700, "Native digital invoice page one valid text")),
            PdfPageSpec(image_cmd(0, 0, 612, 792), include_image_xobject=True),
            PdfPageSpec(
                text_cmd(50, 720, "Mixed header native text") + image_cmd(50, 100, 500, 500),
                include_image_xobject=True,
            ),
            PdfPageSpec(b""),
        ]
    )
    storage = LocalStorageBackend(tmp_path / "storage")
    meta = DocumentMetadataStore(tmp_path / "meta", context=_P181_CTX)
    ing = ingest_document_stream(
        io.BytesIO(pdf),
        original_filename="mixed_scan.pdf",
        job_id=JobId.generate(),
        storage=storage,
        metadata_store=meta,
    )
    dex2 = extract_pdf_document(ing, storage=storage)
    engine = _FakeOcrEngine(
        {
            2: RawOcrOutput(
                "fake_ocr",
                "mock-1.0",
                f"SCANNED PAGE 2 {secret}",
                (OcrWord("SCANNED", BoundingBox(5, 5, 40, 15), 93.0, 1, 1, 1),),
            ),
            3: RawOcrOutput(
                "fake_ocr",
                "mock-1.0",
                "OCR SUPPLEMENT ON MIXED PAGE",
                (OcrWord("OCR", BoundingBox(5, 5, 25, 15), 88.0, 1, 1, 1),),
            ),
        }
    )
    res = process_document_hybrid(
        ing,
        storage=storage,
        dex2_result=dex2,
        ocr_engine=engine,
        pdf_renderer=_FakeRenderer(),
        config=OcrConfig(max_concurrency=2, low_text_density_chars=5),
        measure_memory=True,
    )
    assert res.total_pages == 4
    assert res.native_only_pages == (1,)
    assert res.ocr_processed_pages == (2, 3)
    assert res.mixed_review_pages == (3,)
    assert res.blank_pages == (4,)
    assert engine.calls == 2  # Pages 1 and 4 NEVER sent to OCR!
    # Mixed page preserves BOTH native & OCR separately without concatenating duplicates.
    p3 = res.page_results[2]
    assert p3.native_result is not None and p3.ocr_result is not None
    assert "Mixed header native text" in p3.primary_text
    assert "OCR SUPPLEMENT" not in p3.primary_text
    assert "OCR SUPPLEMENT" in p3.ocr_result.extracted_text
    # Zero extracted content in logs & zero internal paths in public dict.
    assert secret not in log_buf.getvalue()
    pub = res.to_public_dict()
    assert str(tmp_path) not in json.dumps(pub)


def test_scenarios_a_k_l_empty_multilang_and_standalone_png(tmp_path: Path) -> None:
    img_path = tmp_path / "scan.png"
    _make_blank_or_bar_png(img_path)
    storage = LocalStorageBackend(tmp_path / "storage")
    meta = DocumentMetadataStore(context=_P181_CTX)
    ing = ingest_document_stream(
        io.BytesIO(img_path.read_bytes()),
        original_filename="scan.png",
        job_id=JobId.generate(),
        storage=storage,
        metadata_store=meta,
    )

    # K: Devanagari script detected while configured only for 'eng' -> REVIEW_REQUIRED.
    eng_only_engine = _FakeOcrEngine(
        {
            1: RawOcrOutput(
                "fake_ocr",
                "mock-1.0",
                "बीजक संख्या 12345 Total Amount",
                (
                    OcrWord("बीजक", BoundingBox(5, 5, 35, 18), 90.0, 1, 1, 1),
                    OcrWord("Total", BoundingBox(40, 5, 70, 18), 94.0, 1, 1, 2),
                ),
            )
        }
    )
    res_ml = process_document_hybrid(
        ing,
        storage=storage,
        ocr_engine=eng_only_engine,
        config=OcrConfig(language=OcrLanguageConfig(languages=("eng",))),
    )
    ocr_p = res_ml.page_results[0].ocr_result
    assert ocr_p is not None
    assert ocr_p.quality.mixed_language_warning is True
    assert "DEVANAGARI" in ocr_p.quality.detected_scripts
    assert ocr_p.status is OcrStatus.REVIEW_REQUIRED

    # L: Empty OCR output produces OCR_EMPTY.
    empty_engine = _FakeOcrEngine({1: RawOcrOutput("fake_ocr", "mock-1.0", "", ())})
    res_empty = process_document_hybrid(
        ing,
        storage=storage,
        ocr_engine=empty_engine,
        config=OcrConfig(enable_checkpoints=False),
    )
    assert res_empty.page_results[0].ocr_result is not None
    assert res_empty.page_results[0].ocr_result.status is OcrStatus.OCR_EMPTY


def test_scenarios_o_r_s_t_retry_timeout_partial_failure_cancel_and_checkpoints(
    tmp_path: Path,
) -> None:
    pdf = build_rich_pdf(
        [
            PdfPageSpec(image_cmd(0, 0, 612, 792), include_image_xobject=True),
            PdfPageSpec(image_cmd(0, 0, 612, 792), include_image_xobject=True),
            PdfPageSpec(image_cmd(0, 0, 612, 792), include_image_xobject=True),
        ]
    )
    storage = LocalStorageBackend(tmp_path / "storage")
    meta = DocumentMetadataStore(context=_P181_CTX)
    ing = ingest_document_stream(
        io.BytesIO(pdf),
        original_filename="three_scans.pdf",
        job_id=JobId.generate(),
        storage=storage,
        metadata_store=meta,
    )
    dex2 = extract_pdf_document(ing, storage=storage)

    # S & O: Page 2 times out (retried max_retries=1 -> 2 calls), pages 1 & 3 succeed!
    partial_engine = _FakeOcrEngine(
        {2: ProcessingError("timed out", code=ErrorCode.TIMEOUT_ERROR)}
    )
    exec1 = ExecutionId.generate()
    res1 = process_document_hybrid(
        ing,
        storage=storage,
        dex2_result=dex2,
        ocr_engine=partial_engine,
        pdf_renderer=_FakeRenderer(),
        config=OcrConfig(max_concurrency=1, max_retries=1, low_text_density_chars=5),
        execution_id=exec1,
    )
    assert res1.status is DocumentExtractionStatus.PARTIAL_EXTRACTION
    assert res1.failed_pages == (2,)
    assert partial_engine.calls == 4  # p1(1) + p2(2 w/ retry) + p3(1)
    assert res1.page_results[0].route_decision is HybridRouteDecision.OCR_REQUIRED
    assert res1.page_results[0].ocr_result is not None
    assert "PAGE 1" in res1.page_results[0].ocr_result.extracted_text

    # T: Repeat run resumes pages 1 & 3 from checkpoints; only failed page 2 re-runs!
    resume_engine = _FakeOcrEngine({})
    res2 = process_document_hybrid(
        ing,
        storage=storage,
        dex2_result=dex2,
        ocr_engine=resume_engine,
        pdf_renderer=_FakeRenderer(),
        config=OcrConfig(max_concurrency=1, max_retries=1, low_text_density_chars=5),
        execution_id=ExecutionId.generate(),
        resume_from_execution_id=exec1,
    )
    assert res2.resumed_from_checkpoint_pages == (1, 3)
    assert resume_engine.calls == 1
    assert res2.failed_pages == ()
    assert res2.status in {
        DocumentExtractionStatus.EXTRACTED,
        DocumentExtractionStatus.EXTRACTED_WITH_WARNINGS,
    }

    # R: Cancel event interrupts unstarted pages cleanly (never false complete).
    cancel = threading.Event()
    cancel.set()
    res_cancel = process_document_hybrid(
        ing,
        storage=storage,
        dex2_result=dex2,
        ocr_engine=_FakeOcrEngine({}),
        pdf_renderer=_FakeRenderer(),
        config=OcrConfig(enable_checkpoints=False),
        cancel_event=cancel,
    )
    assert res_cancel.status is DocumentExtractionStatus.EXTRACTION_FAILED
    assert all(
        e.code is ErrorCode.PROCESS_INTERRUPTED for e in res_cancel.errors
    )
