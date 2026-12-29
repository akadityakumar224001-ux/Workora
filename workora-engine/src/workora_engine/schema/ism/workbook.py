"""Pure-stdlib OOXML Excel Customer Mapping Workbook exporter & safe importer (ISM §6–§7).

Reuses E3 `inspect_excel` / `iter_excel_sheet_rows` (hardened archive & XXE controls,
zero new Bandit XML findings) and E5 `sanitize_spreadsheet_cell` / `_col_letter`.
Macros and formulas are NEVER executed. Worksheet protection is UX-only (not security).
"""

from __future__ import annotations

import os
import tempfile
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Final
from xml.sax.saxutils import escape

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, InputError, SecurityError
from workora_engine.core.models import FileId, utc_now
from workora_engine.ingestion.models import IngestionOptions
from workora_engine.ingestion.readers.excel_reader import inspect_excel, iter_excel_sheet_rows
from workora_engine.schema.ism.models import (
    APPROVED_DECISION_STATUSES,
    ISM_TEMPLATE_VERSION,
    ApprovalActorKind,
    IsmDecisionStatus,
    IsmMappingEntry,
    MappingAuditEvent,
    MappingRequest,
    WorkbookDecisionValue,
    WorkbookImportResult,
    WorkbookValidationIssue,
    new_audit_id,
)
from workora_engine.schema.mapping import is_type_compatible
from workora_engine.schema.models import CanonicalFieldSpec
from workora_engine.services.data_processing.writers import _col_letter, sanitize_spreadsheet_cell

REVIEW_HEADERS: Final[tuple[str, ...]] = (
    "Mapping ID",
    "Source Filename",
    "Source Worksheet",
    "Original Column Name",
    "Suggested Canonical Field",
    "Alternative Suggestions",
    "Detected Data Type",
    "Sample Values",
    "AI / Deterministic Explanation",
    "Recommendation Status",
    "Customer Decision",
    "Corrected Canonical Field",
    "Customer Comments",
    "Required / Optional",
    "Reference Checksum",
)

# Style indices in generated xl/styles.xml
_STYLE_DEFAULT = 0
_STYLE_HEADER = 1
_STYLE_LOCKED = 2
_STYLE_UNLOCKED = 3
_STYLE_TITLE = 4


def _safe_inline_cell(ref: str, value: str, *, style: int = _STYLE_LOCKED) -> str:
    clean = sanitize_spreadsheet_cell(value)
    xml_text = escape(clean)
    return f'<c r="{ref}" t="inlineStr" s="{style}"><is><t>{xml_text}</t></is></c>'


def _build_styles_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="3">'
        '<font><sz val="10"/><name val="Calibri"/></font>'
        '<font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
        '<font><b/><sz val="13"/><color rgb="FF1F4E79"/><name val="Calibri"/></font>'
        "</fonts>"
        '<fills count="5">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF1F4E79"/></patternFill></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFF2F2F2"/></patternFill></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFFFF9DB"/></patternFill></fill>'
        "</fills>"
        '<borders count="2">'
        "<border><left/><right/><top/><bottom/><diagonal/></border>"
        '<border><left style="thin"/><right style="thin"/><top style="thin"/>'
        '<bottom style="thin"/><diagonal/></border>'
        "</borders>"
        '<cellStyleXfs count="1">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="5">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" '
        'applyFill="1" applyBorder="1" applyAlignment="1">'
        '<alignment wrapText="1" vertical="center"/>'
        '<protection locked="1"/></xf>'
        '<xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFill="1" '
        'applyBorder="1" applyAlignment="1" applyProtection="1">'
        '<alignment wrapText="1" vertical="top"/>'
        '<protection locked="1"/></xf>'
        '<xf numFmtId="0" fontId="0" fillId="4" borderId="1" xfId="0" applyFill="1" '
        'applyBorder="1" applyAlignment="1" applyProtection="1">'
        '<alignment wrapText="1" vertical="top"/>'
        '<protection locked="0"/></xf>'
        '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
        "</cellXfs>"
        "</styleSheet>"
    )


