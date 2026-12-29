"""Integration tests for ISM Excel Mapping Workbook export/import & E5 consolidation."""

from __future__ import annotations

import csv
import zipfile
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import DataError, ErrorCode
from workora_engine.ingestion import ingest_files
from workora_engine.schema import discover_schemas_from_ingestion
from workora_engine.schema.ism import (
    ApprovalActorKind,
    IntelligentSchemaMappingService,
    IsmApprovalPolicy,
    IsmDecisionStatus,
    MappingProfileStore,
)
from workora_engine.schema.models import CanonicalFieldSpec, InferredDataType
from workora_engine.services.data_processing import (
    ConsolidationConfig,
    FieldStandardisationConfig,
    OutputFormat,
    UnmappedColumnPolicy,
    consolidate_datasets,
)
from workora_engine.storage.local import LocalStorageBackend


def _limits() -> LimitsConfig:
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


def _canon() -> tuple[CanonicalFieldSpec, ...]:
    return (
        CanonicalFieldSpec(
            name="customer_id",
            description="Unique customer identifier",
            expected_type=InferredDataType.IDENTIFIER,
            required=True,
            aliases=("Customer Number",),
        ),
        CanonicalFieldSpec(
            name="invoice_date",
            description="Invoice issue date",
            expected_type=InferredDataType.DATE,
            required=True,
            aliases=("Billing Date",),
        ),
        CanonicalFieldSpec(
            name="invoice_amount",
            description="Total invoice value",
            expected_type=InferredDataType.DECIMAL,
            required=True,
            aliases=("Billed Value",),
        ),
        CanonicalFieldSpec(
            name="region",
            description="Sales region",
            expected_type=InferredDataType.TEXT,
            required=False,
        ),
    )


