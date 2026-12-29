"""Streaming, hardened OOXML Excel inspector for XLSX and XLSM workbooks.

Reads ZIP structure and worksheet XML directly via Python stdlib `zipfile` and
`xml.etree.ElementTree.iterparse` paired with `ingestion.xml_safety` controls
(entry limits, actual decompressed byte & ratio caps, path-traversal/symlink/
nested-archive rejection, and DTD/ENTITY rejection before parsing).

Macros (`xl/vbaProject.bin`) are NEVER read or executed.
"""

from __future__ import annotations

import posixpath
import re
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, InputError, ProcessingError, SecurityError
from workora_engine.core.models import FileId
from workora_engine.core.status import ExceptionSeverity
from workora_engine.ingestion.models import (
    IngestionOptions,
    ValidationCategory,
    ValidationResult,
    WorksheetMetadata,
)
from workora_engine.ingestion.validators import analyze_headers, make_validation
from workora_engine.ingestion.xml_safety import (
    ArchiveBudget,
    BoundedXmlStream,
    read_bounded_xml_bytes,
    safe_xml_fromstring,
    safe_xml_iterparse,
    validate_zip_central_directory,
)

_CELL_REF_PATTERN: Final[re.Pattern[str]] = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*)$")
_MAX_METADATA_XML_BYTES: Final[int] = 16 * 1024 * 1024
_MAX_MERGED_SAMPLES: Final[int] = 20
_REL_ATTR_ID: Final[str] = (
    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
)


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _column_letters_to_index(letters: str) -> int:
    index = 0
    for char in letters:
        index = index * 26 + (ord(char) - ord("A") + 1)
    return index


def _normalise_workbook_target(target: str) -> str:
    cleaned = target.replace("\\", "/")
    if cleaned.startswith("/"):
        normalised = posixpath.normpath(cleaned.lstrip("/"))
    else:
        normalised = posixpath.normpath(posixpath.join("xl", cleaned))
    if normalised.startswith("..") or "\x00" in normalised:
        raise SecurityError(
            f"Worksheet relationship target escapes archive root: {target!r}",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="The workbook contains unsafe internal sheet references.",
        )
    return normalised


def _parse_workbook_relationships(
    zf: zipfile.ZipFile,
    entries: dict[str, zipfile.ZipInfo],
    budget: ArchiveBudget,
) -> dict[str, str]:
    rels_key = "xl/_rels/workbook.xml.rels"
    if rels_key not in entries:
        return {}
    raw = read_bounded_xml_bytes(
        zf, entries[rels_key], budget, max_entry_bytes=_MAX_METADATA_XML_BYTES
    )
    root = safe_xml_fromstring(raw)
    mapping: dict[str, str] = {}
    for elem in root:
        if _local_name(elem.tag) != "Relationship":
            continue
        rel_id = elem.attrib.get("Id")
        target = elem.attrib.get("Target")
        target_mode = elem.attrib.get("TargetMode", "Internal")
        if target_mode.lower() == "external":
            continue
        if rel_id and target:
            mapping[rel_id] = _normalise_workbook_target(target)
    return mapping


def _parse_workbook_sheets(
    zf: zipfile.ZipFile,
    entries: dict[str, zipfile.ZipInfo],
    rels: dict[str, str],
    budget: ArchiveBudget,
    *,
    max_worksheets: int,
) -> list[tuple[str, str, str]]:
    """Return list of `(sheet_name, state, archive_member_path)` in workbook order."""
    wb_key = "xl/workbook.xml"
    if wb_key not in entries:
        raise InputError(
            "Workbook archive is missing xl/workbook.xml.",
            code=ErrorCode.CORRUPTED_FILE,
            customer_message="The Excel workbook is corrupted or incomplete.",
        )
    raw = read_bounded_xml_bytes(
        zf, entries[wb_key], budget, max_entry_bytes=_MAX_METADATA_XML_BYTES
    )
    root = safe_xml_fromstring(raw)
    sheets: list[tuple[str, str, str]] = []
    for elem in root.iter():
        if _local_name(elem.tag) != "sheet":
            continue
        name = elem.attrib.get("name", "")
        state = elem.attrib.get("state", "visible")
        rel_id = elem.attrib.get(_REL_ATTR_ID, "")
        target = rels.get(rel_id, "")
        if not target:
            raise InputError(
                f"Worksheet '{name}' has no resolvable internal relationship target.",
                code=ErrorCode.CORRUPTED_FILE,
                customer_message="The Excel workbook contains broken worksheet references.",
            )
        sheets.append((name, state, target))
        if len(sheets) > max_worksheets:
            raise ProcessingError(
                f"Workbook exceeds configured worksheet limit of {max_worksheets}.",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                customer_message=(
                    f"The workbook contains more than {max_worksheets} worksheets, "
                    "which exceeds the configured limit."
                ),
            )
    if not sheets:
        raise InputError(
            "Workbook defines zero worksheets.",
            code=ErrorCode.CORRUPTED_FILE,
            customer_message="The Excel workbook contains no worksheets.",
        )
    return sheets


