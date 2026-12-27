"""Streaming, verified CSV, XLSX, and JSON output writers with formula-injection safety."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final, TextIO
from xml.sax.saxutils import escape

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, ProcessingError

_FORMULA_PREFIXES: Final[tuple[str, ...]] = ("=", "+", "-", "@", "\t", "\r")


def sanitize_spreadsheet_cell(value: str, *, is_numeric: bool = False) -> str:
    """Neutralise spreadsheet formula injection on untrusted text cells."""
    if is_numeric or not value:
        return value
    if value[0] in _FORMULA_PREFIXES:
        return "'" + value
    return value


def _col_letter(index_1based: int) -> str:
    letters = ""
    num = index_1based
    while num > 0:
        num, rem = divmod(num - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def _is_finite_decimal_text(value: str) -> bool:
    if not value:
        return False
    try:
        dec = Decimal(value)
    except InvalidOperation:
        return False
    return dec.is_finite()


@dataclass(frozen=True, slots=True)
class WrittenFileStats:
    """Verified metadata returned after closing and re-checking a staged output file."""

    path: Path
    size_bytes: int
    sha256: str
    data_row_count: int


def _hash_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65_536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


class StreamingCsvWriter:
    """Streaming UTF-8 CSV writer with temp-quota tracking and reopen verification."""

    def __init__(
        self,
        target_path: Path,
        headers: Sequence[str],
        *,
        numeric_columns: frozenset[str] = frozenset(),
        sanitize_formulas: bool = True,
        max_bytes: int = 1_073_741_824,
    ) -> None:
        self._target = target_path
        self._headers = list(headers)
        self._numeric_mask = [h in numeric_columns for h in self._headers]
        self._sanitize = sanitize_formulas
        self._max_bytes = max_bytes
        self._data_rows = 0
        self._approx_bytes = 0
        self._target.parent.mkdir(parents=True, exist_ok=True)
        self._handle: TextIO = self._target.open("w", encoding="utf-8", newline="")
        self._writer = csv.writer(self._handle, lineterminator="\n")
        self._writer.writerow(self._headers)

    @property
    def data_row_count(self) -> int:
        return self._data_rows

    def write_row(self, row: Sequence[str]) -> None:
        if self._sanitize:
            out_row = [
                sanitize_spreadsheet_cell(val, is_numeric=self._numeric_mask[idx])
                if idx < len(self._numeric_mask)
                else sanitize_spreadsheet_cell(val)
                for idx, val in enumerate(row)
            ]
        else:
            out_row = list(row)
        self._writer.writerow(out_row)
        self._data_rows += 1
        # Cheap quota check every 1000 rows without stat syscall per row.
        if self._data_rows % 1000 == 0:
            size = self._handle.tell()
            if size > self._max_bytes:
                raise ProcessingError(
                    f"Output CSV exceeded temp storage quota ({self._max_bytes} bytes).",
                    code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    customer_message="Consolidated output exceeded storage limits.",
                )

    def close_and_verify(self) -> WrittenFileStats:
        self._handle.flush()
        os.fsync(self._handle.fileno())
        self._handle.close()
        os.chmod(self._target, 0o600)

        sha256, size_bytes = _hash_and_size(self._target)
        if size_bytes > self._max_bytes:
            raise ProcessingError(
                f"Output CSV exceeded temp storage quota ({self._max_bytes} bytes).",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                customer_message="Consolidated output exceeded storage limits.",
            )

        # Reopen and verify exact header + record count integrity.
        with self._target.open("r", encoding="utf-8", newline="") as check:
            reader = csv.reader(check)
            read_header = next(reader, None)
            if read_header != self._headers:
                raise ProcessingError(
                    "Written CSV failed header verification on reopen.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                    customer_message="Output verification failed before publication.",
                )
            read_rows = sum(1 for _ in reader)
        if read_rows != self._data_rows:
            raise ProcessingError(
                f"Written CSV row count mismatch: expected {self._data_rows}, got {read_rows}.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                customer_message="Output verification failed before publication.",
            )
        return WrittenFileStats(
            path=self._target,
            size_bytes=size_bytes,
            sha256=sha256,
            data_row_count=self._data_rows,
        )

    def abort(self) -> None:
        if not self._handle.closed:
            self._handle.close()
        self._target.unlink(missing_ok=True)


class StreamingXlsxWriter:
    """Disk-spooled OOXML XLSX writer (inline strings/numbers, no full DOM in RAM)."""

    def __init__(
        self,
        target_path: Path,
        headers: Sequence[str],
        *,
        sheet_name: str = "Consolidated",
        numeric_columns: frozenset[str] = frozenset(),
        sanitize_formulas: bool = True,
        max_rows: int = 1_048_576,
    ) -> None:
        self._target = target_path
        self._headers = list(headers)
        self._sheet_name = sheet_name[:31] or "Sheet1"
        self._numeric_mask = [h in numeric_columns for h in self._headers]
        self._sanitize = sanitize_formulas
        self._max_rows = max_rows
        self._row_index = 0
        self._data_rows = 0
        self._target.parent.mkdir(parents=True, exist_ok=True)
        self._spool = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=self._target.parent,
            prefix=".xlsx_spool_",
            suffix=".xml",
            delete=False,
        )
        self._spool_path = Path(self._spool.name)
        self._spool.write(
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
        )
        self._write_xml_row(self._headers, is_header=True)

    @property
    def data_row_count(self) -> int:
        return self._data_rows

    def _write_xml_row(self, values: Sequence[str], *, is_header: bool) -> None:
        self._row_index += 1
        if self._row_index > self._max_rows:
            raise ProcessingError(
                f"Output exceeds Excel worksheet limit of {self._max_rows} rows. "
                "Use CSV (or Parquet once pyarrow is enabled).",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                customer_message=(
                    f"Output exceeds Excel's {self._max_rows}-row limit. "
                    "Please deliver as CSV or Parquet instead."
                ),
            )
        cells: list[str] = []
        for idx, raw in enumerate(values, start=1):
            ref = f"{_col_letter(idx)}{self._row_index}"
            is_num_col = (not is_header) and (idx - 1 < len(self._numeric_mask)) and (
                self._numeric_mask[idx - 1]
            )
            if is_num_col and _is_finite_decimal_text(raw):
                cells.append(f'<c r="{ref}"><v>{raw}</v></c>')
            else:
                text = (
                    sanitize_spreadsheet_cell(raw, is_numeric=False)
                    if self._sanitize and not is_header
                    else raw
                )
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(text)}</t></is></c>')
        self._spool.write(f'<row r="{self._row_index}">{"".join(cells)}</row>')

    def write_row(self, row: Sequence[str]) -> None:
        self._write_xml_row(row, is_header=False)
        self._data_rows += 1

    def close_and_verify(self) -> WrittenFileStats:
        self._spool.write("</sheetData></worksheet>")
        self._spool.flush()
        os.fsync(self._spool.fileno())
        self._spool.close()

        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType='
            '"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType='
            '"application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>"
        )
        root_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
            'officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        )
        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{escape(self._sheet_name)}" sheetId="1" r:id="rId1"/>'
            "</sheets></workbook>"
        )
        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            "</Relationships>"
        )

        try:
            with zipfile.ZipFile(self._target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("[Content_Types].xml", content_types)
                zf.writestr("_rels/.rels", root_rels)
                zf.writestr("xl/workbook.xml", wb_xml)
                zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
                zf.write(self._spool_path, arcname="xl/worksheets/sheet1.xml")
            os.chmod(self._target, 0o600)
        finally:
            self._spool_path.unlink(missing_ok=True)

        # Reopen and verify ZIP CRC integrity + exact row count.
        with zipfile.ZipFile(self._target, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ProcessingError(
                    f"Written XLSX archive failed CRC check at '{bad}'.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                    customer_message="Output workbook failed integrity verification.",
                )
            with zf.open("xl/worksheets/sheet1.xml", "r") as stream:
                total_rows_xml = 0
                for chunk in iter(lambda: stream.read(65_536), b""):
                    total_rows_xml += chunk.count(b"<row ")
        if total_rows_xml != self._data_rows + 1:
            raise ProcessingError(
                f"Written XLSX row count mismatch: expected {self._data_rows + 1}, "
                f"got {total_rows_xml}.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                customer_message="Output workbook failed row-count verification.",
            )

        sha256, size_bytes = _hash_and_size(self._target)
        return WrittenFileStats(
            path=self._target,
            size_bytes=size_bytes,
            sha256=sha256,
            data_row_count=self._data_rows,
        )

    def abort(self) -> None:
        if not self._spool.closed:
            self._spool.close()
        self._spool_path.unlink(missing_ok=True)
        self._target.unlink(missing_ok=True)


def write_json_file(target_path: Path, payload: Any) -> WrittenFileStats:
    """Write canonical deterministic JSON with fsync and reopen verification."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    try:
        with target_path.open("w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(target_path, 0o600)
        # Reopen to verify parseable JSON.
        json.loads(target_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise InfrastructureError(
            f"Failed to write JSON artifact: {type(exc).__name__}",
            code=ErrorCode.STORAGE_UNAVAILABLE,
            details={"os_errno": exc.errno},
        ) from exc
    sha256, size_bytes = _hash_and_size(target_path)
    return WrittenFileStats(
        path=target_path, size_bytes=size_bytes, sha256=sha256, data_row_count=0
    )
