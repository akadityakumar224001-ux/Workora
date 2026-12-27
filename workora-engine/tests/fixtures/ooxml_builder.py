"""Helpers that generate synthetic OOXML XLSX/XLSM and hostile ZIP test files."""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape


@dataclass(frozen=True, slots=True)
class SheetSpec:
    name: str
    rows: list[list[str | int | float]]
    state: str = "visible"  # visible | hidden | veryHidden
    merged_ranges: tuple[str, ...] = ()
    formulas: dict[str, tuple[str, str | None]] = None  # type: ignore[assignment]


def _col_letter(index_1based: int) -> str:
    letters = ""
    num = index_1based
    while num > 0:
        num, rem = divmod(num - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def _build_sheet_xml(spec: SheetSpec, shared_strings: list[str], ss_index: dict[str, int]) -> str:
    formulas = spec.formulas or {}
    row_xml_parts: list[str] = []
    for r_idx, row in enumerate(spec.rows, start=1):
        cells_xml: list[str] = []
        for c_idx, val in enumerate(row, start=1):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if ref in formulas:
                expr, cached = formulas[ref]
                cached_xml = f"<v>{escape(cached)}</v>" if cached is not None else ""
                cells_xml.append(f'<c r="{ref}"><f>{escape(expr)}</f>{cached_xml}</c>')
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                cells_xml.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                text = str(val)
                if text == "":
                    cells_xml.append(f'<c r="{ref}"/>')
                else:
                    if text not in ss_index:
                        ss_index[text] = len(shared_strings)
                        shared_strings.append(text)
                    cells_xml.append(f'<c r="{ref}" t="s"><v>{ss_index[text]}</v></c>')
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    # Allow standalone formula cells past explicit rows (e.g., {"A3": ("SUM(A2:A2)", None)}).
    for ref, (expr, cached) in formulas.items():
        if ref not in {
            f"{_col_letter(c)}{r}"
            for r, row in enumerate(spec.rows, start=1)
            for c in range(1, len(row) + 1)
        }:
            digits = "".join(ch for ch in ref if ch.isdigit())
            cached_xml = f"<v>{escape(cached)}</v>" if cached is not None else ""
            row_xml_parts.append(
                f'<row r="{digits}"><c r="{ref}"><f>{escape(expr)}</f>{cached_xml}</c></row>'
            )

    merge_xml = ""
    if spec.merged_ranges:
        items = "".join(f'<mergeCell ref="{escape(rng)}"/>' for rng in spec.merged_ranges)
        merge_xml = f'<mergeCells count="{len(spec.merged_ranges)}">{items}</mergeCells>'

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
        f"{merge_xml}"
        "</worksheet>"
    )


def build_workbook(
    path: Path,
    sheets: list[SheetSpec],
    *,
    macro_enabled: bool = False,
    extra_entries: dict[str, bytes] | None = None,
    include_workbook_xml: bool = True,
) -> Path:
    """Create a valid synthetic .xlsx or .xlsm OOXML file using stdlib zipfile."""
    shared_strings: list[str] = []
    ss_index: dict[str, int] = {}

    wb_ct = (
        "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
        if macro_enabled
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
    )
    overrides = [
        f'<Override PartName="/xl/workbook.xml" ContentType="{wb_ct}"/>',
        '<Override PartName="/xl/sharedStrings.xml" ContentType='
        '"application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>',
    ]
    sheet_elems: list[str] = []
    rel_elems: list[str] = []
    sheet_payloads: dict[str, str] = {}

    for idx, spec in enumerate(sheets, start=1):
        part = f"xl/worksheets/sheet{idx}.xml"
        sheet_payloads[part] = _build_sheet_xml(spec, shared_strings, ss_index)
        overrides.append(
            f'<Override PartName="/{part}" ContentType='
            '"application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        sheet_elems.append(
            f'<sheet name="{escape(spec.name)}" sheetId="{idx}" '
            f'state="{escape(spec.state)}" r:id="rId{idx}"/>'
        )
        rel_elems.append(
            f'<Relationship Id="rId{idx}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'{"".join(overrides)}'
        "</Types>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(sheet_elems)}</sheets>'
        "</workbook>"
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'{"".join(rel_elems)}'
        "</Relationships>"
    )
    ss_items = "".join(f"<si><t>{escape(text)}</t></si>" for text in shared_strings)
    shared_strings_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">'
        f"{ss_items}</sst>"
    )

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        if include_workbook_xml:
            zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/sharedStrings.xml", shared_strings_xml)
        for member, xml_text in sheet_payloads.items():
            zf.writestr(member, xml_text)
        if macro_enabled:
            # Inert placeholder bytes representing a macro container (never executed or read).
            zf.writestr("xl/vbaProject.bin", b"DUMMY-INERT-VBA-MARKER")
        if extra_entries:
            for member, payload in extra_entries.items():
                zf.writestr(member, payload)
    return path


def build_encrypted_ole2_stub(path: Path) -> Path:
    """Create a synthetic OLE2 header containing EncryptionInfo UTF-16LE marker."""
    magic = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    padding = b"\x00" * 512
    marker = "EncryptionInfo".encode("utf-16-le")
    path.write_bytes(magic + padding + marker + b"\x00" * 128)
    return path