def _load_shared_strings(
    zf: zipfile.ZipFile,
    entries: dict[str, zipfile.ZipInfo],
    budget: ArchiveBudget,
    *,
    max_bytes: int,
) -> list[str]:
    ss_key = "xl/sharedStrings.xml"
    if ss_key not in entries:
        return []
    strings: list[str] = []
    accumulated_bytes = 0
    with zf.open(entries[ss_key], "r") as raw:
        bounded = BoundedXmlStream(raw, entries[ss_key], budget, max_entry_bytes=max_bytes)
        in_si = False
        parts: list[str] = []
        for event, elem in safe_xml_iterparse(bounded, events=("start", "end")):
            local = _local_name(elem.tag)
            if event == "start" and local == "si":
                in_si = True
                parts = []
            elif event == "end":
                if in_si and local == "t" and elem.text:
                    parts.append(elem.text)
                elif local == "si":
                    text = "".join(parts)
                    accumulated_bytes += len(text.encode("utf-8"))
                    if accumulated_bytes > max_bytes:
                        raise ProcessingError(
                            "Shared strings table exceeded configured memory budget.",
                            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                            customer_message="The workbook text table exceeds processing limits.",
                        )
                    strings.append(text)
                    in_si = False
                    parts = []
                elem.clear()
    return strings


def _extract_cell_text(elem: ET.Element, shared_strings: list[str]) -> tuple[str, bool, bool]:
    """Return `(text_value, has_formula, has_cached_value)` for a `<c>` element."""
    cell_type = elem.attrib.get("t", "")
    has_formula = False
    raw_value: str | None = None
    inline_parts: list[str] = []

    for child in elem:
        child_name = _local_name(child.tag)
        if child_name == "f":
            has_formula = True
        elif child_name == "v":
            raw_value = child.text if child.text is not None else ""
        elif child_name == "is":
            for node in child.iter():
                if _local_name(node.tag) == "t" and node.text:
                    inline_parts.append(node.text)

    if cell_type == "inlineStr":
        return "".join(inline_parts), has_formula, bool(inline_parts)
    if cell_type == "s":
        if raw_value is None or raw_value == "":
            return "", has_formula, False
        try:
            idx = int(raw_value)
        except ValueError:
            return "", has_formula, False
        if 0 <= idx < len(shared_strings):
            return shared_strings[idx], has_formula, True
        return "", has_formula, False
    if raw_value is None:
        return "", has_formula, False
    return raw_value, has_formula, raw_value != ""