def _sheet_xml(
    rows: Sequence[Sequence[str]],
    *,
    col_widths: Sequence[int] | None = None,
    unlocked_cols_1based: frozenset[int] = frozenset(),
    header_row_1based: int | None = 1,
    freeze_top: bool = True,
    protect: bool = False,
    data_validations: Sequence[str] = (),
) -> str:
    cols_xml = ""
    if col_widths:
        parts = [
            f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
            for i, w in enumerate(col_widths, start=1)
        ]
        cols_xml = f"<cols>{''.join(parts)}</cols>"

    views_xml = (
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        "</sheetView></sheetViews>"
        if freeze_top
        else ""
    )

    row_xmls: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        cells: list[str] = []
        for c_idx, val in enumerate(row, start=1):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if header_row_1based is not None and r_idx == header_row_1based:
                style = _STYLE_HEADER
            elif c_idx in unlocked_cols_1based and r_idx > (header_row_1based or 0):
                style = _STYLE_UNLOCKED
            elif r_idx == 1 and header_row_1based is None:
                style = _STYLE_TITLE
            else:
                style = _STYLE_LOCKED
            cells.append(_safe_inline_cell(ref, val, style=style))
        row_xmls.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    # UX protection only (never rely on Excel sheetProtection as a security boundary).
    prot_xml = (
        '<sheetProtection sheet="1" objects="1" scenarios="1" '
        'selectLockedCells="1" selectUnlockedCells="1"/>'
        if protect
        else ""
    )
    dv_xml = (
        f'<dataValidations count="{len(data_validations)}">'
        f"{''.join(data_validations)}</dataValidations>"
        if data_validations
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"{views_xml}{cols_xml}"
        f'<sheetData>{"".join(row_xmls)}</sheetData>'
        f"{prot_xml}{dv_xml}"
        "</worksheet>"
    )


