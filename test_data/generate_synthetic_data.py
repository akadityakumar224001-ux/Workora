"""Deterministic synthetic test-data generator for Workora comprehensive validation.

All records, vendors, invoices, and amounts are 100% synthetic.
Never place real customer data in this directory.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sys
import zipfile
from decimal import Decimal
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parents[1] / "workora-engine"
sys.path.insert(0, str(ENGINE_ROOT))
sys.path.insert(0, str(ENGINE_ROOT / "src"))

from tests.fixtures.doc_builders import build_pdf, build_png, build_tiff  # noqa: E402
from tests.fixtures.ooxml_builder import SheetSpec, build_workbook  # noqa: E402
from tests.fixtures.pdf_extraction_builders import (  # noqa: E402
    PdfPageSpec,
    build_rich_pdf,
    hline_cmd,
    text_cmd,
    vline_cmd,
)

OUT_ROOT = Path(__file__).resolve().parent


def _make_digital_invoice(
    *,
    doc_title: str = "TAX INVOICE",
    vendor: str = "SynthCloud Alpha Ltd",
    inv_no: str = "INV-2026-101",
    inv_date: str = "2026-01-15",
    due_date: str = "2026-02-14",
    currency: str = "GBP",
    lines: list[tuple[str, str, str, str]] | None = None,
    subtotal: str = "100.00",
    tax_label: str = "VAT @ 20%",
    tax_amount: str = "20.00",
    total: str | None = "120.00",
) -> bytes:
    items = lines or [("Managed Hosting", "1", "100.00", "100.00")]
    cmds = (
        text_cmd(50, 750, doc_title)
        + text_cmd(50, 725, f"Vendor: {vendor}")
        + text_cmd(50, 685, "Bill To: Workora Synthetic Client")
        + text_cmd(50, 645, f"Invoice No: {inv_no}")
        + text_cmd(50, 605, f"Invoice Date: {inv_date}")
        + text_cmd(50, 585, f"Due Date: {due_date}")
        + hline_cmd(40, 520, 540)
        + text_cmd(50, 500, "Description")
        + text_cmd(260, 500, "Qty")
        + text_cmd(330, 500, "Unit Price")
        + text_cmd(440, 500, "Total")
    )
    y = 478
    for desc, qty, price, line_tot in items:
        cmds += (
            text_cmd(50, y, desc)
            + text_cmd(260, y, qty)
            + text_cmd(330, y, price)
            + text_cmd(440, y, line_tot)
        )
        y -= 20
    cmds += (
        hline_cmd(40, y, 540)
        + vline_cmd(40, y, 520)
        + vline_cmd(250, y, 520)
        + vline_cmd(320, y, 520)
        + vline_cmd(430, y, 520)
        + vline_cmd(540, y, 520)
        + text_cmd(320, y - 30, f"Subtotal: {currency} {subtotal}")
        + text_cmd(320, y - 50, f"{tax_label}: {currency} {tax_amount}")
    )
    if total is not None:
        cmds += text_cmd(320, y - 72, f"Total: {currency} {total}")
    return build_rich_pdf([PdfPageSpec(cmds)])


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    csv_dir = OUT_ROOT / "csv"
    xls_dir = OUT_ROOT / "excel"
    json_dir = OUT_ROOT / "json"
    doc_dir = OUT_ROOT / "documents"
    exp_dir = OUT_ROOT / "expected"
    for d in (csv_dir, xls_dir, json_dir, doc_dir, exp_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 1. CSV datasets
    sales_valid = [
        {
            "txn_id": "000101",
            "posting_date": "2026-01-05",
            "region": "North",
            "product": "Starter",
            "qty": "2",
            "unit_price": "50.10",
            "amount": "100.20",
            "currency": "INR",
        },
        {
            "txn_id": "000102",
            "posting_date": "2026-01-12",
            "region": "South",
            "product": "Growth",
            "qty": "1",
            "unit_price": "200.55",
            "amount": "200.55",
            "currency": "INR",
        },
        {
            "txn_id": "000103",
            "posting_date": "2026-01-20",
            "region": "East",
            "product": "Starter",
            "qty": "3",
            "unit_price": "40.00",
            "amount": "120.00",
            "currency": "INR",
        },
        {
            "txn_id": "000104",
            "posting_date": "2026-02-03",
            "region": "North",
            "product": "Enterprise",
            "qty": "1",
            "unit_price": "500.75",
            "amount": "500.75",
            "currency": "INR",
        },
        {
            "txn_id": "000105",
            "posting_date": "2026-02-14",
            "region": "South",
            "product": "Growth",
            "qty": "2",
            "unit_price": "150.25",
            "amount": "300.50",
            "currency": "INR",
        },
        {
            "txn_id": "000106",
            "posting_date": "2026-02-22",
            "region": "West",
            "product": "Starter",
            "qty": "5",
            "unit_price": "20.10",
            "amount": "100.50",
            "currency": "INR",
        },
    ]
    sales_valid_path = csv_dir / "sales_valid_jan_feb.csv"
    with sales_valid_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(sales_valid[0].keys()))
        w.writeheader()
        w.writerows(sales_valid)

    sales_dirty = [
        {"txn_id": "000201", "posting_date": "2026-01-10", "region": "North", "amount": "100.00", "currency": "INR", "note": "clean"},
        {"txn_id": "000201", "posting_date": "2026-01-10", "region": "North", "amount": "100.00", "currency": "INR", "note": "exact duplicate"},
        {"txn_id": "000202", "posting_date": "2026-01-12", "region": "South", "amount": "250.00", "currency": "INR", "note": "credit original"},
        {"txn_id": "000202", "posting_date": "2026-01-12", "region": "South", "amount": "299.00", "currency": "INR", "note": "conflicting amount"},
        {"txn_id": "000203", "posting_date": "not-a-date", "region": "East", "amount": "50.00", "currency": "INR", "note": "invalid date"},
        {"txn_id": "", "posting_date": "2026-01-15", "region": "West", "amount": "10.00", "currency": "INR", "note": "missing id"},
        {"txn_id": "000204", "posting_date": "2026-01-18", "region": "North", "amount": "-25.50", "currency": "INR", "note": "=CMD|'/C calc'!A0"},
        {"txn_id": "000205", "posting_date": "2026-01-25", "region": "South", "amount": "abc", "currency": "INR", "note": "invalid amount"},
    ]
    sales_dirty_path = csv_dir / "sales_dirty_mixed.csv"
    with sales_dirty_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(sales_dirty[0].keys()))
        w.writeheader()
        w.writerows(sales_dirty)

    sales_bom_path = csv_dir / "sales_bom_semicolon.csv"
    sales_bom_path.write_text(
        "txn_id;date;region;amount;currency\n"
        "000301;01/02/2026;EU-North;100.25;EUR\n"
        "000302;02/03/2026;EU-South;200.75;EUR\n",
        encoding="utf-8-sig",
    )

    ops_rows = [
        {"ticket_id": "TK-001", "date": "2026-01-05", "team": "Billing", "sla_hours": "4.0", "resolved": "true", "cost": "25.00"},
        {"ticket_id": "TK-002", "date": "2026-01-06", "team": "Billing", "sla_hours": "8.0", "resolved": "true", "cost": "45.50"},
        {"ticket_id": "TK-003", "date": "2026-01-07", "team": "Ops", "sla_hours": "12.0", "resolved": "false", "cost": ""},
        {"ticket_id": "TK-004", "date": "2026-01-08", "team": "Ops", "sla_hours": "2.0", "resolved": "true", "cost": "15.25"},
    ]
    ops_path = csv_dir / "ops_metrics.csv"
    with ops_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(ops_rows[0].keys()))
        w.writeheader()
        w.writerows(ops_rows)

    # 2. Excel workbooks
    finance_xlsx = xls_dir / "finance_gl_multisheet.xlsx"
    build_workbook(
        finance_xlsx,
        [
            SheetSpec(
                name="GL_Entries",
                rows=[
                    ["Synthetic GL Export Q1 2026", "", "", "", ""],
                    ["entry_id", "posting_date", "account", "amount", "currency"],
                    ["GL-0001", "2026-01-05", "4000-REV", 500.00, "USD"],
                    ["GL-0002", "2026-01-10", "4000-REV", -50.25, "USD"],
                    ["GL-0003", "2026-01-12", "5000-COGS", 200.00, "USD"],
                    ["GL-0004", "2026-02-01", "4000-REV", 300.50, "USD"],
                ],
                merged_ranges=("A1:E1",),
                formulas={"D7": ("SUM(D3:D6)", None)},
            ),
            SheetSpec(
                name="Accounts",
                rows=[
                    ["account", "account_name", "category"],
                    ["4000-REV", "Product Revenue", "Revenue"],
                    ["5000-COGS", "Direct Hosting", "Expense"],
                ],
            ),
            SheetSpec(
                name="Internal_Notes",
                state="hidden",
                rows=[["note"], ["Synthetic hidden sheet - verify hidden detection"]],
            ),
        ],
    )

    corrupt_xlsx = xls_dir / "corrupt_workbook.xlsx"
    corrupt_xlsx.write_bytes(b"PK\x03\x04truncated-corrupt-xlsx-bytes")

    macro_xlsm = xls_dir / "macro_workbook.xlsm"
    build_workbook(
        macro_xlsm,
        [SheetSpec(name="Data", rows=[["id", "val"], ["1", 10]])],
        macro_enabled=True,
    )

    xxe_xlsx = xls_dir / "xxe_malicious.xlsx"
    with zipfile.ZipFile(xxe_xlsx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/></Types>',
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?><workbook><sheets>'
            '<sheet name="S1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0"?>'
            '<!DOCTYPE foo [<!ENTITY xxe "BOOM">]>'
            '<worksheet><sheetData><row r="1"><c r="A1"><v>&xxe;</v></c></row>'
            '</sheetData></worksheet>',
        )

    # 3. JSON / JSONL / fake Parquet
    fin_json_path = json_dir / "finance_events.json"
    fin_events = [
        {"event_id": "EV-01", "posting_date": "2026-01-05", "account": "4000-REV", "amount": "500.00", "currency": "USD"},
        {"event_id": "EV-02", "posting_date": "2026-01-10", "account": "4000-REV", "amount": "-50.25", "currency": "USD"},
        {"event_id": "EV-03", "posting_date": "2026-01-12", "account": "5000-COGS", "amount": "200.00", "currency": "USD"},
    ]
    fin_json_path.write_text(json.dumps(fin_events, indent=2), encoding="utf-8")

    sales_jsonl_path = json_dir / "sales_stream.jsonl"
    sales_jsonl_path.write_text(
        "\n".join(json.dumps(r) for r in sales_valid) + "\n",
        encoding="utf-8",
    )

    malformed_jsonl_path = json_dir / "malformed_mixed.jsonl"
    malformed_jsonl_path.write_text(
        '{"id":"1","amount":"10.00"}\n'
        '{broken json line\n'
        '{"id":"2","amount":NaN}\n'
        '{"id":"3","amount":"20.50"}\n',
        encoding="utf-8",
    )

    deep_json_path = json_dir / "deep_nested.json"
    deep_obj: dict[str, object] = {"leaf": "ok"}
    for _ in range(40):
        deep_obj = {"nested": deep_obj}
    deep_json_path.write_text(json.dumps(deep_obj), encoding="utf-8")

    fake_parquet_path = json_dir / "fake_parquet.parquet"
    fake_parquet_path.write_bytes(b"PAR1\x00\x00\x00\x00syntheticPAR1")

    # 4. Documents (digital PDFs, security-test PDFs, synthetic scanned image samples)
    (doc_dir / "invoice_clean_gbp.pdf").write_bytes(
        _make_digital_invoice(
            doc_title="TAX INVOICE",
            vendor="SynthCloud Alpha Ltd",
            inv_no="INV-2026-101",
            inv_date="2026-01-15",
            due_date="2026-02-14",
            currency="GBP",
            lines=[
                ("Managed Hosting", "1", "100.00", "100.00"),
                ("Data Backup", "2", "25.00", "50.00"),
            ],
            subtotal="150.00",
            tax_amount="30.00",
            total="180.00",
        )
    )
    (doc_dir / "credit_note_gbp.pdf").write_bytes(
        _make_digital_invoice(
            doc_title="CREDIT NOTE",
            vendor="SynthCloud Alpha Ltd",
            inv_no="CN-2026-010",
            inv_date="2026-01-20",
            due_date="2026-01-20",
            currency="GBP",
            lines=[("Service Credit", "1", "-50.00", "-50.00")],
            subtotal="-50.00",
            tax_amount="-10.00",
            total="-60.00",
        )
    )
    (doc_dir / "debit_note_gbp.pdf").write_bytes(
        _make_digital_invoice(
            doc_title="DEBIT NOTE",
            vendor="SynthCloud Beta PLC",
            inv_no="DN-2026-004",
            inv_date="2026-01-22",
            due_date="2026-02-21",
            currency="GBP",
            lines=[("Overage Fee", "1", "30.00", "30.00")],
            subtotal="30.00",
            tax_amount="6.00",
            total="36.00",
        )
    )
    (doc_dir / "invoice_eur.pdf").write_bytes(
        _make_digital_invoice(
            doc_title="TAX INVOICE",
            vendor="EuroSynth GmbH",
            inv_no="EUR-2026-201",
            inv_date="2026-01-18",
            due_date="2026-02-17",
            currency="EUR",
            lines=[("Analytics License", "1", "200.00", "200.00")],
            subtotal="200.00",
            tax_label="VAT @ 19%",
            tax_amount="38.00",
            total="238.00",
        )
    )
    (doc_dir / "invoice_missing_total.pdf").write_bytes(
        _make_digital_invoice(
            doc_title="TAX INVOICE",
            vendor="Incomplete Vendor Co",
            inv_no="INC-2026-301",
            inv_date="2026-01-25",
            due_date="2026-02-24",
            currency="GBP",
            lines=[("Consulting", "1", "80.00", "80.00")],
            subtotal="80.00",
            tax_amount="16.00",
            total=None,
        )
    )
    (doc_dir / "invoice_corrupt.pdf").write_bytes(b"%PDF-1.4\ntruncated-garbage-no-eof")
    (doc_dir / "invoice_active_js.pdf").write_bytes(
        build_pdf(num_pages=1, active_token="/OpenAction << /S /JavaScript /JS (app.alert(1)) >>")
    )
    (doc_dir / "invoice_encrypted.pdf").write_bytes(build_pdf(num_pages=1, encrypted=True))
    (doc_dir / "scanned_invoice_sample.png").write_bytes(build_png(width=64, height=64))
    (doc_dir / "scanned_invoice_multipage.tiff").write_bytes(
        build_tiff(frames=[(64, 64), (64, 64)], compression=1)
    )
    (doc_dir / "scanned_invoice_pdf_no_text.pdf").write_bytes(
        build_rich_pdf([PdfPageSpec(b"")])
    )
    (doc_dir / "fake_invoice.jpg").write_bytes(b"MZ\x90\x00not-a-real-jpeg-executable")

    # 5. Independently calculated ground truth
    jan_total = sum((Decimal(r["amount"]) for r in sales_valid if r["posting_date"].startswith("2026-01")), Decimal("0"))
    feb_total = sum((Decimal(r["amount"]) for r in sales_valid if r["posting_date"].startswith("2026-02")), Decimal("0"))
    by_region: dict[str, Decimal] = {}
    for r in sales_valid:
        by_region[r["region"]] = by_region.get(r["region"], Decimal("0")) + Decimal(r["amount"])

    ground_truth = {
        "description": "Independently calculated exact Decimal ground truth for Workora synthetic test data",
        "sales_valid_jan_feb": {
            "sha256": _sha256(sales_valid_path),
            "row_count": len(sales_valid),
            "currency": "INR",
            "jan_2026_total": str(jan_total),
            "feb_2026_total": str(feb_total),
            "overall_total": str(jan_total + feb_total),
            "feb_minus_jan": str(feb_total - jan_total),
            "by_region": {k: str(v) for k, v in sorted(by_region.items())},
        },
        "sales_dirty_mixed": {
            "sha256": _sha256(sales_dirty_path),
            "row_count": len(sales_dirty),
            "exact_duplicate_extra_rows": 1,
            "conflicting_key_groups": 1,
            "missing_id_rows": 1,
            "invalid_date_rows": 1,
            "invalid_amount_rows": 1,
            "formula_injection_rows": 1,
        },
        "finance_gl_multisheet": {
            "sha256": _sha256(finance_xlsx),
            "visible_sheets": ["GL_Entries", "Accounts"],
            "hidden_sheets": ["Internal_Notes"],
            "rev_jan_2026_usd": "449.75",
            "cogs_jan_2026_usd": "200.00",
            "gross_profit_jan_2026_usd": "249.75",
            "rev_feb_2026_usd": "300.50",
            "net_gl_sum_all_rows_usd": "950.25",
        },
        "ops_metrics": {
            "sha256": _sha256(ops_path),
            "row_count": 4,
            "resolved_true_count": 3,
            "resolved_false_count": 1,
            "missing_cost_count": 1,
            "total_present_cost": "85.75",
        },
        "documents": {
            "invoice_clean_gbp": {"doc_type": "INVOICE", "currency": "GBP", "subtotal": "150.00", "tax": "30.00", "total": "180.00"},
            "credit_note_gbp": {"doc_type": "CREDIT_NOTE", "currency": "GBP", "subtotal": "-50.00", "tax": "-10.00", "total": "-60.00"},
            "debit_note_gbp": {"doc_type": "DEBIT_NOTE", "currency": "GBP", "subtotal": "30.00", "tax": "6.00", "total": "36.00"},
            "invoice_eur": {"doc_type": "INVOICE", "currency": "EUR", "subtotal": "200.00", "tax": "38.00", "total": "238.00"},
            "gbp_net_across_3_valid_docs": "156.00",
            "invoice_missing_total": {"doc_type": "INVOICE", "expected_review": True},
        },
    }
    (exp_dir / "ground_truth.json").write_text(json.dumps(ground_truth, indent=2), encoding="utf-8")
    print(f"Generated synthetic test data under {OUT_ROOT}")


if __name__ == "__main__":
    main()
