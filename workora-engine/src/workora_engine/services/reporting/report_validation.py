"""Independent post-render output validators for XLSX, CSV & PDF deliverables (RBI-8)."""

from __future__ import annotations

import csv
import html
import re
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError

_SHEET_NAME_RE: Final[re.Pattern[str]] = re.compile(r'<sheet\b[^>]*\bname="([^"]+)"')


def validate_xlsx_file(
    path: Path,
    *,
    expected_sheet_names: Sequence[str] = (),
) -> str:
    """Independently reopen and validate generated OOXML .xlsx workbook (no XML parser risk)."""
    if not path.exists() or path.stat().st_size == 0:
        raise ProcessingError(
            "Generated XLSX file is missing or empty.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    try:
        with zipfile.ZipFile(path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ProcessingError(
                    f"Corrupt ZIP entry in XLSX: {bad}.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
            sheet_names = [html.unescape(m) for m in _SHEET_NAME_RE.findall(wb_xml)]
            if not sheet_names:
                raise ProcessingError(
                    "XLSX workbook contains zero worksheets.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            for exp in expected_sheet_names:
                if exp not in sheet_names:
                    raise ProcessingError(
                        f"Expected worksheet '{exp}' missing from XLSX workbook.",
                        code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                    )
            return f"Validated {len(sheet_names)} worksheet(s)."
    except (zipfile.BadZipFile, KeyError, UnicodeDecodeError, OSError) as exc:
        raise ProcessingError(
            f"XLSX validation failed: {type(exc).__name__}",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        ) from exc


def validate_csv_file(
    path: Path,
    *,
    expected_columns: Sequence[str] | None = None,
    expected_row_count: int | None = None,
    delimiter: str = ",",
    include_bom: bool = False,
) -> str:
    """Independently reopen and validate UTF-8 CSV structure and row count."""
    if not path.exists() or path.stat().st_size == 0:
        raise ProcessingError(
            "Generated CSV file is missing or empty.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    enc = "utf-8-sig" if include_bom else "utf-8"
    try:
        with path.open("r", encoding=enc, newline="") as fh:
            reader = csv.reader(fh, delimiter=delimiter)
            header = next(reader, None)
            if not header:
                raise ProcessingError(
                    "CSV file is missing a header row.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            if expected_columns is not None and header != list(expected_columns):
                raise ProcessingError(
                    "CSV header mismatch on readback validation.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            rows = sum(1 for _ in reader)
            if expected_row_count is not None and rows != expected_row_count:
                raise ProcessingError(
                    f"CSV row count mismatch: expected {expected_row_count}, got {rows}.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            return f"Validated {len(header)} column(s), {rows} data row(s)."
    except (UnicodeDecodeError, csv.Error, OSError) as exc:
        raise ProcessingError(
            f"CSV validation failed: {type(exc).__name__}",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        ) from exc


def validate_pdf_file(
    path: Path,
    *,
    required_text_markers: Sequence[str] = (),
) -> str:
    """Independently verify generated PDF 1.4 structure, xref, EOF & content markers."""
    if not path.exists() or path.stat().st_size == 0:
        raise ProcessingError(
            "Generated PDF file is missing or empty.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    raw = path.read_bytes()
    if not raw.startswith(b"%PDF-1.4"):
        raise ProcessingError(
            "PDF file missing valid %PDF-1.4 header.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    if b"xref\n" not in raw or b"startxref\n" not in raw or not raw.rstrip().endswith(b"%%EOF"):
        raise ProcessingError(
            "PDF file missing valid xref / startxref / %%EOF trailer.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    page_count = raw.count(b"/Type /Page ")
    if page_count <= 0:
        raise ProcessingError(
            "PDF file contains zero page objects.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    text_latin = raw.decode("ascii", errors="ignore")
    for marker in required_text_markers:
        safe_m = marker.encode("ascii", errors="replace").decode("ascii")[:40]
        if safe_m and safe_m not in text_latin:
            raise ProcessingError(
                f"Expected section marker '{safe_m}' missing from PDF output.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )
    return f"Validated PDF 1.4 with {page_count} page(s)."