def export_mapping_workbook(
    request: MappingRequest,
    output_path: Path,
) -> Path:
    """Export a 5-sheet (+ hidden _Metadata) professional Excel Customer Mapping Workbook."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Sheet 1: Instructions
    instructions_rows = [
        ["Workora — Customer Column Mapping Review Workbook", ""],
        ["", ""],
        ["Mapping Request ID", request.request_id],
        ["Schema Fingerprint", request.schema_fingerprint],
        ["Template Version", request.template_version],
        ["Source File", request.source_filename],
        ["Source Worksheet", request.worksheet_name or "(default)"],
        ["", ""],
        [
            "1. Purpose",
            "Review how Workora proposes mapping each source column to standard target fields.",
        ],
        [
            "2. APPROVE",
            "Set Customer Decision = APPROVE if the suggested canonical field is correct.",
        ],
        [
            "3. REJECT",
            "Set Customer Decision = REJECT if the column should NOT map to the suggestion.",
        ],
        [
            "4. CORRECT",
            "Set Customer Decision = CORRECT and pick the field in 'Corrected Canonical Field'.",
        ],
        [
            "5. NEEDS_CLARIFICATION",
            "Set NEEDS_CLARIFICATION and add a question in 'Customer Comments'.",
        ],
        [
            "6. Do Not Edit Reference Columns",
            "Columns A-J, N, and O are locked reference data. Tampering fails import validation.",
        ],
        [
            "7. Returning Workbook",
            "Save as .xlsx (never .xlsm) and return to Workora for validated import.",
        ],
        [
            "Security Notice",
            "Worksheet protection prevents accidental edits only (NOT a security boundary).",
        ],
    ]

    # Sheet 2: Mapping Review
    review_rows: list[list[str]] = [list(REVIEW_HEADERS)]
    for entry in request.entries:
        chk = entry.reference_checksum or entry.compute_reference_checksum()
        review_rows.append(
            [
                entry.mapping_id,
                entry.source_filename,
                entry.worksheet_name,
                entry.original_column,
                entry.suggested_canonical_field or "",
                ", ".join(entry.alternative_suggestions),
                entry.detected_type.value,
                ", ".join(entry.sample_values),
                entry.explanation,
                entry.status.value,
                entry.customer_decision.value if entry.customer_decision else "",
                entry.corrected_canonical_field or "",
                entry.customer_comments,
                "REQUIRED" if entry.is_required else "OPTIONAL",
                chk,
            ]
        )

    last_review_row = max(2, len(review_rows))
    last_canon_row = max(2, len(request.canonical_fields) + 1)
    dv_decision = (
        '<dataValidation type="list" allowBlank="1" showErrorMessage="1" '
        f'sqref="K2:K{last_review_row}">'
        '<formula1>"APPROVE,REJECT,CORRECT,NEEDS_CLARIFICATION"</formula1>'
        "</dataValidation>"
    )
    dv_canon = (
        '<dataValidation type="list" allowBlank="1" showErrorMessage="1" '
        f'sqref="L2:L{last_review_row}">'
        f"<formula1>'Canonical Field Definitions'!$A$2:$A${last_canon_row}</formula1>"
        "</dataValidation>"
    )

    # Sheet 3: Unmapped Columns
    unmapped_rows: list[list[str]] = [
        [
            "Mapping ID",
            "Source Filename",
            "Source Worksheet",
            "Original Column Name",
            "Detected Data Type",
            "Reason",
        ]
    ]
    for entry in request.unmapped_entries:
        unmapped_rows.append(
            [
                entry.mapping_id,
                entry.source_filename,
                entry.worksheet_name,
                entry.original_column,
                entry.detected_type.value,
                entry.decision_reason,
            ]
        )

    # Sheet 4: Canonical Field Definitions
    canon_rows: list[list[str]] = [
        [
            "Canonical Field",
            "Business Description",
            "Expected Data Type",
            "Required / Optional",
            "Known Aliases",
        ]
    ]
    for cf in request.canonical_fields:
        canon_rows.append(
            [
                str(cf.get("name", "")),
                str(cf.get("description", "")),
                str(cf.get("expected_type", "UNKNOWN")),
                "REQUIRED" if cf.get("required") else "OPTIONAL",
                ", ".join(str(a) for a in cf.get("aliases", ())),
            ]
        )

    # Sheet 5: Change Summary
    status_counts: dict[str, int] = {}
    for entry in request.entries:
        status_counts[entry.status.value] = status_counts.get(entry.status.value, 0) + 1
    summary_rows: list[list[str]] = [
        ["Metric", "Value"],
        ["Mapping Request ID", request.request_id],
        ["Schema Fingerprint", request.schema_fingerprint],
        ["Template Version", request.template_version],
        ["Total Columns", str(len(request.entries))],
        ["AUTO_APPROVED", str(status_counts.get("AUTO_APPROVED", 0))],
        ["CUSTOMER_APPROVED", str(status_counts.get("CUSTOMER_APPROVED", 0))],
        ["OPERATOR_APPROVED", str(status_counts.get("OPERATOR_APPROVED", 0))],
        ["REVIEW_REQUIRED", str(status_counts.get("REVIEW_REQUIRED", 0))],
        ["INCOMPATIBLE", str(status_counts.get("INCOMPATIBLE", 0))],
        ["REJECTED", str(status_counts.get("REJECTED", 0))],
        ["UNMAPPED", str(status_counts.get("UNMAPPED", 0))],
        ["AI Status", request.ai_status],
        ["Can Proceed To Consolidation", "YES" if request.can_proceed_to_consolidation else "NO"],
    ]

    # Hidden integrity sheet
    meta_rows: list[list[str]] = [
        ["key", "value"],
        ["mapping_request_id", request.request_id],
        ["schema_fingerprint", request.schema_fingerprint],
        ["template_version", request.template_version],
        ["tenant_id", request.tenant_id],
        ["customer_ref", request.customer_ref],
        ["source_filename", request.source_filename],
        ["worksheet_name", request.worksheet_name],
        ["mapping_version", str(request.mapping_version)],
    ]

    sheets: list[tuple[str, str, str]] = [
        (
            "Instructions",
            "visible",
            _sheet_xml(
                instructions_rows,
                col_widths=(28, 76),
                header_row_1based=None,
                freeze_top=False,
            ),
        ),
        (
            "Mapping Review",
            "visible",
            _sheet_xml(
                review_rows,
                col_widths=(20, 22, 18, 22, 22, 24, 15, 24, 38, 18, 22, 24, 32, 16, 18),
                unlocked_cols_1based=frozenset({11, 12, 13}),
                header_row_1based=1,
                freeze_top=True,
                protect=True,
                data_validations=(dv_decision, dv_canon),
            ),
        ),
        (
            "Unmapped Columns",
            "visible",
            _sheet_xml(unmapped_rows, col_widths=(20, 22, 18, 24, 16, 44), header_row_1based=1),
        ),
        (
            "Canonical Field Definitions",
            "visible",
            _sheet_xml(canon_rows, col_widths=(24, 48, 18, 16, 36), header_row_1based=1),
        ),
        (
            "Change Summary",
            "visible",
            _sheet_xml(summary_rows, col_widths=(32, 52), header_row_1based=1),
        ),
        (
            "_Metadata",
            "veryHidden",
            _sheet_xml(
                meta_rows,
                col_widths=(26, 56),
                header_row_1based=1,
                freeze_top=False,
                protect=True,
            ),
        ),
    ]

    overrides = [
        '<Override PartName="/xl/workbook.xml" '
        'ContentType='
        '"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    ]
    sheet_nodes: list[str] = []
    rel_nodes: list[str] = [
        '<Relationship Id="rIdStyles" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    ]
    for idx, (name, state, _xml) in enumerate(sheets, start=1):
        overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            "ContentType="
            '"application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        sheet_nodes.append(
            f'<sheet name="{escape(name)}" sheetId="{idx}" state="{state}" r:id="rId{idx}"/>'
        )
        rel_nodes.append(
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
        f"{''.join(overrides)}</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{''.join(sheet_nodes)}</sheets></workbook>"
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{''.join(rel_nodes)}</Relationships>"
    )

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=output_path.parent, prefix=".ismwb_", suffix=".xlsx", delete=False
        ) as fh:
            tmp_path = Path(fh.name)
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", root_rels)
            zf.writestr("xl/workbook.xml", workbook_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
            zf.writestr("xl/styles.xml", _build_styles_xml())
            for idx, (_name, _state, xml_body) in enumerate(sheets, start=1):
                zf.writestr(f"xl/worksheets/sheet{idx}.xml", xml_body)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, output_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return output_path


def _default_workbook_limits() -> LimitsConfig:
    return LimitsConfig(
        max_file_size_bytes=50 * 1024 * 1024,
        max_total_input_bytes=100 * 1024 * 1024,
        max_file_count=20,
        max_archive_entries=500,
        max_archive_decompressed_bytes=100 * 1024 * 1024,
        max_archive_compression_ratio=50.0,
        max_archive_nesting_depth=2,
        max_temp_storage_bytes=200 * 1024 * 1024,
        execution_timeout_seconds=120,
        max_error_rate_percent=10.0,
        csv_chunk_size_rows=10_000,
    )


def import_mapping_workbook(
    workbook_path: Path,
    original_request: MappingRequest,
    *,
    canonical_fields: Sequence[CanonicalFieldSpec],
    actor_ref: str,
    actor_kind: ApprovalActorKind = ApprovalActorKind.CUSTOMER,
    limits: LimitsConfig | None = None,
) -> WorkbookImportResult:
    """Safely validate and apply decisions from a returned Customer Mapping Workbook.

    Never executes macros or formulas. Rejects tampered metadata, unknown IDs,
    duplicate/conflicting decisions, invalid canonical fields, and type mismatches.
    """
    eff_limits = limits or _default_workbook_limits()
    issues: list[WorkbookValidationIssue] = []

    if not workbook_path.exists() or not workbook_path.is_file() or workbook_path.is_symlink():
        raise InputError(
            "Mapping workbook path does not exist or is a symlink.",
            code=ErrorCode.FILE_NOT_FOUND,
        )
    # Verify actual ZIP signature (never trust filename extension alone).
    with workbook_path.open("rb") as fh:
        magic = fh.read(4)
    if magic != b"PK\x03\x04":
        return WorkbookImportResult(
            valid=False,
            request=None,
            issues=(
                WorkbookValidationIssue(
                    code="INVALID_FORMAT",
                    severity="ERROR",
                    mapping_id=None,
                    column=None,
                    message="Returned file is not a valid XLSX OOXML ZIP workbook.",
                ),
            ),
            applied_decisions=0,
            rejected_count=0,
            needs_clarification_count=0,
            corrected_count=0,
            approved_count=0,
            quarantine_required=True,
            summary="Rejected: invalid workbook format.",
        )

    # Detect macros safely via ZIP member list without reading or executing VBA.
    with zipfile.ZipFile(workbook_path, "r") as zf:
        has_macros = any(n.lower().endswith("vbaproject.bin") for n in zf.namelist())

    # Hardened E3 Excel inspection (blocks XXE, zip bombs, path traversal, corruption).
    try:
        worksheets, val_results = inspect_excel(
            workbook_path,
            file_id=FileId.generate(),
            limits=eff_limits,
            options=IngestionOptions(),
            has_macros=has_macros,
        )
        blocking = [v for v in val_results if not v.can_continue]
        if blocking:
            return WorkbookImportResult(
                valid=False,
                request=None,
                issues=tuple(
                    WorkbookValidationIssue(
                        code=(v.error_code.value if v.error_code else "EXCEL_PARSE_ERROR"),
                        severity="ERROR",
                        mapping_id=None,
                        column=None,
                        message=v.message,
                    )
                    for v in blocking
                ),
                applied_decisions=0,
                rejected_count=0,
                needs_clarification_count=0,
                corrected_count=0,
                approved_count=0,
                quarantine_required=True,
                summary="Quarantined: workbook failed Excel validation.",
            )
    except (InputError, SecurityError) as exc:
        return WorkbookImportResult(
            valid=False,
            request=None,
            issues=(
                WorkbookValidationIssue(
                    code=exc.code.value,
                    severity="ERROR",
                    mapping_id=None,
                    column=None,
                    message=exc.message,
                ),
            ),
            applied_decisions=0,
            rejected_count=0,
            needs_clarification_count=0,
            corrected_count=0,
            approved_count=0,
            quarantine_required=True,
            summary=(
                "Quarantined: workbook failed security/integrity inspection "
                f"({exc.code.value})."
            ),
        )

    if has_macros:
        return WorkbookImportResult(
            valid=False,
            request=None,
            issues=(
                WorkbookValidationIssue(
                    code=ErrorCode.ACTIVE_CONTENT_DETECTED.value,
                    severity="ERROR",
                    mapping_id=None,
                    column=None,
                    message="Macro-enabled mapping workbooks (.xlsm/VBA) are strictly rejected.",
                ),
            ),
            applied_decisions=0,
            rejected_count=0,
            needs_clarification_count=0,
            corrected_count=0,
            approved_count=0,
            quarantine_required=True,
            summary="Quarantined: macro-enabled workbook rejected.",
        )

    sheet_names = {ws.name for ws in worksheets}
    for req_sheet in ("_Metadata", "Mapping Review"):
        if req_sheet not in sheet_names:
            issues.append(
                WorkbookValidationIssue(
                    code="MISSING_WORKSHEET",
                    severity="ERROR",
                    mapping_id=None,
                    column=None,
                    message=f"Workbook is missing required worksheet '{req_sheet}'.",
                )
            )
    if issues:
        return WorkbookImportResult(
            valid=False,
            request=None,
            issues=tuple(issues),
            applied_decisions=0,
            rejected_count=0,
            needs_clarification_count=0,
            corrected_count=0,
            approved_count=0,
            quarantine_required=True,
            summary="Rejected: missing required mapping workbook worksheets.",
        )

    # 1. Validate hidden _Metadata sheet.
    meta_map: dict[str, str] = {}
    for idx, row in enumerate(
        iter_excel_sheet_rows(workbook_path, sheet_name="_Metadata", limits=eff_limits)
    ):
        if idx == 0 or len(row) < 2:
            continue
        meta_map[row[0].strip()] = row[1].strip()

    if meta_map.get("mapping_request_id") != original_request.request_id:
        issues.append(
            WorkbookValidationIssue(
                code="REQUEST_ID_MISMATCH",
                severity="ERROR",
                mapping_id=None,
                column=None,
                message=(
                    f"Expected mapping_request_id '{original_request.request_id}', "
                    f"got '{meta_map.get('mapping_request_id', '')}'."
                ),
            )
        )
    if meta_map.get("template_version") != ISM_TEMPLATE_VERSION:
        issues.append(
            WorkbookValidationIssue(
                code="TEMPLATE_VERSION_MISMATCH",
                severity="ERROR",
                mapping_id=None,
                column=None,
                message=(
                    f"Expected template_version '{ISM_TEMPLATE_VERSION}', "
                    f"got '{meta_map.get('template_version', '')}'."
                ),
            )
        )
    if meta_map.get("schema_fingerprint") != original_request.schema_fingerprint:
        issues.append(
            WorkbookValidationIssue(
                code="SCHEMA_FINGERPRINT_MISMATCH",
                severity="ERROR",
                mapping_id=None,
                column=None,
                message="Schema fingerprint mismatch: source schema changed or workbook tampered.",
            )
        )

    # 2. Parse & validate Mapping Review rows.
    entries_by_id = {e.mapping_id: e for e in original_request.entries}
    canon_by_name = {c.name: c for c in canonical_fields}
    seen_ids: set[str] = set()
    parsed_decisions: dict[str, tuple[WorkbookDecisionValue | None, str, str]] = {}

    for r_idx, row in enumerate(
        iter_excel_sheet_rows(workbook_path, sheet_name="Mapping Review", limits=eff_limits)
    ):
        if r_idx == 0:
            continue
        if not row or all(not c.strip() for c in row):
            continue
        padded = list(row) + [""] * max(0, len(REVIEW_HEADERS) - len(row))
        mid = padded[0].strip()
        src_fn = padded[1].strip()
        src_ws = padded[2].strip()
        orig_col = padded[3].strip()
        sugg_field = padded[4].strip()
        raw_dec = padded[10].strip().upper()
        corrected = padded[11].strip()
        comments = padded[12].strip()
        ref_chk = padded[14].strip()

        if mid not in entries_by_id:
            issues.append(
                WorkbookValidationIssue(
                    code="UNKNOWN_MAPPING_ID",
                    severity="ERROR",
                    mapping_id=mid or None,
                    column=orig_col or None,
                    message=f"Unknown mapping ID '{mid}' at row {r_idx + 1}.",
                )
            )
            continue
        if mid in seen_ids:
            issues.append(
                WorkbookValidationIssue(
                    code="DUPLICATE_MAPPING_ID",
                    severity="ERROR",
                    mapping_id=mid,
                    column=orig_col,
                    message=f"Duplicate row for mapping ID '{mid}'.",
                )
            )
            continue
        seen_ids.add(mid)

        orig_entry = entries_by_id[mid]
        expected_chk = orig_entry.reference_checksum or orig_entry.compute_reference_checksum()
        # Strip optional formula-escape prefix added on export when comparing text.
        if (
            src_fn != sanitize_spreadsheet_cell(orig_entry.source_filename)
            or src_ws != sanitize_spreadsheet_cell(orig_entry.worksheet_name)
            or orig_col != sanitize_spreadsheet_cell(orig_entry.original_column)
            or sugg_field != sanitize_spreadsheet_cell(orig_entry.suggested_canonical_field or "")
            or ref_chk != expected_chk
        ):
            issues.append(
                WorkbookValidationIssue(
                    code="TAMPERED_REFERENCE_DATA",
                    severity="ERROR",
                    mapping_id=mid,
                    column=orig_col,
                    message=f"System-generated reference metadata altered for '{mid}'.",
                )
            )
            continue

        dec_enum: WorkbookDecisionValue | None = None
        if raw_dec:
            try:
                dec_enum = WorkbookDecisionValue(raw_dec)
            except ValueError:
                issues.append(
                    WorkbookValidationIssue(
                        code="INVALID_DECISION_VALUE",
                        severity="ERROR",
                        mapping_id=mid,
                        column=orig_entry.original_column,
                        message=f"Invalid Customer Decision '{raw_dec}'.",
                    )
                )
                continue

        if dec_enum is WorkbookDecisionValue.CORRECT:
            if not corrected or corrected not in canon_by_name:
                issues.append(
                    WorkbookValidationIssue(
                        code="INVALID_CANONICAL_FIELD",
                        severity="ERROR",
                        mapping_id=mid,
                        column=orig_entry.original_column,
                        message=f"CORRECT requires a valid canonical field, got '{corrected}'.",
                    )
                )
                continue
            target_spec = canon_by_name[corrected]
            if target_spec.expected_type is not None:
                tc = is_type_compatible(orig_entry.detected_type, target_spec.expected_type)
                if tc is False:
                    issues.append(
                        WorkbookValidationIssue(
                            code="DATA_TYPE_INCOMPATIBLE",
                            severity="ERROR",
                            mapping_id=mid,
                            column=orig_entry.original_column,
                            message=(
                                f"Column '{orig_entry.original_column}' "
                                f"({orig_entry.detected_type.value}) is incompatible with "
                                f"'{corrected}' ({target_spec.expected_type.value})."
                            ),
                        )
                    )
                    continue
        parsed_decisions[mid] = (dec_enum, corrected, comments)

    # Check missing mapping IDs.
    for mid, orig_entry in entries_by_id.items():
        if mid not in seen_ids:
            issues.append(
                WorkbookValidationIssue(
                    code="MISSING_MAPPING_ROW",
                    severity="ERROR",
                    mapping_id=mid,
                    column=orig_entry.original_column,
                    message=f"Expected mapping row '{mid}' is missing from workbook.",
                )
            )

    # Detect conflicting duplicate target assignments across approved/corrected entries.
    target_claims: dict[str, list[str]] = {}
    new_entries: list[IsmMappingEntry] = []
    audit_events: list[MappingAuditEvent] = list(original_request.audit_log)
    approved_count = 0
    rejected_count = 0
    clarify_count = 0
    corrected_count = 0
    applied_count = 0
    now = utc_now()

    for orig_entry in original_request.entries:
        dec_tuple = parsed_decisions.get(orig_entry.mapping_id)
        if dec_tuple is None:
            new_entries.append(orig_entry)
            continue
        dec_enum, corrected, comments = dec_tuple
        if dec_enum is None:
            if orig_entry.status in {
                IsmDecisionStatus.REVIEW_REQUIRED,
                IsmDecisionStatus.INCOMPATIBLE,
            }:
                issues.append(
                    WorkbookValidationIssue(
                        code="MISSING_DECISION",
                        severity="WARNING",
                        mapping_id=orig_entry.mapping_id,
                        column=orig_entry.original_column,
                        message=(
                            "No customer decision provided for pending "
                            f"'{orig_entry.original_column}'."
                        ),
                    )
                )
            new_entries.append(orig_entry)
            continue

        applied_count += 1
        new_status = orig_entry.status
        new_corrected = orig_entry.corrected_canonical_field
        reason = comments or f"Workbook decision {dec_enum.value}"

        if dec_enum is WorkbookDecisionValue.APPROVE:
            if orig_entry.suggested_canonical_field is None:
                issues.append(
                    WorkbookValidationIssue(
                        code="APPROVE_WITHOUT_SUGGESTION",
                        severity="ERROR",
                        mapping_id=orig_entry.mapping_id,
                        column=orig_entry.original_column,
                        message="Cannot APPROVE an unmapped column without using CORRECT.",
                    )
                )
                new_entries.append(orig_entry)
                continue
            target_spec_opt = canon_by_name.get(orig_entry.suggested_canonical_field)
            if (
                target_spec_opt is not None
                and target_spec_opt.expected_type is not None
                and is_type_compatible(orig_entry.detected_type, target_spec_opt.expected_type)
                is False
            ):
                issues.append(
                    WorkbookValidationIssue(
                        code="DATA_TYPE_INCOMPATIBLE",
                        severity="ERROR",
                        mapping_id=orig_entry.mapping_id,
                        column=orig_entry.original_column,
                        message=(
                            "Cannot APPROVE type-incompatible mapping for "
                            f"'{orig_entry.original_column}'."
                        ),
                    )
                )
                new_entries.append(orig_entry)
                continue
            new_status = (
                IsmDecisionStatus.CUSTOMER_APPROVED
                if actor_kind is ApprovalActorKind.CUSTOMER
                else IsmDecisionStatus.OPERATOR_APPROVED
            )
            approved_count += 1
        elif dec_enum is WorkbookDecisionValue.REJECT:
            new_status = IsmDecisionStatus.REJECTED
            new_corrected = None
            rejected_count += 1
        elif dec_enum is WorkbookDecisionValue.CORRECT:
            new_status = (
                IsmDecisionStatus.CUSTOMER_APPROVED
                if actor_kind is ApprovalActorKind.CUSTOMER
                else IsmDecisionStatus.OPERATOR_APPROVED
            )
            new_corrected = corrected
            corrected_count += 1
        elif dec_enum is WorkbookDecisionValue.NEEDS_CLARIFICATION:
            new_status = IsmDecisionStatus.REVIEW_REQUIRED
            clarify_count += 1

        eff_target = new_corrected or orig_entry.suggested_canonical_field
        if new_status in APPROVED_DECISION_STATUSES and eff_target:
            target_claims.setdefault(eff_target, []).append(orig_entry.original_column)

        updated_entry = IsmMappingEntry(
            mapping_id=orig_entry.mapping_id,
            source_filename=orig_entry.source_filename,
            worksheet_name=orig_entry.worksheet_name,
            original_column=orig_entry.original_column,
            normalised_column=orig_entry.normalised_column,
            detected_type=orig_entry.detected_type,
            sample_values=orig_entry.sample_values,
            suggested_canonical_field=orig_entry.suggested_canonical_field,
            alternative_suggestions=orig_entry.alternative_suggestions,
            method=orig_entry.method,
            explanation=orig_entry.explanation,
            supporting_evidence=orig_entry.supporting_evidence,
            conflicts=orig_entry.conflicts,
            status=new_status,
            decision_reason=reason,
            is_required=orig_entry.is_required,
            recommendation_score=orig_entry.recommendation_score,
            ai_recommendation=orig_entry.ai_recommendation,
            customer_decision=dec_enum,
            corrected_canonical_field=new_corrected,
            customer_comments=comments,
            decided_by=actor_ref,
            decided_at=now,
            mapping_version=orig_entry.mapping_version + 1,
            reference_checksum=(
                orig_entry.reference_checksum or orig_entry.compute_reference_checksum()
            ),
        )
        new_entries.append(updated_entry)
        audit_events.append(
            MappingAuditEvent(
                audit_id=new_audit_id(),
                mapping_id=orig_entry.mapping_id,
                timestamp=now,
                actor_kind=actor_kind,
                actor_ref=actor_ref,
                previous_field=orig_entry.effective_canonical_field,
                new_field=updated_entry.effective_canonical_field,
                previous_status=orig_entry.status,
                new_status=new_status,
                mapping_version=updated_entry.mapping_version,
                reason=reason,
            )
        )

    # Check conflicting duplicate canonical target claims.
    for target, cols in target_claims.items():
        if len(cols) > 1:
            issues.append(
                WorkbookValidationIssue(
                    code="CONFLICTING_MAPPING",
                    severity="ERROR",
                    mapping_id=None,
                    column=", ".join(cols),
                    message=(
                        f"Multiple approved columns ({cols}) map to canonical field '{target}'."
                    ),
                )
            )

    # Check mandatory canonical fields are mapped to an approved column.
    approved_targets = set(target_claims.keys())
    for cf in canonical_fields:
        if cf.required and cf.name not in approved_targets:
            issues.append(
                WorkbookValidationIssue(
                    code="MISSING_REQUIRED_FIELD",
                    severity="WARNING",
                    mapping_id=None,
                    column=cf.name,
                    message=f"Required canonical field '{cf.name}' is not yet mapped and approved.",
                )
            )

    has_errors = any(i.severity == "ERROR" for i in issues)
    if has_errors:
        return WorkbookImportResult(
            valid=False,
            request=None,
            issues=tuple(issues),
            applied_decisions=0,
            rejected_count=rejected_count,
            needs_clarification_count=clarify_count,
            corrected_count=corrected_count,
            approved_count=approved_count,
            quarantine_required=True,
            summary=(
                "Workbook import rejected with "
                f"{sum(1 for i in issues if i.severity == 'ERROR')} error(s)."
            ),
        )

    updated_req = MappingRequest(
        request_id=original_request.request_id,
        tenant_id=original_request.tenant_id,
        customer_ref=original_request.customer_ref,
        source_filename=original_request.source_filename,
        worksheet_name=original_request.worksheet_name,
        schema_fingerprint=original_request.schema_fingerprint,
        order_insensitive_fingerprint=original_request.order_insensitive_fingerprint,
        template_version=original_request.template_version,
        canonical_fields=original_request.canonical_fields,
        entries=tuple(new_entries),
        discovery=original_request.discovery,
        drift_report=original_request.drift_report,
        applied_profile_id=original_request.applied_profile_id,
        applied_profile_version=original_request.applied_profile_version,
        ai_status=original_request.ai_status,
        ai_warnings=original_request.ai_warnings,
        audit_log=tuple(audit_events),
        created_at=original_request.created_at,
        mapping_version=original_request.mapping_version + 1,
    )
    return WorkbookImportResult(
        valid=True,
        request=updated_req,
        issues=tuple(issues),
        applied_decisions=applied_count,
        rejected_count=rejected_count,
        needs_clarification_count=clarify_count,
        corrected_count=corrected_count,
        approved_count=approved_count,
        quarantine_required=False,
        summary=(
            f"Workbook imported cleanly: {applied_count} decision(s) applied "
            f"(approved={approved_count}, corrected={corrected_count}, "
            f"rejected={rejected_count}, clarification={clarify_count})."
        ),
    )
