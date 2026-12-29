"""Pure-stdlib PDF 1.4 renderer for RBI-8 (no external deps, zero chart rendering).

Produces clean multi-page business reports with Type1 Helvetica/Helvetica-Bold fonts,
wrapped text, table pagination with repeated headers, headers/footers, Page X of Y,
exact xref byte offsets, and explicit summarization notices for large datasets.
"""

from __future__ import annotations

import os
import tempfile
import textwrap
from pathlib import Path

from workora_engine.core.exceptions import ErrorCode, InfrastructureError
from workora_engine.services.reporting.report_models import ReportContent, ReportExportConfig

_PAGE_W = 612  # US Letter pt
_PAGE_H = 792
_MARGIN_L = 44
_MARGIN_R = 44
_MARGIN_TOP = 54
_MARGIN_BOT = 52
_USABLE_W = _PAGE_W - _MARGIN_L - _MARGIN_R


def _pdf_escape(text: str) -> str:
    safe = text.encode("ascii", errors="replace").decode("ascii")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _wrap(text: str, max_chars: int) -> list[str]:
    if not text:
        return [""]
    lines: list[str] = []
    for raw_line in text.splitlines() or [""]:
        wrapped = textwrap.wrap(
            raw_line, width=max(12, max_chars), break_long_words=True, break_on_hyphens=True
        )
        lines.extend(wrapped or [""])
    return lines


