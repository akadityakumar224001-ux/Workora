"""Streaming CSV, multi-sheet OOXML XLSX, JSON, JSONL, and README writers (DEX-9).

Reuses E5 `sanitize_spreadsheet_cell`, `_col_letter`, and `_is_finite_decimal_text`
from `workora_engine.services.data_processing.writers`.
Parquet is NOT implemented (`pyarrow` is absent in this zero-dependency environment).
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, ProcessingError
from workora_engine.services.data_processing.writers import (
    _col_letter,
    _is_finite_decimal_text,
    sanitize_spreadsheet_cell,
)
from workora_engine.services.document_extraction.dex9_models import (
    ConsolidatedDatasetBundle,
    Dex9ExportConfig,
)


@dataclass(frozen=True, slots=True)
class Dex9WrittenFile:
    path: Path
    relative_name: str
    file_format: str
    mime_type: str
    size_bytes: int
    sha256: str
    record_count: int


def _hash_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65_536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def write_csv_dataset(
    target: Path,
    relative_name: str,
    columns: Sequence[str],
    rows: Sequence[Mapping[str, str]],
    *,
    numeric_columns: frozenset[str] = frozenset(),
    config: Dex9ExportConfig,
) -> Dex9WrittenFile:
    """Stream UTF-8 (or UTF-8-SIG BOM) CSV with formula-injection protection & reopen check."""
    encoding = "utf-8-sig" if config.csv_include_bom else "utf-8"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            newline="",
            dir=target.parent,
            prefix=".dex9_csv_",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            writer = csv.writer(
                fh,
                delimiter=config.csv_delimiter,
                quoting=config.csv_quoting,
                lineterminator="\n",
            )
            writer.writerow(columns)
            for idx, row in enumerate(rows, start=1):
                out_vals: list[str] = []
                for col in columns:
                    raw = row.get(col, "")
                    if config.sanitize_spreadsheet_formulas:
                        out_vals.append(
                            sanitize_spreadsheet_cell(raw, is_numeric=(col in numeric_columns))
                        )
                    else:
                        out_vals.append(raw)
                writer.writerow(out_vals)
                if idx % 1000 == 0 and fh.tell() > config.max_output_bytes:
                    raise ProcessingError(
                        "CSV export exceeded max_output_bytes quota.",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise InfrastructureError(
            f"Failed writing CSV dataset: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise

    sha, size = _hash_and_size(target)
    if size > config.max_output_bytes:
        target.unlink(missing_ok=True)
        raise ProcessingError(
            "CSV export exceeded max_output_bytes quota.",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )

    # Readback header + exact row count verification.
    with target.open("r", encoding=encoding, newline="") as check_fh:
        reader = csv.reader(check_fh, delimiter=config.csv_delimiter)
        hdr = next(reader, None)
        if hdr != list(columns):
            raise ProcessingError(
                f"CSV header verification failed for {relative_name}.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )
        count = sum(1 for _ in reader)
    if count != len(rows):
        raise ProcessingError(
            f"CSV row count mismatch for {relative_name}: expected {len(rows)}, got {count}.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    return Dex9WrittenFile(target, relative_name, "csv", "text/csv", size, sha, count)


@dataclass(frozen=True, slots=True)
class XlsxSheetSpec:
    name: str
    columns: tuple[str, ...]
    rows: tuple[Mapping[str, str], ...]
    numeric_columns: frozenset[str] = frozenset()


def _safe_sheet_name(base: str, part: int | None) -> str:
    clean = "".join(ch if ch not in "[]:*?/\\" else "_" for ch in base).strip() or "Sheet"
    if part is None:
        return clean[:31]
    suffix = f"_{part}"
    return f"{clean[: 31 - len(suffix)]}{suffix}"


def write_multisheet_xlsx(
    target: Path,
    relative_name: str,
    sheets: Sequence[XlsxSheetSpec],
    *,
    config: Dex9ExportConfig,
) -> Dex9WrittenFile:
    """Disk-spooled multi-sheet OOXML XLSX writer with frozen headers & auto sheet split.

    Preserves Decimal numbers accurately (`<v>`) and identifiers as `inlineStr` so leading
    zeros are never stripped. Escapes spreadsheet formulas unless disabled.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    max_data_rows = max(1, config.xlsx_max_rows_per_sheet - 1)
    expanded_specs: list[tuple[str, tuple[str, ...], Sequence[Mapping[str, str]], frozenset[str]]] = []  # noqa: E501
    for spec in sheets:
        if len(spec.rows) <= max_data_rows:
            expanded_specs.append(
                (_safe_sheet_name(spec.name, None), spec.columns, spec.rows, spec.numeric_columns)
            )
        else:
            part = 1
            for start in range(0, len(spec.rows), max_data_rows):
                chunk = spec.rows[start:start + max_data_rows]
                expanded_specs.append(
                    (
                        _safe_sheet_name(spec.name, part),
                        spec.columns,
                        chunk,
                        spec.numeric_columns,
                    )
                )
                part += 1

    spool_paths: list[tuple[str, Path]] = []
    total_data_rows = 0
    try:
        for idx, (s_name, cols, s_rows, num_cols) in enumerate(expanded_specs, start=1):
            sp = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                prefix=f".dex9_sh{idx}_",
                suffix=".xml",
                delete=False,
            )
            sp_path = Path(sp.name)
            spool_paths.append((s_name, sp_path))
            # Readable column widths capped cleanly + frozen top header row.
            col_defs = "".join(
                f'<col min="{c_i}" max="{c_i}" width="{min(42, max(12, len(c_name) + 4))}" customWidth="1"/>'  # noqa: E501
                for c_i, c_name in enumerate(cols, start=1)
            )
            sp.write(
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<sheetViews><sheetView workbookViewId="0">'
                '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                "</sheetView></sheetViews>"
                f"<cols>{col_defs}</cols><sheetData>"
            )
            # Header row
            hdr_cells = "".join(
                f'<c r="{_col_letter(c_i)}1" t="inlineStr"><is><t>{escape(c_name)}</t></is></c>'
                for c_i, c_name in enumerate(cols, start=1)
            )
            sp.write(f'<row r="1">{hdr_cells}</row>')
            for r_off, row in enumerate(s_rows, start=2):
                cells: list[str] = []
                for c_i, col in enumerate(cols, start=1):
                    ref = f"{_col_letter(c_i)}{r_off}"
                    raw = row.get(col, "")
                    if (col in num_cols) and _is_finite_decimal_text(raw):
                        cells.append(f'<c r="{ref}"><v>{raw}</v></c>')
                    else:
                        txt = (
                            sanitize_spreadsheet_cell(raw, is_numeric=False)
                            if config.sanitize_spreadsheet_formulas
                            else raw
                        )
                        cells.append(
                            f'<c r="{ref}" t="inlineStr"><is><t>{escape(txt)}</t></is></c>'
                        )
                sp.write(f'<row r="{r_off}">{"".join(cells)}</row>')
                total_data_rows += 1
            sp.write("</sheetData></worksheet>")
            sp.flush()
            os.fsync(sp.fileno())
            sp.close()

        overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'  # noqa: E501
            for i in range(1, len(spool_paths) + 1)
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType='
            '"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            f"{overrides}</Types>"
        )
        root_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
            'officeDocument" Target="xl/workbook.xml"/></Relationships>'
        )
        wb_sheets = "".join(
            f'<sheet name="{escape(s_name)}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (s_name, _p) in enumerate(spool_paths, start=1)
        )
        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{wb_sheets}</sheets></workbook>"
        )
        wb_rels_items = "".join(
            f'<Relationship Id="rId{i}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(spool_paths) + 1)
        )
        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{wb_rels_items}</Relationships>"
        )
        tmp_zip = target.with_suffix(".xlsx.tmp")
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", root_rels)
            zf.writestr("xl/workbook.xml", wb_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
            for i, (_s_name, sp_path) in enumerate(spool_paths, start=1):
                zf.write(sp_path, arcname=f"xl/worksheets/sheet{i}.xml")
        os.chmod(tmp_zip, 0o600)
        os.replace(tmp_zip, target)
    except OSError as exc:
        raise InfrastructureError(
            f"Failed writing XLSX workbook: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    finally:
        for _s_name, sp_path in spool_paths:
            sp_path.unlink(missing_ok=True)

    sha, size = _hash_and_size(target)
    if size > config.max_output_bytes:
        target.unlink(missing_ok=True)
        raise ProcessingError(
            "XLSX workbook exceeded max_output_bytes quota.",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )
    # Reopen archive integrity check.
    with zipfile.ZipFile(target, "r") as check_zf:
        bad_member = check_zf.testzip()
        if bad_member is not None:
            raise ProcessingError(
                f"XLSX ZIP integrity check failed at {bad_member}.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )
        wb_entries = [n for n in check_zf.namelist() if n.startswith("xl/worksheets/sheet")]
        if len(wb_entries) != len(expanded_specs):
            raise ProcessingError(
                "XLSX worksheet count mismatch on reopen.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )

    return Dex9WrittenFile(
        target,
        relative_name,
        "xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        size,
        sha,
        total_data_rows,
    )


def write_json_nested(
    target: Path,
    relative_name: str,
    bundle: ConsolidatedDatasetBundle,
    *,
    batch_ids: Sequence[str],
    job_id: str,
    execution_id: str,
    config: Dex9ExportConfig,
) -> Dex9WrittenFile:
    """Write structured nested JSON preserving invoice->line_items->tax & exact Decimals."""
    payload = {
        "schema_version": bundle.schema_version,
        "release_policy": bundle.policy.value,
        "job_id": job_id,
        "execution_id": execution_id,
        "batch_ids": list(batch_ids),
        "conventions": {
            "dates": "ISO-8601 YYYY-MM-DD",
            "decimals": "Exact decimal string (never JSON float; zero silent rounding)",
            "currencies": "ISO-4217 code preserved per record; zero implicit FX conversion",
        },
        "currency_totals": {
            k: {tk: str(tv) for tk, tv in sorted(v.items())}
            for k, v in sorted(bundle.currency_totals.items())
        },
        "invoices": list(bundle.nested_invoices),
    }
    raw = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
    if len(raw) > config.max_output_bytes:
        raise ProcessingError(
            "JSON export exceeded max_output_bytes quota.",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    try:
        tmp.write_bytes(raw)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise InfrastructureError(
            f"Failed writing JSON output: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    sha, size = _hash_and_size(target)
    return Dex9WrittenFile(
        target, relative_name, "json", "application/json", size, sha, len(bundle.nested_invoices)
    )


def write_jsonl_stream(
    target: Path,
    relative_name: str,
    bundle: ConsolidatedDatasetBundle,
    *,
    config: Dex9ExportConfig,
) -> Dex9WrittenFile:
    """Stream one JSON envelope per line with bounded RAM & atomic final move."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    count = 0
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=".dex9_jsonl_",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            for inv in bundle.nested_invoices:
                line = json.dumps(
                    {"schema_version": bundle.schema_version, "record": inv},
                    sort_keys=True,
                    ensure_ascii=True,
                )
                fh.write(line + "\n")
                count += 1
                if count % 500 == 0 and fh.tell() > config.max_output_bytes:
                    raise ProcessingError(
                        "JSONL export exceeded max_output_bytes quota.",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise InfrastructureError(
            f"Failed writing JSONL output: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    sha, size = _hash_and_size(target)
    return Dex9WrittenFile(target, relative_name, "jsonl", "application/x-ndjson", size, sha, count)


def render_dex9_readme(
    *,
    package_id: str,
    package_version: str,
    bundle: ConsolidatedDatasetBundle,
    files: Sequence[Dex9WrittenFile],
    warnings: Sequence[str],
) -> str:
    """Render concise business-friendly README explaining counts, files, and caveats."""
    total = len(bundle.processing_summary_rows)
    approved = len(bundle.invoice_summary_rows)
    review_cnt = len(bundle.review_invoice_rows)
    excluded_cnt = len(bundle.excluded_document_rows)
    lines = [
        "WORKORA — INVOICE EXTRACTION DELIVERY PACKAGE",
        "=" * 48,
        f"Package ID:       {package_id}",
        f"Package Version:  {package_version}",
        f"Schema Version:   {bundle.schema_version}",
        f"Release Policy:   {bundle.policy.value}",
        "",
        "DOCUMENT SUMMARY",
        "-" * 48,
        f"Documents Submitted:          {total}",
        f"Included in Primary Output:   {approved}",
        f"Segregated for Review:        {review_cnt}",
        f"Excluded / Failed / Rejected: {excluded_cnt}",
        "",
        "AVAILABLE FILES",
        "-" * 48,
    ]
    for f in sorted(files, key=lambda x: x.relative_name):
        lines.append(f"- {f.relative_name} ({f.record_count} rows, {f.size_bytes} bytes)")
    lines.extend(
        [
            "",
            "HOW TO INTERPRET STATUSES & VALUES",
            "-" * 48,
            "- Monetary values use exact decimal representation (no silent rounding).",
            "- Credit notes preserve their document type and original sign.",
            "- No automatic foreign-exchange conversion is performed across currencies.",
            "- Identifiers (invoice numbers, POs, codes) are preserved as text.",
            "- Validation statuses reflect internal consistency checks only, not legal tax advice.",
            "- Excluded/failed records are never placed inside approved invoice datasets.",
        ]
    )
    if warnings:
        lines.extend(["", "WARNINGS", "-" * 48])
        for w in warnings:
            lines.append(f"- {w}")
    return "\n".join(lines) + "\n"
