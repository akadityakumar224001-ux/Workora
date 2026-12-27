"""Unit tests for DEX-4 classification, regions, layout analysis, and table structures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.services.document_extraction import (
    BoundingBox,
    ClassificationStatus,
    Dex4Config,
    DocumentCategory,
    LayoutElement,
    RegionType,
    TableCandidate,
    TableCandidateKind,
    TableCell,
    classify_elements,
    load_dex4_config,
)
from workora_engine.services.document_extraction.layout_analysis import (
    detect_repeated_headers_and_footers,
    identify_page_regions,
)
from workora_engine.services.document_extraction.table_structure import (
    _enrich_table_candidate,
    link_multipage_tables,
)


def _el(
    text: str,
    y0: float,
    *,
    x0: float = 50.0,
    x1: float = 400.0,
    page: int = 1,
    idx: int = 0,
    overlap: bool = False,
) -> LayoutElement:
    return LayoutElement(
        element_id=f"p{page}_el{idx}",
        page_number=page,
        text=text,
        bbox=BoundingBox(x0, y0, x1, y0 + 14.0),
        provenance="NATIVE_PDF_TEXT",
        source_block_id=f"b{idx}",
        reading_order_index=idx,
        has_overlap=overlap,
    )


def test_classifier_covers_all_categories_conflicts_and_unknown() -> None:
    cfg = Dex4Config()
    heights = {1: 792.0}

    cases: list[tuple[list[str], DocumentCategory]] = [
        (["TAX INVOICE", "Invoice No: INV-101", "Bill To: Acme"], DocumentCategory.INVOICE),
        (
            ["CREDIT NOTE", "Credit Note No: CN-10", "Original Invoice: INV-101"],
            DocumentCategory.CREDIT_NOTE,
        ),
        (
            ["DEBIT NOTE", "Debit Note No: DN-20", "Adjustment Reason: Short charge"],
            DocumentCategory.DEBIT_NOTE,
        ),
        (
            ["PAYMENT RECEIPT", "Amount Paid: 50.00", "Paid by Visa ending 1234"],
            DocumentCategory.RECEIPT,
        ),
        (
            ["PURCHASE ORDER", "PO Number: PO-500", "Ship To: Warehouse"],
            DocumentCategory.PURCHASE_ORDER,
        ),
        (
            ["DELIVERY NOTE", "Qty Delivered: 10", "Received By: Store"],
            DocumentCategory.DELIVERY_NOTE,
        ),
        (
            ["STATEMENT OF ACCOUNT", "Opening Balance: 100.00", "Closing Balance: 250.00"],
            DocumentCategory.VENDOR_STATEMENT,
        ),
        (
            ["QUOTATION", "Terms and Conditions apply"],
            DocumentCategory.OTHER_BUSINESS_DOCUMENT,
        ),
    ]
    for lines, expected in cases:
        elems = [_el(t, 40.0 + i * 24.0, idx=i) for i, t in enumerate(lines)]
        res = classify_elements(elems, page_heights=heights, config=cfg)
        assert res.document_type is expected, (lines, res.document_type)
        assert res.confidence is None  # Never invent probability from rule sums!
        assert len(res.evidence) >= 2
        assert res.status is ClassificationStatus.CLASSIFIED

    # Weak single keyword ("Subtotal") must NOT force INVOICE classification.
    weak = classify_elements([_el("Subtotal: 50.00", 400.0)], page_heights=heights, config=cfg)
    assert weak.document_type is DocumentCategory.UNKNOWN
    assert weak.status is ClassificationStatus.UNKNOWN

    # Conflicting strong titles (INVOICE + PURCHASE ORDER) -> REVIEW_REQUIRED.
    conflict = classify_elements(
        [
            _el("INVOICE", 40.0, idx=0),
            _el("Invoice No: 123", 60.0, idx=1),
            _el("PURCHASE ORDER", 90.0, idx=2),
            _el("PO Number: 456", 110.0, idx=3),
        ],
        page_heights=heights,
        config=cfg,
    )
    assert conflict.status is ClassificationStatus.REVIEW_REQUIRED
    assert "INVOICE" in conflict.conflicting_categories
    assert "PURCHASE_ORDER" in conflict.conflicting_categories

    # ML enabled without local model fails cleanly.
    with pytest.raises(ProcessingError) as exc_ml:
        classify_elements(
            [_el("INVOICE", 40.0)],
            page_heights=heights,
            config=Dex4Config(enable_ml_classifier=True),
        )
    assert exc_ml.value.code is ErrorCode.CONFIGURATION_ERROR


def test_regions_repeated_headers_and_overlap_uncertainty() -> None:
    cfg = Dex4Config()
    p1 = (
        _el("ACME CORP GLOBAL", 30.0, page=1, idx=0),
        _el("Bill To: Buyer LLC", 160.0, page=1, idx=1),
        _el("Subtotal: 100.00", 500.0, page=1, idx=2),
        _el("Bank Details IBAN GB00TEST", 540.0, page=1, idx=3),
        _el("Overlapping text", 300.0, page=1, idx=4, overlap=True),
        _el("Page 1 of 2", 750.0, page=1, idx=5),
    )
    p2 = (
        _el("ACME CORP GLOBAL", 30.0, page=2, idx=0),
        _el("Page 2 of 2", 750.0, page=2, idx=1),
    )
    rep_h, _rep_f = detect_repeated_headers_and_footers(
        [(1, p1, 792.0), (2, p2, 792.0)],
        header_band_ratio=cfg.header_band_ratio,
        footer_band_ratio=cfg.footer_band_ratio,
    )
    assert "acme corp global" in rep_h

    regions, _warns = identify_page_regions(
        page_number=1,
        elements=p1,
        table_bboxes=(),
        page_height=792.0,
        provenance="NATIVE_PDF_TEXT",
        repeated_headers=rep_h,
        repeated_footers=frozenset(),
        config=cfg,
    )
    types = {r.region_type for r in regions}
    assert {
        RegionType.PAGE_HEADER,
        RegionType.BILLING_ADDRESS,
        RegionType.SUBTOTAL_SECTION,
        RegionType.BANK_DETAILS,
        RegionType.UNKNOWN_REGION,
        RegionType.PAGE_NUMBER,
    }.issubset(types)
    assert any(r.uncertain for r in regions)


def test_table_structure_multiline_merged_malformed_and_multipage_link() -> None:
    # Page 1 table: header + data row + continuation line + merged spanning cell + malformed row.
    c1 = TableCandidate(
        table_id="p1_t0",
        page_number=1,
        kind=TableCandidateKind.EXTRACTED_TABLE,
        bbox=BoundingBox(40, 200, 500, 320),
        row_count=5,
        col_count=3,
        rows=(
            (
                TableCell(0, 0, "Description", BoundingBox(40, 200, 200, 215), 1),
                TableCell(0, 1, "Qty", BoundingBox(250, 200, 300, 215), 1),
                TableCell(0, 2, "Total", BoundingBox(380, 200, 480, 215), 1),
            ),
            (
                TableCell(1, 0, "Consulting", BoundingBox(40, 225, 160, 240), 1),
                TableCell(1, 1, "2", BoundingBox(250, 225, 290, 240), 1),
                TableCell(1, 2, "200.00", BoundingBox(380, 225, 460, 240), 1),
            ),
            (
                TableCell(2, 0, "Phase 2 onsite", BoundingBox(40, 242, 170, 255), 3),
                TableCell(2, 1, "", BoundingBox(250, 242, 290, 255), 0),
                TableCell(2, 2, "", BoundingBox(380, 242, 460, 255), 0),
            ),
            (
                TableCell(3, 0, "Section Total Spanning", BoundingBox(40, 265, 310, 280), 3),
                TableCell(3, 1, "", BoundingBox(250, 265, 300, 280), 0),
                TableCell(3, 2, "200.00", BoundingBox(380, 265, 460, 280), 1),
            ),
            (
                TableCell(4, 0, "Malformed short row", BoundingBox(40, 290, 180, 305), 3),
            ),
        ),
        column_alignment_ratio=0.75,
        has_ruling_lines=True,
    )
    t1 = _enrich_table_candidate(c1, page_number=1, provenance="NATIVE_PDF_TEXT")
    assert t1 is not None
    assert len(t1.header_rows) == 1
    assert t1.malformed_row_count == 1  # Never silently dropped!
    assert "Phase 2 onsite" in t1.data_rows[0].cells[0].text
    assert t1.data_rows[0].cells[0].row_span == 2
    assert t1.data_rows[1].cells[0].col_span >= 2
    assert t1.data_rows[1].cells[0].merged is True

    # Page 2 table with repeated header links as continuation of p1_t0.
    c2 = TableCandidate(
        table_id="p2_t0",
        page_number=2,
        kind=TableCandidateKind.EXTRACTED_TABLE,
        bbox=BoundingBox(40, 120, 500, 220),
        row_count=2,
        col_count=3,
        rows=(
            (
                TableCell(0, 0, "Description", BoundingBox(40, 120, 200, 135), 1),
                TableCell(0, 1, "Qty", BoundingBox(250, 120, 300, 135), 1),
                TableCell(0, 2, "Total", BoundingBox(380, 120, 480, 135), 1),
            ),
            (
                TableCell(1, 0, "Support", BoundingBox(40, 145, 160, 160), 1),
                TableCell(1, 1, "1", BoundingBox(250, 145, 290, 160), 1),
                TableCell(1, 2, "100.00", BoundingBox(380, 145, 460, 160), 1),
            ),
        ),
        column_alignment_ratio=1.0,
        has_ruling_lines=True,
    )
    t2 = _enrich_table_candidate(c2, page_number=2, provenance="NATIVE_PDF_TEXT")
    assert t2 is not None
    linked, links = link_multipage_tables({1: (t1,), 2: (t2,)})
    assert links == (("p1_t0", "p2_t0"),)
    assert linked[2][0].is_continuation is True
    assert linked[2][0].repeated_header is True
    assert linked[2][0].continued_from_table_id == "p1_t0"


def test_dex4_config_loader_and_table_like_rejected(tmp_path: Path) -> None:
    cfg_path = tmp_path / "dex4.json"
    cfg_path.write_text(
        json.dumps(
            {
                "min_classification_score": 3.5,
                "enable_ml_classifier": False,
                "custom_rules": [
                    {
                        "rule_id": "custom_rfq",
                        "category": "OTHER_BUSINESS_DOCUMENT",
                        "pattern": "\\bRFQ\\b",
                        "signal_type": "TITLE",
                        "weight": 4.0,
                        "is_strong": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    cfg = load_dex4_config(cfg_path)
    assert cfg.min_classification_score == 3.5
    assert len(cfg.custom_rules) == 1

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"unknown": 123}), encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_dex4_config(bad)

    tbl_like = TableCandidate(
        "t_like",
        1,
        TableCandidateKind.TABLE_LIKE_TEXT,
        BoundingBox(0, 0, 100, 100),
        2,
        2,
        (),
        0.35,
        False,
    )
    assert _enrich_table_candidate(tbl_like, page_number=1, provenance="NATIVE_PDF_TEXT") is None
