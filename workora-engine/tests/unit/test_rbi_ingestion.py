"""Unit tests for RBI-1 formats, worksheet selection, validation, and streaming readers."""

from __future__ import annotations

import json
import zipfile
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, InputError, SecurityError
from workora_engine.core.status import JobStatus
from workora_engine.services.reporting import (
    RbiIngestionConfig,
    ReportingIngestionService,
    ReportingPeriod,
    SchemaDiscoveryStatus,
    SourceBusinessContext,
    SourceFormat,
    SourceInputSpec,
    SourceValidationStatus,
    WorksheetSelectionPolicy,
)

from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _build_xlsx(
    path: Path,
    sheets: list[tuple[str, str, list[list[str]]]],
    *,
    formula_cells: dict[tuple[str, int, int], tuple[str, str | None]] | None = None,
    include_vba_macro: bool = False,
) -> Path:
    """Create a real minimal OOXML XLSX/XLSM workbook using Python stdlib only."""
    formula_map = formula_cells or {}
    main_ct = (
        "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
        if include_vba_macro
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
    )
    overrides = [
        f'<Override PartName="/xl/workbook.xml" ContentType="{main_ct}"/>'
    ]
    for idx in range(1, len(sheets) + 1):
        overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.'
            'worksheet+xml"/>'
        )
    if include_vba_macro:
        overrides.append(
            '<Override PartName="/xl/vbaProject.bin" '
            'ContentType="application/vnd.ms-office.vbaProject"/>'
        )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(overrides)
        + "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    wb_sheets_xml = "".join(
        f'<sheet name="{escape(name)}" sheetId="{idx}" state="{escape(state)}" '
        f'r:id="rId{idx}"/>'
        for idx, (name, state, _rows) in enumerate(sheets, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets_xml}</sheets></workbook>"
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="rId{idx}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
            for idx in range(1, len(sheets) + 1)
        )
        + "</Relationships>"
    )

    def _col(col_1: int) -> str:
        s = ""
        n = col_1
        while n > 0:
            n, r = divmod(n - 1, 26)
            s = chr(ord("A") + r) + s
        return s

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        if include_vba_macro:
            zf.writestr("xl/vbaProject.bin", b"DUMMY_NEVER_EXECUTED_MACRO")
        for idx, (name, _state, rows) in enumerate(sheets, start=1):
            row_xml_parts: list[str] = []
            for r_idx, row in enumerate(rows, start=1):
                cells: list[str] = []
                for c_idx, val in enumerate(row, start=1):
                    ref = f"{_col(c_idx)}{r_idx}"
                    fspec = formula_map.get((name, r_idx, c_idx))
                    if fspec is not None:
                        expr, cached = fspec
                        v_tag = f"<v>{escape(cached)}</v>" if cached is not None else ""
                        cells.append(f'<c r="{ref}"><f>{escape(expr)}</f>{v_tag}</c>')
                    else:
                        cells.append(
                            f'<c r="{ref}" t="inlineStr"><is><t>{escape(val)}</t></is></c>'
                        )
                row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
            ws_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml_parts)}</sheetData></worksheet>'
            )
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", ws_xml)
    return path


def _make_service(
    tmp_path: Path, *, config: RbiIngestionConfig | None = None
) -> ReportingIngestionService:
    storage = TenantScopedStorageBackend(tmp_path / "workspace", _P181_CTX)
    return ReportingIngestionService(storage, config=config, tenant_context=_P181_CTX)