def _patch_sheet2_decisions(
    src_xlsx: Path,
    dst_xlsx: Path,
    edits_by_mid: dict[str, tuple[str, str, str]],
    *,
    tamper_meta: tuple[str, str] | None = None,
    duplicate_mid: str | None = None,
) -> None:
    """Rewrite sheet2 inline strings to simulate customer Excel edits safely."""
    import re

    with zipfile.ZipFile(src_xlsx, "r") as zin, zipfile.ZipFile(dst_xlsx, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet2.xml":
                text = data.decode("utf-8")
                row_matches = list(re.finditer(r'<row r="(\d+)">(.*?)</row>', text))
                new_rows: list[str] = []
                for rm in row_matches:
                    rnum = rm.group(1)
                    body = rm.group(2)
                    if rnum == "1":
                        new_rows.append(rm.group(0))
                        continue
                    mid_m = re.search(rf'<c r="A{rnum}"[^>]*><is><t>([^<]*)</t></is></c>', body)
                    mid = mid_m.group(1) if mid_m else ""
                    if mid in edits_by_mid:
                        dec, corr, comm = edits_by_mid[mid]
                        for col_let, new_val in (("K", dec), ("L", corr), ("M", comm)):
                            body = re.sub(
                                rf'(<c r="{col_let}{rnum}"[^>]*><is><t>)[^<]*(</t></is></c>)',
                                rf"\g<1>{escape(new_val)}\g<2>",
                                body,
                            )
                    row_xml = f'<row r="{rnum}">{body}</row>'
                    new_rows.append(row_xml)
                    if duplicate_mid and mid == duplicate_mid:
                        dup_body = re.sub(rf'r="([A-Z]+){rnum}"', r'r="\g<1>999"', body)
                        new_rows.append(f'<row r="999">{dup_body}</row>')
                text = re.sub(
                    r"<sheetData>.*</sheetData>",
                    f"<sheetData>{''.join(new_rows)}</sheetData>",
                    text,
                )
                data = text.encode("utf-8")
            elif tamper_meta and item.filename == "xl/worksheets/sheet6.xml":
                k, v = tamper_meta
                text = data.decode("utf-8")
                text = text.replace(f"<t>{k}</t>", f"<t>{k}</t>").replace(
                    "ismreq_", f"{v}_"
                )
                data = text.encode("utf-8")
            zout.writestr(item, data)


def test_workbook_export_import_rejections_and_e5_consolidation(tmp_path: Path) -> None:
    src_csv = tmp_path / "hetero_sales.csv"
    rows = [
        ["Cust_ID", "Inv_Date", "invoice_amount", "notes_col"],
        ["000101", "2026-01-10", "120.50", "=CMD|'calc'!A0"],
        ["000102", "2026-01-15", "200.25", "clean row"],
    ]
    with src_csv.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(rows)

    ws = tmp_path / "ws"
    storage = LocalStorageBackend(ws)
    ing = ingest_files([src_csv], limits=_limits(), storage=storage)
    schemas = discover_schemas_from_ingestion(ing, storage=storage, limits=_limits())
    assert len(schemas) == 1
    schema = schemas[0]

    svc = IntelligentSchemaMappingService(profile_store=MappingProfileStore(persist_dir=ws))
    req = svc.build_mapping_request(
        schema,
        _canon(),
        tenant_id="tenant_1",
        customer_ref="cust_1",
        policy=IsmApprovalPolicy(authorize_sample_values_in_workbook=True),
    )
    assert req.can_proceed_to_consolidation is False

    # Unresolved REVIEW_REQUIRED blocks E5 consolidation!
    with pytest.raises(DataError) as exc_blk:
        svc.prepare_e5_consolidation_source(
            file_metadata=ing.accepted_files[0], schema=schema, request=req
        )
    assert exc_blk.value.code is ErrorCode.SCHEMA_INCOMPATIBLE

    # Export 5-sheet (+ hidden _Metadata) Customer Mapping Workbook!
    wb_path = tmp_path / "mapping_review.xlsx"
    svc.export_workbook(req, wb_path)
    assert wb_path.exists()
    with zipfile.ZipFile(wb_path, "r") as zf:
        assert zf.testzip() is None
        wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
        for sheet_name in (
            "Instructions",
            "Mapping Review",
            "Unmapped Columns",
            "Canonical Field Definitions",
            "Change Summary",
            "_Metadata",
        ):
            assert sheet_name in wb_xml
        s2_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
        assert "APPROVE,REJECT,CORRECT,NEEDS_CLARIFICATION" in s2_xml
        assert "sheetProtection" in s2_xml
        assert "=CMD|" not in s2_xml or "'=CMD|" in s2_xml  # Formula injection never unescaped!

    # Invalid / hostile imports rejected & quarantined!
    bad_fmt = tmp_path / "bad.xlsx"
    bad_fmt.write_bytes(b"not-a-zip")
    res_bad = svc.import_workbook(bad_fmt, req, canonical_fields=_canon(), actor_ref="cust")
    assert res_bad.valid is False and res_bad.quarantine_required is True

    macro_wb = tmp_path / "macro.xlsx"
    with zipfile.ZipFile(wb_path, "r") as zin, zipfile.ZipFile(macro_wb, "w") as zout:
        for it in zin.infolist():
            zout.writestr(it, zin.read(it.filename))
        zout.writestr("xl/vbaProject.bin", b"INERT-VBA")
    res_mac = svc.import_workbook(macro_wb, req, canonical_fields=_canon(), actor_ref="cust")
    assert res_mac.valid is False and res_mac.issues[0].code == "ACTIVE_CONTENT_DETECTED"

    tampered = tmp_path / "tampered.xlsx"
    _patch_sheet2_decisions(wb_path, tampered, {}, tamper_meta=("mapping_request_id", "hacked"))
    res_tamp = svc.import_workbook(tampered, req, canonical_fields=_canon(), actor_ref="cust")
    assert res_tamp.valid is False
    assert any(i.code == "REQUEST_ID_MISMATCH" for i in res_tamp.issues)

    by_col = {e.original_column: e.mapping_id for e in req.entries}
    dup_wb = tmp_path / "dup.xlsx"
    _patch_sheet2_decisions(wb_path, dup_wb, {}, duplicate_mid=by_col["Cust_ID"])
    res_dup = svc.import_workbook(dup_wb, req, canonical_fields=_canon(), actor_ref="cust")
    assert res_dup.valid is False
    assert any(i.code == "DUPLICATE_MAPPING_ID" for i in res_dup.issues)

    # Conflicting two columns mapped to same canonical field -> rejected!
    conflict_wb = tmp_path / "conflict.xlsx"
    _patch_sheet2_decisions(
        wb_path,
        conflict_wb,
        {
            by_col["Cust_ID"]: ("APPROVE", "", "ok"),
            by_col["notes_col"]: ("CORRECT", "customer_id", "duplicate target"),
        },
    )
    res_conf = svc.import_workbook(conflict_wb, req, canonical_fields=_canon(), actor_ref="cust")
    assert res_conf.valid is False
    assert any(i.code == "CONFLICTING_MAPPING" for i in res_conf.issues)

    # Valid customer workbook completion -> import -> E5 consolidation!
    completed_wb = tmp_path / "completed.xlsx"
    _patch_sheet2_decisions(
        wb_path,
        completed_wb,
        {
            by_col["Cust_ID"]: ("APPROVE", "", "Confirmed customer id"),
            by_col["Inv_Date"]: ("CORRECT", "invoice_date", "Invoice issue date"),
            by_col["notes_col"]: ("REJECT", "", "Keep separate as unmapped notes"),
        },
    )
    imp = svc.import_workbook(
        completed_wb,
        req,
        canonical_fields=_canon(),
        actor_ref="cust_finance_mgr",
        actor_kind=ApprovalActorKind.CUSTOMER,
    )
    assert imp.valid is True, imp.issues
    assert imp.request is not None
    assert imp.approved_count == 1
    assert imp.corrected_count == 1
    assert imp.rejected_count == 1
    assert imp.request.can_proceed_to_consolidation is True

    # Promote approved profile & run E5 consolidation!
    prof = svc.approve_and_save_profile(
        imp.request, approved_by="cust_finance_mgr", source_system="sales_csv"
    )
    assert prof.mapping_version == 1

    cons_src = svc.prepare_e5_consolidation_source(
        file_metadata=ing.accepted_files[0],
        schema=schema,
        request=imp.request,
    )
    cons_cfg = ConsolidationConfig(
        canonical_column_order=("customer_id", "invoice_date", "invoice_amount"),
        field_configs={
            "customer_id": FieldStandardisationConfig(
                "customer_id", InferredDataType.IDENTIFIER, required=True
            ),
            "invoice_date": FieldStandardisationConfig(
                "invoice_date", InferredDataType.DATE, required=True
            ),
            "invoice_amount": FieldStandardisationConfig(
                "invoice_amount", InferredDataType.DECIMAL, required=True
            ),
        },
        unmapped_policy=UnmappedColumnPolicy.RETAIN_SEPARATE,
        output_formats=(OutputFormat.CSV,),
    )
    cons_res = consolidate_datasets([cons_src], cons_cfg, limits=_limits(), storage=storage)
    assert cons_res.output_record_count == 2
    assert cons_res.reconciliation_ok is True
    out_csv_path = storage.root_dir / next(
        a.storage_key for a in cons_res.output_artifacts if "consolidated.csv" in a.storage_key
    )
    out_rows = list(csv.DictReader(out_csv_path.open(encoding="utf-8")))
    assert out_rows[0]["customer_id"] == "000101"  # Leading zero preserved!
    total = sum((Decimal(r["invoice_amount"]) for r in out_rows), Decimal("0"))
    assert total == Decimal("320.75")
    # Unmapped notes preserved separately!
    assert any("unmapped_columns.csv" in a.storage_key for a in cons_res.output_artifacts)

    # Check approved entries kept full lineage in MappingRequest.
    by_final = {e.original_column: e.status for e in imp.request.entries}
    assert by_final["Cust_ID"] is IsmDecisionStatus.CUSTOMER_APPROVED
    assert by_final["Inv_Date"] is IsmDecisionStatus.CUSTOMER_APPROVED
    assert by_final["notes_col"] is IsmDecisionStatus.REJECTED


def test_large_heterogeneous_dataset_5000_rows(tmp_path: Path) -> None:
    p = tmp_path / "large_hetero.csv"
    with p.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["Customer Number", "Billing Date", "Billed Value", "Region"])
        for i in range(5_000):
            w.writerow([f"{i:06d}", f"2026-01-{(i % 28) + 1:02d}", f"{(i % 50) + 1}.50", "North"])

    ws = tmp_path / "ws"
    storage = LocalStorageBackend(ws)
    ing = ingest_files([p], limits=_limits(), storage=storage)
    schema = discover_schemas_from_ingestion(ing, storage=storage, limits=_limits())[0]
    svc = IntelligentSchemaMappingService()
    req = svc.build_mapping_request(schema, _canon(), tenant_id="t1", customer_ref="c1")
    # Exact/normalised/alias matches auto-approve cleanly on all 4 columns!
    assert req.can_proceed_to_consolidation is True
    assert all(e.status is IsmDecisionStatus.AUTO_APPROVED for e in req.entries)