def _inspect_worksheet_stream(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    budget: ArchiveBudget,
    *,
    name: str,
    index: int,
    state: str,
    shared_strings: list[str],
    options: IngestionOptions,
    deadline_monotonic: float | None,
) -> WorksheetMetadata:
    row_count = 0
    max_col = 0
    merged_count = 0
    merged_samples: list[str] = []
    formula_count = 0
    formula_missing_cache = 0
    first_non_empty_cells: dict[int, str] | None = None
    first_row_max_col = 0

    with zf.open(info, "r") as raw:
        bounded = BoundedXmlStream(raw, info, budget)
        for _event, elem in safe_xml_iterparse(bounded, events=("end",)):
            local = _local_name(elem.tag)
            if local == "mergeCell":
                merged_count += 1
                ref = elem.attrib.get("ref")
                if ref and len(merged_samples) < _MAX_MERGED_SAMPLES:
                    merged_samples.append(ref)
                elem.clear()
            elif local == "row":
                if deadline_monotonic is not None and time.monotonic() > deadline_monotonic:
                    raise ProcessingError(
                        "Excel inspection exceeded configured execution timeout.",
                        code=ErrorCode.TIMEOUT_ERROR,
                        customer_message="Processing timed out while reading the Excel workbook.",
                    )
                row_has_content = False
                row_cells: dict[int, str] = {}
                sequential_col = 0

                for cell in elem:
                    if _local_name(cell.tag) != "c":
                        continue
                    cell_ref = cell.attrib.get("r", "")
                    if cell_ref:
                        match = _CELL_REF_PATTERN.fullmatch(cell_ref)
                        if match is None:
                            raise InputError(
                                f"Invalid Excel cell reference {cell_ref!r} in sheet '{name}'.",
                                code=ErrorCode.EXCEL_PARSE_ERROR,
                                customer_message=(
                                    "The Excel workbook contains malformed cell references."
                                ),
                            )
                        col_idx = _column_letters_to_index(match.group(1))
                    else:
                        col_idx = sequential_col + 1
                    sequential_col = col_idx

                    if col_idx > options.excel_max_columns_per_sheet:
                        raise ProcessingError(
                            f"Worksheet '{name}' exceeded column limit "
                            f"({options.excel_max_columns_per_sheet}).",
                            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                            customer_message=(
                                f"Worksheet '{name}' exceeds the maximum allowed column count."
                            ),
                        )

                    value, has_formula, has_cached = _extract_cell_text(cell, shared_strings)
                    if has_formula:
                        formula_count += 1
                        row_has_content = True
                        if not has_cached:
                            formula_missing_cache += 1
                    if value.strip() != "":
                        row_has_content = True
                    if row_has_content or value != "":
                        if col_idx > max_col:
                            max_col = col_idx
                    if first_non_empty_cells is None and (value != "" or has_formula):
                        row_cells[col_idx] = value
                        if col_idx > first_row_max_col:
                            first_row_max_col = col_idx

                if row_has_content:
                    row_count += 1
                    if row_count > options.excel_max_rows_per_sheet:
                        raise ProcessingError(
                            f"Worksheet '{name}' exceeded row limit "
                            f"({options.excel_max_rows_per_sheet}).",
                            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                            customer_message=(
                                f"Worksheet '{name}' exceeds the maximum allowed row count."
                            ),
                        )
                    if first_non_empty_cells is None:
                        first_non_empty_cells = row_cells
                elem.clear()

    headers: tuple[str, ...] = ()
    duplicate_headers: tuple[str, ...] = ()
    missing_positions: tuple[int, ...] = ()
    if first_non_empty_cells is not None and first_row_max_col > 0:
        header_row = [first_non_empty_cells.get(c, "") for c in range(1, first_row_max_col + 1)]
        headers, duplicate_headers, missing_positions = analyze_headers(header_row)

    return WorksheetMetadata(
        name=name,
        index=index,
        state=state,
        is_empty=(row_count == 0),
        row_count=row_count,
        column_count=max_col,
        headers=headers,
        duplicate_headers=duplicate_headers,
        missing_header_positions=missing_positions,
        merged_cell_count=merged_count,
        merged_ranges_sample=tuple(merged_samples),
        formula_cell_count=formula_count,
        formula_without_cached_value_count=formula_missing_cache,
    )