def test_ingest_csv_bom_multiline_semicolon_and_stream_chunks(tmp_path: Path) -> None:
    csv_path = tmp_path / "sales_jan.csv"
    content = (
        "\ufefforder_id;customer;notes;amount\r\n"
        '001;Acme;"Line 1\nLine 2";1250.50\r\n'
        "002;Globex;Standard;300.00\r\n"
    )
    csv_path.write_bytes(content.encode("utf-8"))
    svc = _make_service(tmp_path)
    ctx = SourceBusinessContext(
        source_system="ERP_EXPORT",
        business_description="January monthly sales extract",
        reporting_period=ReportingPeriod("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
        dataset_category="SALES",
        declared_currency="INR",
        declared_date_field="order_date",
        declared_identifier_fields=("order_id",),
        tags=(("region", "west"),),
    )
    res = svc.ingest_sources(
        [SourceInputSpec(path=csv_path, dataset_name="Sales", business_context=ctx)]
    )
    assert res.execution.status is JobStatus.COMPLETED
    src = res.sources[0]
    assert src.detected_format is SourceFormat.CSV
    assert src.validation_status is SourceValidationStatus.ACCEPTED
    assert src.schema_discovery_status is SchemaDiscoveryStatus.NOT_STARTED
    assert src.csv_metadata_summary is not None
    assert src.csv_metadata_summary["has_bom"] is True
    assert src.csv_metadata_summary["delimiter"] == ";"
    assert src.business_context.declared_currency == "INR"
    public = src.to_public_dict()
    assert "storage_key" not in public
    assert str(tmp_path) not in json.dumps(public)

    chunks = list(svc.open_source_records(src.source_id, chunk_size=1))
    assert len(chunks) == 2
    assert chunks[0].rows[0]["order_id"] == "001"
    assert chunks[0].rows[0]["notes"] == "Line 1\nLine 2"
    assert chunks[1].rows[0]["amount"] == "300.00"


def test_ingest_xlsx_multi_sheet_hidden_empty_formula_and_xlsm_no_exec(tmp_path: Path) -> None:
    wb1 = _build_xlsx(
        tmp_path / "regional_a.xlsx",
        [
            ("Summary", "visible", [["id", "total"], ["A1", "100"], ["A2", ""]]),
            ("HiddenNotes", "hidden", [["note"], ["internal"]]),
            ("EmptyTab", "visible", []),
        ],
        formula_cells={("Summary", 3, 2): ("SUM(B2:B2)", "100")},
    )
    wb2 = _build_xlsx(
        tmp_path / "regional_b.xlsm",
        [("Summary", "visible", [["id", "total"], ["B1", "250"]])],
        include_vba_macro=True,
    )
    svc = _make_service(tmp_path)
    res = svc.ingest_sources([SourceInputSpec(path=wb1), SourceInputSpec(path=wb2)])
    assert res.execution.status is JobStatus.COMPLETED_WITH_WARNINGS
    s1, s2 = res.sources
    assert s1.detected_format is SourceFormat.XLSX
    assert s2.detected_format is SourceFormat.XLSM
    assert s2.has_macros is True

    # Hidden & empty skipped by default; duplicate sheet name 'Summary' stays isolated by source_id.
    by_name_1 = {w.sheet_name: w for w in s1.worksheet_refs}
    assert by_name_1["Summary"].selected is True
    assert by_name_1["Summary"].formula_cell_count == 1
    assert by_name_1["HiddenNotes"].selected is False
    assert by_name_1["HiddenNotes"].selection_reason == "SKIPPED_HIDDEN"
    assert by_name_1["EmptyTab"].selected is False
    assert by_name_1["EmptyTab"].selection_reason == "SKIPPED_EMPTY"

    rows_1 = [
        r for c in svc.open_source_records(s1.source_id, sheet_name="Summary") for r in c.rows
    ]
    rows_2 = [
        r for c in svc.open_source_records(s2.source_id, sheet_name="Summary") for r in c.rows
    ]
    assert rows_1[0]["id"] == "A1"
    assert rows_2[0]["id"] == "B1"

    # Explicit include hidden & missing worksheet check.
    cfg_hidden = RbiIngestionConfig(
        worksheet_policy=WorksheetSelectionPolicy(include_hidden_sheets=True)
    )
    svc2 = _make_service(tmp_path / "h", config=cfg_hidden)
    r_inc = svc2.ingest_sources([SourceInputSpec(path=wb1)])
    assert any(
        w.sheet_name == "HiddenNotes" and w.selected for w in r_inc.sources[0].worksheet_refs
    )

    r_miss = svc.ingest_sources([SourceInputSpec(path=wb1, selected_sheets=("DoesNotExist",))])
    assert r_miss.sources[0].validation_status is SourceValidationStatus.REJECTED
    assert any(
        i.error_code is ErrorCode.MISSING_WORKSHEET for i in r_miss.sources[0].validation_issues
    )


def test_ingest_json_variants_and_jsonl_streaming(tmp_path: Path) -> None:
    arr_path = tmp_path / "orders.json"
    arr_path.write_text(
        json.dumps([{"id": "1", "meta": {"ch": "web"}, "amt": "10.00"}, {"id": "2", "amt": "20"}]),
        encoding="utf-8",
    )
    wrapped_path = tmp_path / "db_export.json"
    wrapped_path.write_text(
        json.dumps({"source_system": "pg_dump", "rows": [{"sku": "S1", "qty": 5}]}),
        encoding="utf-8",
    )
    jsonl_path = tmp_path / "events.jsonl"
    jsonl_path.write_text(
        '{"event":"a","n":1}\n\n{"event":"b","n":2}\n',
        encoding="utf-8",
    )
    svc = _make_service(tmp_path)
    res = svc.ingest_sources(
        [
            SourceInputSpec(path=arr_path),
            SourceInputSpec(path=wrapped_path, json_records_key="rows"),
            SourceInputSpec(path=jsonl_path),
        ]
    )
    assert res.execution.status is JobStatus.COMPLETED
    s_arr, s_wrap, s_jl = res.sources
    assert s_arr.detected_format is SourceFormat.JSON
    assert s_arr.json_metadata is not None and s_arr.json_metadata.record_count == 2
    assert s_arr.json_metadata.max_observed_depth == 3
    assert s_wrap.json_metadata is not None and s_wrap.json_metadata.records_key_path == "rows"
    assert s_jl.detected_format is SourceFormat.JSONL
    assert s_jl.json_metadata is not None
    assert s_jl.json_metadata.record_count == 2
    assert s_jl.json_metadata.empty_line_count == 1

    jl_rows = [r for c in svc.open_source_records(s_jl.source_id, chunk_size=1) for r in c.rows]
    assert [r["event"] for r in jl_rows] == ["a", "b"]


def test_validation_rejects_bad_formats_parquet_corrupt_encoding_json_limits(
    tmp_path: Path,
) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_bytes(b"")

    parquet_fake = tmp_path / "data.parquet"
    parquet_fake.write_bytes(b"PAR1\x00\x00\x00\x00PAR1")

    parquet_spoof = tmp_path / "spoof.parquet"
    parquet_spoof.write_text("a,b\n1,2\n", encoding="utf-8")

    corrupt_xlsx = tmp_path / "broken.xlsx"
    corrupt_xlsx.write_bytes(b"PK\x03\x04corrupted_not_a_zip")

    bad_json = tmp_path / "bad.json"
    bad_json.write_text('{"x": NaN}', encoding="utf-8")

    bad_jsonl = tmp_path / "bad.jsonl"
    bad_jsonl.write_text('{"ok":1}\nnot-json\n[1,2]\n', encoding="utf-8")

    bad_enc = tmp_path / "bad_enc.json"
    bad_enc.write_bytes(b'{"k":"\xff\xfe"}')

    no_hdr_csv = tmp_path / "nohdr.csv"
    no_hdr_csv.write_text(",,,\n", encoding="utf-8")

    wide_csv = tmp_path / "wide.csv"
    wide_csv.write_text("c1,c2,c3,c4\n1,2,3,4\n", encoding="utf-8")

    tall_csv = tmp_path / "tall.csv"
    tall_csv.write_text("c1\n1\n2\n3\n", encoding="utf-8")

    deep_json = tmp_path / "deep.json"
    deep_json.write_text('{"a":{"b":{"c":{"d":1}}}}', encoding="utf-8")

    cfg = RbiIngestionConfig(
        csv_max_rows=2,
        csv_max_columns=3,
        json_max_depth=3,
    )
    svc = _make_service(tmp_path, config=cfg)
    res = svc.ingest_sources(
        [
            SourceInputSpec(path=empty),
            SourceInputSpec(path=parquet_fake),
            SourceInputSpec(path=parquet_spoof),
            SourceInputSpec(path=corrupt_xlsx),
            SourceInputSpec(path=bad_json),
            SourceInputSpec(path=bad_jsonl),
            SourceInputSpec(path=bad_enc),
            SourceInputSpec(path=no_hdr_csv),
            SourceInputSpec(path=wide_csv),
            SourceInputSpec(path=tall_csv),
            SourceInputSpec(path=deep_json),
        ]
    )
    statuses = [s.validation_status for s in res.sources]
    codes = [
        [i.error_code for i in s.validation_issues if i.error_code is not None]
        for s in res.sources
    ]
    assert statuses[0] is SourceValidationStatus.REJECTED and ErrorCode.EMPTY_FILE in codes[0]
    assert statuses[1] is SourceValidationStatus.REJECTED
    assert ErrorCode.UNSUPPORTED_FORMAT in codes[1]
    assert statuses[2] is SourceValidationStatus.QUARANTINED
    assert ErrorCode.INVALID_FILE_SIGNATURE in codes[2]
    assert statuses[3] is SourceValidationStatus.REJECTED and ErrorCode.CORRUPTED_FILE in codes[3]
    assert statuses[4] is SourceValidationStatus.REJECTED and ErrorCode.JSON_PARSE_ERROR in codes[4]
    assert statuses[5] is SourceValidationStatus.REJECTED
    assert ErrorCode.JSONL_PARSE_ERROR in codes[5]
    assert statuses[6] is SourceValidationStatus.REJECTED and ErrorCode.INVALID_ENCODING in codes[6]
    assert statuses[7] is SourceValidationStatus.REJECTED
    assert statuses[8] is SourceValidationStatus.REJECTED
    assert ErrorCode.RESOURCE_LIMIT_EXCEEDED in codes[8]
    assert statuses[9] is SourceValidationStatus.REJECTED
    assert ErrorCode.RESOURCE_LIMIT_EXCEEDED in codes[9]
    assert statuses[10] is SourceValidationStatus.REJECTED
    assert ErrorCode.RESOURCE_LIMIT_EXCEEDED in codes[10]
    # Spoofed parquet must be isolated in quarantine storage.
    assert res.sources[2].quarantine_storage_key is not None

    # Allow malformed JSONL lines with warnings.
    svc_warn = _make_service(
        tmp_path / "allow_malformed",
        config=RbiIngestionConfig(jsonl_allow_malformed_lines=True),
    )
    r_jl = svc_warn.ingest_sources([SourceInputSpec(path=bad_jsonl)])
    assert r_jl.sources[0].validation_status is SourceValidationStatus.ACCEPTED_WITH_WARNINGS
    assert r_jl.sources[0].json_metadata is not None
    assert r_jl.sources[0].json_metadata.malformed_line_count == 2
    assert r_jl.sources[0].json_metadata.record_count == 1


def test_config_rejects_parquet_and_excessive_json_depth() -> None:
    with pytest.raises(InputError) as exc1:
        RbiIngestionConfig(allowed_formats=("csv", "parquet"))
    assert exc1.value.code is ErrorCode.UNSUPPORTED_FORMAT

    with pytest.raises(SecurityError) as exc2:
        RbiIngestionConfig(json_max_depth=999)
    assert exc2.value.code is ErrorCode.UNSAFE_CONFIGURATION


def test_security_rejects_symlink_and_traversal_and_enforces_limits(tmp_path: Path) -> None:
    real = tmp_path / "real.csv"
    real.write_text("a\n1\n", encoding="utf-8")
    link = tmp_path / "link.csv"
    link.symlink_to(real)

    svc = _make_service(
        tmp_path,
        config=RbiIngestionConfig(
            limits=LimitsConfig(
                max_file_size_bytes=1024,
                max_total_input_bytes=1024,
                max_file_count=1,
                max_archive_entries=50,
                max_archive_decompressed_bytes=4096,
                max_archive_compression_ratio=50.0,
                max_archive_nesting_depth=1,
                max_temp_storage_bytes=4096,
                execution_timeout_seconds=10,
                max_error_rate_percent=100.0,
                csv_chunk_size_rows=100,
            )
        ),
    )
    res = svc.ingest_sources(
        [
            SourceInputSpec(path=link),
            SourceInputSpec(path=tmp_path / "sub" / ".." / "real.csv"),
        ]
    )
    assert res.sources[0].validation_status is SourceValidationStatus.QUARANTINED
    assert res.sources[0].validation_issues[0].error_code is ErrorCode.PATH_TRAVERSAL_DETECTED
    assert res.sources[1].validation_issues[0].error_code is ErrorCode.FILE_LIMIT_EXCEEDED

    # Explicit traversal test with higher file count.
    svc2 = _make_service(tmp_path / "t2")
    r2 = svc2.ingest_sources([SourceInputSpec(path=tmp_path / "sub" / ".." / "real.csv")])
    assert r2.sources[0].validation_issues[0].error_code is ErrorCode.PATH_TRAVERSAL_DETECTED
    assert not r2.sources[0].storage_key
