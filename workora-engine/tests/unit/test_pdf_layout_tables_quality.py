"""Unit tests for DEX-2 layout, table candidates, quality scoring, and config."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ProcessingError
from workora_engine.services.document_extraction import (
    BoundingBox,
    CoordinateTableExtractor,
    FontInfo,
    ImageRegion,
    PageExtractionStatus,
    PageProcessingRecommendation,
    PdfExtractionConfig,
    RawPageData,
    RulingLine,
    TableCandidateKind,
    WordToken,
    load_pdf_extraction_config,
)
from workora_engine.services.document_extraction.layout import analyze_page_layout
from workora_engine.services.document_extraction.quality import assess_page_quality


def _word(text: str, x0: float, y0: float, w: float = 30.0, h: float = 10.0, idx: int = 0) -> WordToken:  # noqa: E501
    return WordToken(
        text=text,
        bbox=BoundingBox(x0, y0, x0 + w, y0 + h),
        font=FontInfo(font_name="Helvetica", font_size=10.0),
        source_order_index=idx,
    )


def test_table_extractor_distinguishes_extracted_possible_and_table_like() -> None:
    cfg = PdfExtractionConfig()
    ext = CoordinateTableExtractor()

    # Clean 3x4 invoice table with ruling lines -> EXTRACTED_TABLE.
    clean_words = (
        _word("Item", 50, 100, 40),
        _word("Qty", 200, 100, 25),
        _word("Price", 300, 100, 35),
        _word("Total", 400, 100, 35),
        _word("Widget", 50, 120, 45),
        _word("2", 200, 120, 15),
        _word("10.00", 300, 120, 35),
        _word("20.00", 400, 120, 35),
        _word("Service", 50, 140, 45),
        _word("1", 200, 140, 15),
        _word("50.00", 300, 140, 35),
        _word("50.00", 400, 140, 35),
    )
    rulings = (
        RulingLine(45, 95, 450, 95, "H"),
        RulingLine(45, 155, 450, 155, "H"),
    )
    tables = ext.extract_tables(
        page_number=1, blocks=(), words=clean_words, rulings=rulings, config=cfg
    )
    assert len(tables) == 1
    assert tables[0].kind is TableCandidateKind.EXTRACTED_TABLE
    assert tables[0].row_count == 3
    assert tables[0].col_count == 4
    assert tables[0].has_ruling_lines is True

    # Sparse table-like text (only 2/5 slots filled per row -> 0.40) -> TABLE_LIKE_TEXT, empty rows!
    sparse_words = (
        _word("A", 50, 200, 20),
        _word("B", 150, 200, 20),
        _word("C", 250, 220, 20),
        _word("D", 350, 220, 20),
        _word("E", 450, 240, 20),
        _word("F", 550, 240, 20),
    )
    sparse = ext.extract_tables(
        page_number=1, blocks=(), words=sparse_words, rulings=(), config=cfg
    )
    assert len(sparse) == 1
    assert sparse[0].kind is TableCandidateKind.TABLE_LIKE_TEXT
    assert sparse[0].rows == ()


def test_layout_handles_low_density_and_config_rejects_unknown_keys(tmp_path: Path) -> None:
    cfg = PdfExtractionConfig()
    # Low text density without images is NOT treated as failure!
    words = (_word("Thank", 50, 200, 35), _word("you", 90, 200, 25))
    layout = analyze_page_layout(words, page_number=1, page_width=612, page_height=792, config=cfg)
    raw = RawPageData(
        page_number=1,
        width_pt=612,
        height_pt=792,
        rotation_deg=0,
        words=words,
        image_regions=(),
        ruling_lines=(),
    )
    q, status, rec, warnings = assess_page_quality(raw, layout, (), cfg)
    assert status is PageExtractionStatus.EXTRACTED_WITH_WARNINGS
    assert rec is PageProcessingRecommendation.NATIVE_TEXT_SUFFICIENT
    assert q.char_count == 8
    assert any("Low native text" in w for w in warnings)

    # Small logo image (<15% area) alongside dense text stays NATIVE_TEXT_SUFFICIENT.
    dense_words = tuple(_word(f"Word{i}", 50 + (i % 8) * 35, 100 + (i // 8) * 16) for i in range(16))  # noqa: E501
    dense_layout = analyze_page_layout(
        dense_words, page_number=1, page_width=612, page_height=792, config=cfg
    )
    small_logo = ImageRegion(BoundingBox(20, 20, 60, 60), 40, 40, 0.004, "Logo")
    raw_logo = RawPageData(1, 612, 792, 0, dense_words, (small_logo,), ())
    _q2, st2, rec2, _w2 = assess_page_quality(raw_logo, dense_layout, (), cfg)
    assert st2 is PageExtractionStatus.EXTRACTED
    assert rec2 is PageProcessingRecommendation.NATIVE_TEXT_SUFFICIENT

    # Strict config loader tests.
    good = tmp_path / "dex2.json"
    good.write_text(json.dumps({"max_pdf_pages": 20}), encoding="utf-8")
    assert load_pdf_extraction_config(good).max_pdf_pages == 20

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"nope": 1}), encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_pdf_extraction_config(bad)