def inspect_excel(
    path: Path,
    *,
    file_id: FileId,
    limits: LimitsConfig,
    options: IngestionOptions,
    has_macros: bool,
    deadline_monotonic: float | None = None,
) -> tuple[tuple[WorksheetMetadata, ...], list[ValidationResult]]:
    """Inspect an XLSX or XLSM workbook safely via bounded XML streaming."""
    validations: list[ValidationResult] = []
    max_issues = options.max_validation_issues_per_file

    def add_issue(item: ValidationResult) -> None:
        if len(validations) < max_issues:
            validations.append(item)

    if has_macros:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.FORMAT,
                severity=ExceptionSeverity.WARNING,
                message=(
                    "Macro-enabled workbook (.xlsm) detected. Embedded macros are never "
                    "executed during ingestion."
                ),
                technical_diagnostic="Macro container detected; xl/vbaProject.bin skipped.",
                can_continue=True,
            )
        )

    worksheets: list[WorksheetMetadata] = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            entries = validate_zip_central_directory(zf, limits)
            budget = ArchiveBudget(
                max_total_bytes=limits.max_archive_decompressed_bytes,
                max_compression_ratio=limits.max_archive_compression_ratio,
            )
            rels = _parse_workbook_relationships(zf, entries, budget)
            sheet_defs = _parse_workbook_sheets(
                zf,
                entries,
                rels,
                budget,
                max_worksheets=options.excel_max_worksheets,
            )
            shared_strings = _load_shared_strings(
                zf,
                entries,
                budget,
                max_bytes=options.excel_max_shared_string_bytes,
            )

            for idx, (sheet_name, state, target_path) in enumerate(sheet_defs, start=1):
                if target_path not in entries:
                    raise InputError(
                        f"Worksheet '{sheet_name}' target '{target_path}' missing from archive.",
                        code=ErrorCode.CORRUPTED_FILE,
                        customer_message="The Excel workbook is missing expected worksheet data.",
                    )
                ws_meta = _inspect_worksheet_stream(
                    zf,
                    entries[target_path],
                    budget,
                    name=sheet_name,
                    index=idx,
                    state=state,
                    shared_strings=shared_strings,
                    options=options,
                    deadline_monotonic=deadline_monotonic,
                )
                worksheets.append(ws_meta)

                if state in {"hidden", "veryHidden"}:
                    sev = (
                        ExceptionSeverity.WARNING
                        if options.excel_allow_hidden_sheets
                        else ExceptionSeverity.ERROR
                    )
                    add_issue(
                        make_validation(
                            file_id=file_id,
                            category=ValidationCategory.WORKSHEET,
                            severity=sev,
                            message=(
                                f"Worksheet '{sheet_name}' is marked as '{state}'. "
                                "Confirm whether it should be included in processing."
                            ),
                            technical_diagnostic=f"Sheet index={idx} state={state}.",
                            can_continue=options.excel_allow_hidden_sheets,
                        )
                    )
                if ws_meta.is_empty:
                    add_issue(
                        make_validation(
                            file_id=file_id,
                            category=ValidationCategory.WORKSHEET,
                            severity=ExceptionSeverity.WARNING,
                            message=f"Worksheet '{sheet_name}' is empty.",
                            technical_diagnostic=f"Sheet index={idx} row_count=0.",
                            can_continue=True,
                        )
                    )
                else:
                    if ws_meta.missing_header_positions:
                        add_issue(
                            make_validation(
                                file_id=file_id,
                                category=ValidationCategory.HEADER,
                                severity=ExceptionSeverity.WARNING,
                                error_code=ErrorCode.MISSING_HEADER,
                                message=(
                                    f"Worksheet '{sheet_name}' has blank header cell(s) at "
                                    f"position(s) {list(ws_meta.missing_header_positions)}."
                                ),
                                technical_diagnostic=(
                                    f"Sheet index={idx} blank_headers="
                                    f"{list(ws_meta.missing_header_positions)}."
                                ),
                                can_continue=True,
                            )
                        )
                    if ws_meta.duplicate_headers:
                        add_issue(
                            make_validation(
                                file_id=file_id,
                                category=ValidationCategory.HEADER,
                                severity=ExceptionSeverity.WARNING,
                                error_code=ErrorCode.DUPLICATE_HEADER,
                                message=(
                                    f"Worksheet '{sheet_name}' has duplicate header(s): "
                                    f"{', '.join(ws_meta.duplicate_headers)}."
                                ),
                                technical_diagnostic=(
                                    f"Sheet index={idx} duplicate_headers="
                                    f"{list(ws_meta.duplicate_headers)}."
                                ),
                                can_continue=True,
                            )
                        )

                if ws_meta.merged_cell_count > 0:
                    add_issue(
                        make_validation(
                            file_id=file_id,
                            category=ValidationCategory.STRUCTURE,
                            severity=ExceptionSeverity.WARNING,
                            message=(
                                f"Worksheet '{sheet_name}' contains "
                                f"{ws_meta.merged_cell_count} merged cell range(s) requiring "
                                "explicit handling."
                            ),
                            technical_diagnostic=(
                                f"Sheet index={idx} merged_count={ws_meta.merged_cell_count}."
                            ),
                            can_continue=True,
                        )
                    )
                if ws_meta.formula_cell_count > 0:
                    missing_note = (
                        f" {ws_meta.formula_without_cached_value_count} formula cell(s) have "
                        "no cached value."
                        if ws_meta.formula_without_cached_value_count > 0
                        else ""
                    )
                    add_issue(
                        make_validation(
                            file_id=file_id,
                            category=ValidationCategory.STRUCTURE,
                            severity=ExceptionSeverity.WARNING,
                            message=(
                                f"Worksheet '{sheet_name}' contains "
                                f"{ws_meta.formula_cell_count} formula cell(s). Cached formula "
                                f"results are not recalculated and may be stale.{missing_note}"
                            ),
                            technical_diagnostic=(
                                f"Sheet index={idx} formulas={ws_meta.formula_cell_count}, "
                                f"missing_cache={ws_meta.formula_without_cached_value_count}."
                            ),
                            can_continue=True,
                        )
                    )
    except (SecurityError, InputError, ProcessingError) as exc:
        cat = (
            ValidationCategory.RESOURCE_LIMIT
            if exc.code in {ErrorCode.RESOURCE_LIMIT_EXCEEDED, ErrorCode.TIMEOUT_ERROR}
            else ValidationCategory.FORMAT
            if exc.code in {ErrorCode.ARCHIVE_BOMB_DETECTED, ErrorCode.PATH_TRAVERSAL_DETECTED}
            else ValidationCategory.STRUCTURE
        )
        add_issue(
            make_validation(
                file_id=file_id,
                category=cat,
                severity=ExceptionSeverity.ERROR,
                error_code=exc.code,
                message=exc.customer_message,
                technical_diagnostic=exc.message,
                can_continue=False,
            )
        )
        return (), validations
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ET.ParseError, zlib.error, KeyError) as exc:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.STRUCTURE,
                severity=ExceptionSeverity.ERROR,
                error_code=ErrorCode.EXCEL_PARSE_ERROR,
                message="The Excel workbook is corrupted or contains invalid XML.",
                technical_diagnostic=f"{type(exc).__name__}: {exc}",
                can_continue=False,
            )
        )
        return (), validations
    except OSError as exc:
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.FILE,
                severity=ExceptionSeverity.ERROR,
                error_code=ErrorCode.UNREADABLE_FILE,
                message="The Excel workbook could not be read.",
                technical_diagnostic=f"OSError: {type(exc).__name__} (errno={exc.errno})",
                can_continue=False,
            )
        )
        return (), validations

    if worksheets and all(ws.is_empty for ws in worksheets):
        add_issue(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.WORKSHEET,
                severity=ExceptionSeverity.ERROR,
                error_code=ErrorCode.EMPTY_FILE,
                message="All worksheets in the workbook are empty.",
                technical_diagnostic=f"worksheet_count={len(worksheets)}, all_empty=True.",
                can_continue=False,
            )
        )

    return tuple(worksheets), validations


