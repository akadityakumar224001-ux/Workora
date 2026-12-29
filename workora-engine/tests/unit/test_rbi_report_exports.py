"""Unit tests for RBI-8 XLSX, CSV, streaming CSV, PDF renderers & output validators."""

from __future__ import annotations

import csv
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.services.reporting import (
    ReleaseEligibility,
    ReportColumnSpec,
    ReportContent,
    ReportDeliveryStatus,
    ReportExportConfig,
    ReportKpiItem,
    ReportMetadata,
    ReportMethodology,
    ReportSection,
    ReportTable,
    SectionType,
    render_report_csvs,
    render_report_pdf,
    render_report_xlsx,
    validate_csv_file,
    validate_pdf_file,
    validate_xlsx_file,
    write_streaming_csv,
)


def _sample_content(*, detail_rows: int = 3) -> ReportContent:
    rows = tuple(
        {
            "inv_id": f"000{i}",  # leading zeros must be preserved!
            "note": "=CMD|' /C calc'!A0" if i == 1 else f"Long text entry number {i} " * 4,
            "amount": f"{i}.123456" if i % 2 else f"-{i}.50",
        }
        for i in range(1, detail_rows + 1)
    )
    tbl = ReportTable(
        table_id="lines",
        title="Bad/Sheet:Name*With?Chars[And]OverThirtyOneChars",
        columns=(
            ReportColumnSpec("inv_id", "IDENTIFIER", False),
            ReportColumnSpec("note", "TEXT", False),
            ReportColumnSpec("amount", "DECIMAL", True),
        ),
        rows=rows,
        dataset_kind="detail",
    )
    return ReportContent(
        metadata=ReportMetadata(
            report_id="rrep_" + "a" * 32,
            report_version=1,
            title="Finance & Profitability Report",
            subtitle="Acme Corp | 2026-01",
            customer_ref="acme",
            reporting_period="2026-01",
            generated_at="2026-12-27T00:00:00+00:00",
            template_id="rbi_finance_profitability",
            template_name="Finance & Profitability Dashboard",
            template_version="1.0.0",
            data_freshness="2026-12-27",
            delivery_status=ReportDeliveryStatus.APPROVED,
            reconciliation_status="RECONCILED",
            release_eligibility=ReleaseEligibility.ELIGIBLE,
        ),
        executive_findings=("Verified total revenue matches control total.",),
        kpis=(
            ReportKpiItem(
                metric_name="net_revenue",
                display_name="Net Revenue",
                metric_id="rmet_" + "b" * 32,
                metric_version="1.0.0",
                raw_value=Decimal("123456.7890"),
                formatted_value="123456.79",
                currency_or_unit="INR",
                reporting_period="2026-01",
                comparison_period="2025-12",
                variance_value="1000.00",
                quality_status="COMPLETED",
                lineage_ref="rmet@1.0.0",
            ),
        ),
        sections=(
            ReportSection(
                section_id="fin",
                section_type=SectionType.FINANCIAL_SUMMARY,
                title="Financial Detail",
                tables=(tbl,),
            ),
        ),
        quality_rows=({"metric": "overall_quality_score", "value": "100.00", "note": "mean"},),
        exception_rows=(),
        reconciliation_rows=({"reconciliation_id": "rrec_1", "outcome": "RECONCILED"},),
        methodology=ReportMethodology(
            metric_definitions=("net_revenue@1.0.0",),
            filters=("status=POSTED",),
            reporting_period="2026-01",
            currency_rules=("INR",),
            rounding_rules=("HALF_UP",),
            source_datasets=("gl_jan",),
            known_limitations=("Synthetic test fixture.",),
        ),
        lineage={"template_id": "rbi_finance_profitability", "version": "1.0.0"},
    )


def test_xlsx_precision_formula_escape_sheet_sanitization_and_split(tmp_path: Path) -> None:
    content = _sample_content(detail_rows=5)
    cfg = ReportExportConfig(xlsx_max_rows_per_sheet=4)  # forces sheet split!
    out = tmp_path / "report.xlsx"
    written, sheet_names = render_report_xlsx(out, "report.xlsx", content, config=cfg)
    assert written.size_bytes > 0
    assert validate_xlsx_file(out).startswith("Validated ")
    assert all(len(n) <= 31 for n in sheet_names)
    with zipfile.ZipFile(out, "r") as zf:
        all_sheet_xml = "\n".join(
            zf.read(name).decode("utf-8")
            for name in zf.namelist()
            if name.startswith("xl/worksheets/sheet")
        )
        assert "<v>1.123456</v>" in all_sheet_xml  # exact Decimal preserved!
        assert "<v>-2.50</v>" in all_sheet_xml  # negative preserved!
        assert "0001" in all_sheet_xml  # leading zeros preserved!
        assert "'=CMD" in all_sheet_xml  # formula injection neutralised!


def test_csv_separate_datasets_formula_escape_and_streaming(tmp_path: Path) -> None:
    content = _sample_content(detail_rows=3)
    cfg = ReportExportConfig(csv_delimiter=";", csv_null_representation="NULL")
    files = render_report_csvs(tmp_path / "csv", content, config=cfg)
    names = {f.relative_name for f in files}
    assert {"kpi_summary.csv", "detail_lines.csv", "reconciliation.csv"}.issubset(names)
    detail_path = tmp_path / "csv" / "detail_lines.csv"
    assert validate_csv_file(detail_path, expected_row_count=3, delimiter=";").startswith(
        "Validated "
    )
    with detail_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh, delimiter=";"))
        assert rows[1][0] == "0001"
        assert rows[1][1].startswith("'=CMD")
        assert rows[1][2] == "1.123456"

    # Streaming iterator CSV preserves nulls and handles empty/iterators cleanly.
    s_out = tmp_path / "stream.csv"
    sz, sha, cnt = write_streaming_csv(
        s_out,
        ("id", "amt"),
        ({"id": "001", "amt": None}, {"id": "002", "amt": "99.9950"}),
        numeric_columns=frozenset({"amt"}),
        config=cfg,
    )
    assert sz > 0 and len(sha) == 64 and cnt == 2
    assert "NULL" in s_out.read_text(encoding="utf-8")


def test_pdf_pagination_headers_footers_truncation_and_validation(tmp_path: Path) -> None:
    content = _sample_content(detail_rows=65)
    cfg = ReportExportConfig(pdf_max_detail_rows_per_table=40)
    out = tmp_path / "report.pdf"
    sz, pages = render_report_pdf(out, content, config=cfg)
    assert sz > 0 and pages >= 2
    note = validate_pdf_file(
        out, required_text_markers=("Report Metadata", "KPI Summary", "Methodology")
    )
    assert "PDF 1.4" in note
    raw = out.read_bytes()
    assert b"Showing 40 of 65 rows" in raw
    assert b"Page 1 of " in raw

    # Corrupt PDF rejected!
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    with pytest.raises(ProcessingError) as exc_bad:
        validate_pdf_file(bad)
    assert exc_bad.value.code is ErrorCode.OUTPUT_VALIDATION_ERROR
