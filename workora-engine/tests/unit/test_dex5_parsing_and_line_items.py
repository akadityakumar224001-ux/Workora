"""Unit tests for DEX-5 Decimal/date/currency parsing, line items, templates, and masking."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ProcessingError
from workora_engine.services.document_extraction import (
    BoundingBox,
    ClassificationResult,
    ClassificationStatus,
    DerivedDocument,
    Dex5Config,
    DocumentCategory,
    FieldStatus,
    LayoutStatus,
    StructuredTable,
    StructuredTableCell,
    StructuredTableRow,
    VendorTemplate,
    load_dex5_config,
)
from workora_engine.services.document_extraction.dex5_line_items import extract_line_items
from workora_engine.services.document_extraction.dex5_parsing import (
    parse_safe_date,
    parse_safe_decimal,
)


def test_date_and_decimal_safety_refuse_ambiguity() -> None:
    # Unambiguous dates
    assert parse_safe_date("2026-03-14")[:2] == (date(2026, 3, 14), FieldStatus.EXTRACTED)
    assert parse_safe_date("15 Jan 2026")[:2] == (date(2026, 1, 15), FieldStatus.EXTRACTED)
    assert parse_safe_date("January 15, 2026")[:2] == (date(2026, 1, 15), FieldStatus.EXTRACTED)
    assert parse_safe_date("25/03/2026")[:2] == (date(2026, 3, 25), FieldStatus.EXTRACTED)

    # Ambiguous numeric date -> AMBIGUOUS unless explicit date_order configured!
    ambig_d, ambig_st, _ = parse_safe_date("03/04/2026")
    assert ambig_d is None
    assert ambig_st is FieldStatus.AMBIGUOUS
    assert parse_safe_date("03/04/2026", date_order="DMY")[0] == date(2026, 4, 3)
    assert parse_safe_date("03/04/2026", date_order="MDY")[0] == date(2026, 3, 4)

    # Exact Decimal, parenthesised negatives, European format, trailing minus/CR.
    assert parse_safe_decimal("€1.234,56")[:2] == (Decimal("1234.56"), "EUR")
    assert parse_safe_decimal("(250.75)")[:2] == (Decimal("-250.75"), None)
    assert parse_safe_decimal("100.25-")[:2] == (Decimal("-100.25"), None)
    assert parse_safe_decimal("GBP 99.995")[:2] == (Decimal("99.995"), "GBP")  # No silent round!
    # Ambiguous "1,234" refused without locale!
    val_ambig, _c, st_ambig, _r = parse_safe_decimal("1,234")
    assert val_ambig is None
    assert st_ambig is FieldStatus.AMBIGUOUS
    assert parse_safe_decimal("1,234", number_locale="DOT_DECIMAL")[0] == Decimal("1234")
    assert parse_safe_decimal("1,234", number_locale="COMMA_DECIMAL")[0] == Decimal("1.234")


def test_line_items_custom_order_missing_cols_multipage_dedup_and_malformed() -> None:
    def _tbl(tid: str, page: int, headers: list[str], rows: list[list[str]], *, cont: bool = False, prev: str | None = None) -> StructuredTable:  # noqa: E501
        hdr_row = StructuredTableRow(
            0,
            page,
            True,
            False,
            tuple(
                StructuredTableCell(
                    f"{tid}_h{i}", 0, i, 1, 1, h, BoundingBox(i * 100, 100, i * 100 + 80, 115),
                    page, True, "NATIVE_PDF_TEXT"
                )
                for i, h in enumerate(headers)
            ),
            BoundingBox(0, 100, 400, 115),
        )
        data_rows = []
        for r_i, vals in enumerate(rows, start=1):
            is_malf = len(vals) != len(headers)
            data_rows.append(
                StructuredTableRow(
                    r_i,
                    page,
                    False,
                    is_malf,
                    tuple(
                        StructuredTableCell(
                            f"{tid}_r{r_i}_c{c_i}", r_i, c_i, 1, 1, v,
                            BoundingBox(c_i * 100, 120 + r_i * 18, c_i * 100 + 80, 134 + r_i * 18),
                            page, False, "NATIVE_PDF_TEXT"
                        )
                        for c_i, v in enumerate(vals)
                    ),
                    BoundingBox(0, 120 + r_i * 18, 400, 134 + r_i * 18),
                )
            )
        return StructuredTable(
            table_id=tid,
            page_number=page,
            bbox=BoundingBox(0, 100, 400, 260),
            col_count=len(headers),
            header_rows=(hdr_row,),
            data_rows=tuple(data_rows),
            malformed_row_count=sum(1 for r in data_rows if r.is_malformed),
            has_ruling_lines=True,
            is_continuation=cont,
            continued_from_table_id=prev,
            continued_from_page=page - 1 if cont else None,
            repeated_header=cont,
            provenance="NATIVE_PDF_TEXT",
            uncertain=False,
            column_alignment_ratio=1.0,
        )

    # Reordered columns + missing unit price + negative discount row + malformed row.
    t1 = _tbl(
        "p1_t0",
        1,
        ["Line Total", "Particulars", "Qty", "Disc %"],
        [
            ["-20.00", "Promo Rebate", "1", "0%"],
            ["150.50", "Widget Alpha\nColor Blue", "3", "5%"],
            ["Malformed Only One Cell"],
        ],
    )
    # Continuation page repeats header row inside data_rows (must NOT duplicate line items!).
    t2 = _tbl(
        "p2_t0",
        2,
        ["Line Total", "Particulars", "Qty", "Disc %"],
        [
            ["Line Total", "Particulars", "Qty", "Disc %"],
            ["75.25", "Support Pack", "1", "0%"],
            ["Subtotal", "205.75", "", ""],
        ],
        cont=True,
        prev="p1_t0",
    )
    derived = DerivedDocument(
        derived_document_id="ddoc_" + "a" * 32,
        source_file_id="file_" + "b" * 32,
        source_document_id="doc_" + "c" * 32,
        source_sha256="d" * 64,
        page_numbers=(1, 2),
        classification=ClassificationResult(
            DocumentCategory.INVOICE, ClassificationStatus.CLASSIFIED, "rule", "1.0", "1.0", (), {}
        ),
        layout_status=LayoutStatus.ANALYSED,
        tables=(t1, t2),
        table_continuations=(("p1_t0", "p2_t0"),),
        is_attachment_candidate=False,
        review_required=False,
        lineage_reason="test",
    )
    items, _warns = extract_line_items(
        derived, doc_currency="EUR", config=Dex5Config(), template=None
    )
    # 3 from p1 + 1 real from p2 (repeated header and Subtotal summary row excluded).
    assert len(items) == 4
    real = [li for li in items if li.description in {"Promo Rebate", "Widget Alpha\nColor Blue", "Support Pack"}]  # noqa: E501
    assert len(real) == 3
    assert real[0].line_total == Decimal("-20.00")
    assert real[1].quantity == Decimal("3")
    assert real[1].unit_price is None  # Never invented!
    assert real[1].discount_rate == Decimal("5")
    assert real[2].source_page == 2
    assert any(li.review_required for li in items)  # Malformed row retained & flagged!


def test_dex5_config_loader_and_vendor_template_validation(tmp_path: Path) -> None:
    cfg_path = tmp_path / "dex5.json"
    cfg_path.write_text(
        json.dumps(
            {
                "date_order": "DMY",
                "number_locale": "COMMA_DECIMAL",
                "vendor_templates": [
                    {
                        "template_id": "tpl_acme",
                        "vendor_match_pattern": "ACME GMBH",
                        "default_currency": "EUR",
                        "column_aliases": {"description": ["leistung"]},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = load_dex5_config(cfg_path)
    assert loaded.date_order == "DMY"
    assert loaded.vendor_templates[0].template_id == "tpl_acme"

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"bogus": 1}), encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_dex5_config(bad)

    with pytest.raises(ProcessingError):
        VendorTemplate(template_id="", vendor_match_pattern="X")