class _PdfBuilder:
    def __init__(self, header_text: str, footer_prefix: str) -> None:
        self._header = header_text
        self._footer = footer_prefix
        self._pages: list[list[str]] = []
        self._cur: list[str] = []
        self._y = _PAGE_H - _MARGIN_TOP
        self._new_page()

    def _new_page(self) -> None:
        if self._cur:
            self._pages.append(self._cur)
        self._cur = []
        self._y = _PAGE_H - _MARGIN_TOP
        # Top subtle running header line.
        self._text(
            _MARGIN_L,
            _PAGE_H - 30,
            self._header,
            font="F1",
            size=8,
            gray=0.45,
        )
        self._cur.append(
            f"0.80 G 0.5 w {_MARGIN_L} {_PAGE_H - 36} m {_PAGE_W - _MARGIN_R} {_PAGE_H - 36} l S"
        )

    def _ensure_space(self, needed_pt: float) -> bool:
        if self._y - needed_pt < _MARGIN_BOT:
            self._new_page()
            return True
        return False

    def _text(
        self,
        x: float,
        y: float,
        text: str,
        *,
        font: str = "F1",
        size: int = 9,
        gray: float = 0.0,
    ) -> None:
        esc = _pdf_escape(text)
        self._cur.append(
            f"BT {gray:.2f} g /{font} {size} Tf 1 0 0 1 {x:.1f} {y:.1f} Tm ({esc}) Tj ET"
        )

    def add_banner(self, title: str, subtitle: str) -> None:
        self._ensure_space(68)
        self._cur.append(
            f"0.12 0.22 0.36 rg {_MARGIN_L} {self._y - 46:.1f} {_USABLE_W} 50 re f"
        )
        self._cur.append("1.00 g")
        self._cur.append(
            f"BT /F2 16 Tf 1 0 0 1 {_MARGIN_L + 12:.1f} {self._y - 20:.1f} Tm "
            f"({_pdf_escape(title[:70])}) Tj ET"
        )
        self._cur.append(
            f"BT /F1 9 Tf 1 0 0 1 {_MARGIN_L + 12:.1f} {self._y - 36:.1f} Tm "
            f"({_pdf_escape(subtitle[:100])}) Tj ET"
        )
        self._cur.append("0.00 g")
        self._y -= 62

    def add_heading(self, text: str) -> None:
        self._ensure_space(28)
        self._y -= 6
        self._text(_MARGIN_L, self._y, text, font="F2", size=12, gray=0.10)
        self._cur.append(
            f"0.18 0.36 0.58 RG 0.8 w {_MARGIN_L} {self._y - 4:.1f} m "
            f"{_PAGE_W - _MARGIN_R} {self._y - 4:.1f} l S"
        )
        self._y -= 18

    def add_paragraph(self, text: str, *, size: int = 9, bold: bool = False) -> None:
        max_chars = int(_USABLE_W / (size * 0.54))
        for line in _wrap(text, max_chars):
            self._ensure_space(size + 5)
            self._text(_MARGIN_L, self._y, line, font="F2" if bold else "F1", size=size)
            self._y -= size + 4

    def add_kv_pairs(self, pairs: list[tuple[str, str]]) -> None:
        for k, v in pairs:
            self._ensure_space(14)
            self._text(_MARGIN_L, self._y, f"{k}:", font="F2", size=9, gray=0.15)
            wrapped = _wrap(v, 72)
            for idx, ln in enumerate(wrapped):
                if idx > 0:
                    self._ensure_space(12)
                self._text(_MARGIN_L + 145, self._y, ln, font="F1", size=9, gray=0.05)
                self._y -= 12

    def add_table(
        self,
        headers: list[str],
        rows: list[list[str]],
        *,
        max_rows: int,
    ) -> None:
        if not headers:
            return
        n_cols = len(headers)
        col_w = _USABLE_W / n_cols
        chars_per_col = max(8, int(col_w / 4.9))
        row_h = 13

        def _draw_header() -> None:
            self._cur.append(
                f"0.90 0.93 0.96 rg {_MARGIN_L} {self._y - row_h + 2:.1f} "
                f"{_USABLE_W:.1f} {row_h + 2:.1f} re f 0.00 g"
            )
            for ci, h in enumerate(headers):
                txt = h[:chars_per_col]
                self._text(_MARGIN_L + ci * col_w + 3, self._y - 8, txt, font="F2", size=8)
            self._y -= row_h + 4

        self._ensure_space(34)
        _draw_header()

        shown_rows = rows[:max_rows]
        for r_idx, row in enumerate(shown_rows):
            wrapped_cols = [
                _wrap(row[ci] if ci < len(row) else "", chars_per_col)
                for ci in range(n_cols)
            ]
            max_lines = max(len(c) for c in wrapped_cols)
            needed = max_lines * 10 + 4
            if self._ensure_space(needed):
                _draw_header()
            if r_idx % 2 == 1:
                self._cur.append(
                    f"0.97 0.98 0.99 rg {_MARGIN_L} {self._y - needed + 3:.1f} "
                    f"{_USABLE_W:.1f} {needed:.1f} re f 0.00 g"
                )
            for line_i in range(max_lines):
                y_line = self._y - 8 - line_i * 10
                for ci in range(n_cols):
                    cell_txt = wrapped_cols[ci][line_i] if line_i < len(wrapped_cols[ci]) else ""
                    if cell_txt:
                        self._text(
                            _MARGIN_L + ci * col_w + 3, y_line, cell_txt, font="F1", size=8
                        )
            self._y -= needed

        if len(rows) > max_rows:
            self.add_paragraph(
                f"Note: Showing {max_rows} of {len(rows)} rows in PDF summary. "
                "Full dataset is provided via CSV/XLSX export.",
                size=8,
            )
        self._y -= 6

    def build_bytes(self) -> bytes:
        if self._cur:
            self._pages.append(self._cur)
            self._cur = []
        total_pages = len(self._pages)

        # Build objects: 1=Catalog, 2=Pages, 3=Helvetica, 4=Helvetica-Bold, then (Page, Content)*
        objs: list[bytes] = []

        def _add(data: bytes) -> int:
            objs.append(data)
            return len(objs)

        _add(b"")  # placeholder 1: Catalog
        _add(b"")  # placeholder 2: Pages
        f1_id = _add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
        f2_id = _add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")

        page_ids: list[int] = []
        for idx, cmds in enumerate(self._pages, start=1):
            footer_cmds = list(cmds)
            footer_cmds.append(
                f"0.80 G 0.5 w {_MARGIN_L} 38 m {_PAGE_W - _MARGIN_R} 38 l S"
            )
            f_left = _pdf_escape(self._footer)
            f_right = _pdf_escape(f"Page {idx} of {total_pages}")
            footer_cmds.append(
                f"BT 0.45 g /F1 8 Tf 1 0 0 1 {_MARGIN_L} 26 Tm ({f_left}) Tj ET"
            )
            footer_cmds.append(
                f"BT 0.45 g /F1 8 Tf 1 0 0 1 {_PAGE_W - _MARGIN_R - 60} 26 Tm ({f_right}) Tj ET"
            )
            stream = "\n".join(footer_cmds).encode("ascii", errors="replace")
            c_id = _add(
                f"<< /Length {len(stream)} >>\nstream\n".encode("ascii")
                + stream
                + b"\nendstream"
            )
            p_id = _add(
                (
                    f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_PAGE_W} {_PAGE_H}] "
                    f"/Resources << /Font << /F1 {f1_id} 0 R /F2 {f2_id} 0 R >> >> "
                    f"/Contents {c_id} 0 R >>"
                ).encode("ascii")
            )
            page_ids.append(p_id)

        kids = " ".join(f"{pid} 0 R" for pid in page_ids)
        objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
        objs[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")

        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = [0]
        for obj_num, body in enumerate(objs, start=1):
            offsets.append(len(out))
            out.extend(f"{obj_num} 0 obj\n".encode("ascii"))
            out.extend(body)
            out.extend(b"\nendobj\n")
        xref_pos = len(out)
        out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
        out.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        out.extend(
            (
                f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
                f"startxref\n{xref_pos}\n%%EOF\n"
            ).encode("ascii")
        )
        return bytes(out)


def render_report_pdf(
    target: Path,
    content: ReportContent,
    *,
    config: ReportExportConfig,
) -> tuple[int, int]:
    """Render ReportContent into a validated PDF 1.4 file; returns (size_bytes, page_count)."""
    md = content.metadata
    pdf = _PdfBuilder(
        header_text=f"WORKORA  |  {md.title[:50]}  |  {md.reporting_period}",
        footer_prefix=f"Template: {md.template_id}@{md.template_version}  |  "
        f"Status: {md.delivery_status.value}",
    )
    pdf.add_banner(md.title, md.subtitle)
    pdf.add_heading("Report Metadata")
    pdf.add_kv_pairs(
        [
            ("Report ID", md.report_id),
            ("Report Version", str(md.report_version)),
            ("Customer Reference", md.customer_ref),
            ("Template", f"{md.template_name} ({md.template_id} v{md.template_version})"),
            ("Reporting Period", md.reporting_period),
            ("Generated At", md.generated_at),
            ("Delivery Status", md.delivery_status.value),
            ("Reconciliation Status", md.reconciliation_status),
            ("Release Eligibility", md.release_eligibility.value),
            ("Data Freshness", md.data_freshness),
        ]
    )

    if md.warnings:
        pdf.add_heading("Warnings")
        for w in md.warnings:
            pdf.add_paragraph(f"- {w}", size=9)

    pdf.add_heading("Executive Summary")
    if content.executive_findings:
        for line in content.executive_findings:
            pdf.add_paragraph(f"- {line}", size=9)
    else:
        pdf.add_paragraph("No approved executive findings supplied.", size=9)

    if content.kpis:
        pdf.add_heading("KPI Summary")
        kpi_rows = [
            [
                k.display_name,
                k.formatted_value,
                k.currency_or_unit,
                k.reporting_period,
                k.variance_value,
                k.quality_status,
            ]
            for k in content.kpis
        ]
        pdf.add_table(
            ["Metric", "Value", "Unit/Cur", "Period", "Variance", "Status"],
            kpi_rows,
            max_rows=config.pdf_max_detail_rows_per_table,
        )

    for sec in content.sections:
        pdf.add_heading(sec.title)
        for line in sec.summary_lines:
            pdf.add_paragraph(line, size=9)
        for tbl in sec.tables:
            pdf.add_paragraph(tbl.title, size=9, bold=True)
            t_rows = [[r.get(c, "") for c in tbl.column_names] for r in tbl.rows]
            pdf.add_table(
                list(tbl.column_names),
                t_rows,
                max_rows=config.pdf_max_detail_rows_per_table,
            )
        for note in sec.notes:
            pdf.add_paragraph(f"Note: {note}", size=8)

    if content.quality_rows:
        pdf.add_heading("Data Quality Summary")
        q_cols = list(content.quality_rows[0].keys())
        pdf.add_table(
            q_cols,
            [[r.get(c, "") for c in q_cols] for r in content.quality_rows],
            max_rows=config.pdf_max_detail_rows_per_table,
        )

    if content.exception_rows:
        pdf.add_heading("Exceptions Requiring Attention")
        e_cols = list(content.exception_rows[0].keys())
        pdf.add_table(
            e_cols,
            [[r.get(c, "") for c in e_cols] for r in content.exception_rows],
            max_rows=config.pdf_max_detail_rows_per_table,
        )

    pdf.add_heading("Methodology and Assumptions")
    meth = content.methodology
    pdf.add_kv_pairs(
        [
            ("Reporting Period", meth.reporting_period),
            ("Metric Definitions", "; ".join(meth.metric_definitions) or "None"),
            ("Filters", "; ".join(meth.filters) or "None"),
            ("Currency Rules", "; ".join(meth.currency_rules) or "None"),
            ("Rounding Rules", "; ".join(meth.rounding_rules) or "None"),
            ("Source Datasets", "; ".join(meth.source_datasets) or "None"),
            ("Known Limitations", "; ".join(meth.known_limitations) or "None"),
        ]
    )

    payload = pdf.build_bytes()
    page_count = len(pdf._pages)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".rbipdf_", delete=False
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise InfrastructureError(
            f"Failed writing PDF report: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    return len(payload), page_count