def iter_excel_sheet_rows(
    path: Path,
    *,
    sheet_name: str,
    limits: LimitsConfig,
    options: IngestionOptions | None = None,
    deadline_monotonic: float | None = None,
) -> Iterator[list[str]]:
    """Stream non-empty rows of one XLSX/XLSM worksheet safely using existing E3 guards.

    Reuses archive validation, bounded XML streaming, and shared-string loading
    without reading or executing macros (`xl/vbaProject.bin`). Sparse rows are
    padded to the widest column index seen on each row so downstream profiling
    aligns cells accurately by column position.
    """
    resolved_options = options if options is not None else IngestionOptions()
    try:
        with zipfile.ZipFile(path, "r") as zf:
            entries = validate_zip_central_directory(zf, limits)
            budget = ArchiveBudget(
                max_total_bytes=limits.max_archive_decompressed_bytes,
                max_compression_ratio=limits.max_archive_compression_ratio,
            )
            rels = _parse_workbook_relationships(zf, entries, budget)
            sheet_defs = _parse_workbook_sheets(
                zf,
                entries,
                rels,
                budget,
                max_worksheets=resolved_options.excel_max_worksheets,
            )
            target_path: str | None = None
            for candidate_name, _state, member_path in sheet_defs:
                if candidate_name == sheet_name:
                    target_path = member_path
                    break
            if target_path is None or target_path not in entries:
                raise InputError(
                    f"Worksheet '{sheet_name}' not found in workbook.",
                    code=ErrorCode.EXCEL_PARSE_ERROR,
                    customer_message="The requested worksheet could not be found.",
                )
            shared_strings = _load_shared_strings(
                zf,
                entries,
                budget,
                max_bytes=resolved_options.excel_max_shared_string_bytes,
            )
            info = entries[target_path]
            row_count = 0
            with zf.open(info, "r") as raw:
                bounded = BoundedXmlStream(raw, info, budget)
                for _event, elem in safe_xml_iterparse(bounded, events=("end",)):
                    local = _local_name(elem.tag)
                    if local == "mergeCell":
                        elem.clear()
                        continue
                    if local != "row":
                        continue
                    if deadline_monotonic is not None and time.monotonic() > deadline_monotonic:
                        raise ProcessingError(
                            "Excel row streaming exceeded configured execution timeout.",
                            code=ErrorCode.TIMEOUT_ERROR,
                            customer_message="Processing timed out while reading the workbook.",
                        )
                    row_cells: dict[int, str] = {}
                    row_max_col = 0
                    row_has_content = False
                    sequential_col = 0
                    for cell in elem:
                        if _local_name(cell.tag) != "c":
                            continue
                        cell_ref = cell.attrib.get("r", "")
                        if cell_ref:
                            match = _CELL_REF_PATTERN.fullmatch(cell_ref)
                            if match is None:
                                raise InputError(
                                    f"Invalid Excel cell reference {cell_ref!r}.",
                                    code=ErrorCode.EXCEL_PARSE_ERROR,
                                    customer_message=(
                                        "The workbook contains invalid cell references."
                                    ),
                                )
                            col_idx = _column_letters_to_index(match.group(1))
                        else:
                            col_idx = sequential_col + 1
                        sequential_col = col_idx
                        if col_idx > resolved_options.excel_max_columns_per_sheet:
                            raise ProcessingError(
                                f"Worksheet '{sheet_name}' exceeded column limit.",
                                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                                customer_message="The worksheet exceeds column limits.",
                            )
                        value, has_formula, _has_cached = _extract_cell_text(cell, shared_strings)
                        if value != "" or has_formula:
                            row_cells[col_idx] = value
                            if col_idx > row_max_col:
                                row_max_col = col_idx
                        if value.strip() != "" or has_formula:
                            row_has_content = True
                    elem.clear()
                    if row_has_content and row_max_col > 0:
                        row_count += 1
                        if row_count > resolved_options.excel_max_rows_per_sheet:
                            raise ProcessingError(
                                f"Worksheet '{sheet_name}' exceeded row limit.",
                                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                                customer_message="The worksheet exceeds row limits.",
                            )
                        yield [row_cells.get(c, "") for c in range(1, row_max_col + 1)]
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ET.ParseError, zlib.error, KeyError) as exc:
        raise InputError(
            f"Failed to stream Excel worksheet '{sheet_name}': {type(exc).__name__}",
            code=ErrorCode.EXCEL_PARSE_ERROR,
            customer_message="The Excel workbook could not be read.",
        ) from exc
