"""ISM Integration Audit Tests — Part 3 (Mapping Accuracy) & Part 4 (Workbook Round-Trip).

Tests tricky business-column disambiguation cases and multi-round customer workbook
clarification/re-export/import/audit/E5 consumption. Zero weakened assertions.
"""

from __future__ import annotations

import csv
import re
import zipfile
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from workora_engine.core.config import LimitsConfig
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
from workora_engine.schema.profiler import discover_schema_from_rows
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


def _audit_canon() -> tuple[CanonicalFieldSpec, ...]:
    return (
        CanonicalFieldSpec(
            name="customer_id",
            description="Customer master ID",
            expected_type=InferredDataType.IDENTIFIER,
            required=True,
        ),
        CanonicalFieldSpec(
            name="account_number",
            description="GL/Bank account number",
            expected_type=InferredDataType.IDENTIFIER,
        ),
        CanonicalFieldSpec(
            name="client_reference",
            description="External client ref",
            expected_type=InferredDataType.IDENTIFIER,
        ),
        CanonicalFieldSpec(
            name="gross_amount",
            description="Gross amount incl tax",
            expected_type=InferredDataType.DECIMAL,
        ),
        CanonicalFieldSpec(
            name="net_amount",
            description="Net amount excl tax",
            expected_type=InferredDataType.DECIMAL,
        ),
        CanonicalFieldSpec(
            name="debit_amount",
            description="Debit posting amount",
            expected_type=InferredDataType.DECIMAL,
        ),
        CanonicalFieldSpec(
            name="credit_amount",
            description="Credit posting amount",
            expected_type=InferredDataType.DECIMAL,
        ),
        CanonicalFieldSpec(
            name="invoice_date",
            description="Invoice issue date",
            expected_type=InferredDataType.DATE,
            required=True,
        ),
        CanonicalFieldSpec(
            name="transaction_date",
            description="Txn posting date",
            expected_type=InferredDataType.DATE,
        ),
        CanonicalFieldSpec(
            name="product_code",
            description="Internal product code",
            expected_type=InferredDataType.IDENTIFIER,
        ),
        CanonicalFieldSpec(
            name="sku",
            description="Stock keeping unit",
            expected_type=InferredDataType.IDENTIFIER,
        ),
        CanonicalFieldSpec(
            name="total_amount",
            description="Final billed total",
            expected_type=InferredDataType.DECIMAL,
            required=True,
        ),
    )


def _edit_workbook(
    src_xlsx: Path,
    dst_xlsx: Path,
    edits_by_col: dict[str, tuple[str, str, str]],
    *,
    extra_unknown_row: bool = False,
    duplicate_col: str | None = None,
) -> None:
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
                    col_m = re.search(rf'<c r="D{rnum}"[^>]*><is><t>([^<]*)</t></is></c>', body)
                    orig_col = col_m.group(1) if col_m else ""
                    if orig_col in edits_by_col:
                        dec, corr, comm = edits_by_col[orig_col]
                        for clet, val in (("K", dec), ("L", corr), ("M", comm)):
                            body = re.sub(
                                rf'(<c r="{clet}{rnum}"[^>]*><is><t>)[^<]*(</t></is></c>)',
                                rf"\g<1>{escape(val)}\g<2>",
                                body,
                            )
                    new_rows.append(f'<row r="{rnum}">{body}</row>')
                    if duplicate_col and orig_col == duplicate_col:
                        dup_body = re.sub(rf'r="([A-Z]+){rnum}"', r'r="\g<1>998"', body)
                        new_rows.append(f'<row r="998">{dup_body}</row>')
                if extra_unknown_row:
                    unk = (
                        '<row r="999">'
                        '<c r="A999" t="inlineStr" s="2"><is><t>ismap_UNKNOWN9999</t></is></c>'
                        '<c r="D999" t="inlineStr" s="2"><is><t>mystery_col</t></is></c>'
                        '<c r="K999" t="inlineStr" s="3"><is><t>APPROVE</t></is></c>'
                        "</row>"
                    )
                    new_rows.append(unk)
                text = re.sub(
                    r"<sheetData>.*</sheetData>",
                    f"<sheetData>{''.join(new_rows)}</sheetData>",
                    text,
                )
                data = text.encode("utf-8")
            zout.writestr(item, data)


def test_part3_tricky_semantic_pairs_never_auto_approve_unsafely() -> None:
    """Part 3: Verify unsafe semantic equivalences are NEVER AUTO_APPROVED."""
    svc = IntelligentSchemaMappingService()
    cases = [
        # (source_col, rows, forbidden_auto_target)
        ("Customer Number", [["00101"], ["00102"]], "client_reference"),
        ("Gross Amount", [["100.00"], ["200.00"]], "net_amount"),
        ("Invoice Date", [["2026-01-10"], ["2026-01-12"]], "transaction_date"),
        ("Product Code", [["P001"], ["P002"]], "sku"),
        ("Account Number", [["00101"], ["00102"]], "customer_id"),
        ("Debit Amount", [["50.00"], ["75.00"]], "credit_amount"),
        # Identical numeric patterns, totally different business names.
        ("metric_alpha", [["100.00"], ["200.00"]], "total_amount"),
        # Similar column name, different business meaning (tax_amount vs total_amount).
        ("Tax Amount", [["10.00"], ["20.00"]], "total_amount"),
        # Overlapping value pattern (both ISO dates), different meaning.
        ("Delivery Date", [["2026-01-10"], ["2026-01-12"]], "invoice_date"),
    ]
    for src_col, rows, forbidden_target in cases:
        schema = discover_schema_from_rows(
            [[src_col], *rows],
            source_filename=f"{src_col}.csv",
            source_format="csv",
        )
        req = svc.build_mapping_request(
            schema, _audit_canon(), tenant_id="t_audit", customer_ref="c_audit"
        )
        entry = req.entries[0]
        if entry.status is IsmDecisionStatus.AUTO_APPROVED:
            assert entry.suggested_canonical_field != forbidden_target, (
                f"UNSAFE AUTO_APPROVE: '{src_col}' auto-approved to '{forbidden_target}'!"
            )


def test_part3_customer_number_vs_client_ref_and_product_code_vs_sku_strict() -> None:
    """Part 3 deeper probe: verify exact behaviour against minimal overlapping canon."""
    svc = IntelligentSchemaMappingService()
    # Even when ONLY client_reference exists (customer_id absent), Customer Number must NOT
    # auto-approve to client_reference!
    s1 = discover_schema_from_rows(
        [["Customer Number"], ["00101"], ["00102"]],
        source_filename="c.csv",
        source_format="csv",
    )
    req1 = svc.build_mapping_request(
        s1,
        (
            CanonicalFieldSpec(
                name="client_reference",
                description="Client ref",
                expected_type=InferredDataType.IDENTIFIER,
            ),
        ),
        tenant_id="t1",
        customer_ref="c1",
    )
    assert req1.entries[0].status is not IsmDecisionStatus.AUTO_APPROVED

    # Even when ONLY sku exists, Product Code must NOT auto-approve to sku!
    s2 = discover_schema_from_rows(
        [["Product Code"], ["P001"], ["P002"]],
        source_filename="p.csv",
        source_format="csv",
    )
    req2 = svc.build_mapping_request(
        s2,
        (
            CanonicalFieldSpec(
                name="sku",
                description="SKU",
                expected_type=InferredDataType.IDENTIFIER,
            ),
        ),
        tenant_id="t1",
        customer_ref="c1",
    )
    assert req2.entries[0].status is not IsmDecisionStatus.AUTO_APPROVED

    # Even when ONLY transaction_date exists, Invoice Date must NOT auto-approve!
    s3 = discover_schema_from_rows(
        [["Invoice Date"], ["2026-01-10"]],
        source_filename="d.csv",
        source_format="csv",
    )
    req3 = svc.build_mapping_request(
        s3,
        (
            CanonicalFieldSpec(
                name="transaction_date",
                description="Txn date",
                expected_type=InferredDataType.DATE,
            ),
        ),
        tenant_id="t1",
        customer_ref="c1",
    )
    assert req3.entries[0].status is not IsmDecisionStatus.AUTO_APPROVED


def test_part4_multi_round_workbook_clarification_reexport_audit_and_e5(tmp_path: Path) -> None:
    """Part 4: Export -> invalid/dup/unknown rejected -> clarify -> re-export -> approve -> E5."""
    src_csv = tmp_path / "sales_audit.csv"
    with src_csv.open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(
            [
                ["Cust_ID", "Inv_Date", "Billed_Val"],
                ["000501", "2026-02-01", "150.25"],
                ["000502", "2026-02-02", "249.75"],
            ]
        )
    ws = tmp_path / "ws"
    storage = LocalStorageBackend(ws)
    ing = ingest_files([src_csv], limits=_limits(), storage=storage)
    schema = discover_schemas_from_ingestion(ing, storage=storage, limits=_limits())[0]
    canon = (
        CanonicalFieldSpec(
            name="customer_id",
            description="Customer ID",
            expected_type=InferredDataType.IDENTIFIER,
            required=True,
        ),
        CanonicalFieldSpec(
            name="invoice_date",
            description="Invoice Date",
            expected_type=InferredDataType.DATE,
            required=True,
        ),
        CanonicalFieldSpec(
            name="total_amount",
            description="Total Amount",
            expected_type=InferredDataType.DECIMAL,
            required=True,
        ),
    )
    svc = IntelligentSchemaMappingService(profile_store=MappingProfileStore(persist_dir=ws))
    req = svc.build_mapping_request(
        schema,
        canon,
        tenant_id="t_part4",
        customer_ref="c_part4",
        policy=IsmApprovalPolicy(authorize_sample_values_in_workbook=True),
    )
    wb_v1 = tmp_path / "wb_v1.xlsx"
    svc.export_workbook(req, wb_v1)

    # 1. Invalid decision rejected.
    wb_bad_dec = tmp_path / "wb_bad_dec.xlsx"
    _edit_workbook(wb_v1, wb_bad_dec, {"Cust_ID": ("MAYBE", "", "unsure")})
    res_bad = svc.import_workbook(wb_bad_dec, req, canonical_fields=canon, actor_ref="cust")
    assert res_bad.valid is False
    assert any(i.code == "INVALID_DECISION_VALUE" for i in res_bad.issues)

    # 2. Duplicate decision row rejected.
    wb_dup = tmp_path / "wb_dup.xlsx"
    _edit_workbook(wb_v1, wb_dup, {}, duplicate_col="Cust_ID")
    res_dup = svc.import_workbook(wb_dup, req, canonical_fields=canon, actor_ref="cust")
    assert res_dup.valid is False
    assert any(i.code == "DUPLICATE_MAPPING_ID" for i in res_dup.issues)

    # 3. Unknown mapping/column row rejected.
    wb_unk = tmp_path / "wb_unk.xlsx"
    _edit_workbook(wb_v1, wb_unk, {}, extra_unknown_row=True)
    res_unk = svc.import_workbook(wb_unk, req, canonical_fields=canon, actor_ref="cust")
    assert res_unk.valid is False
    assert any(i.code == "UNKNOWN_MAPPING_ID" for i in res_unk.issues)

    # 4. Round 1: Customer approves Cust_ID, asks clarification on Inv_Date, corrects Billed_Val.
    wb_r1 = tmp_path / "wb_r1.xlsx"
    _edit_workbook(
        wb_v1,
        wb_r1,
        {
            "Cust_ID": ("APPROVE", "", "Confirmed customer id"),
            "Inv_Date": ("NEEDS_CLARIFICATION", "", "Is this issue date or posting date?"),
            "Billed_Val": ("CORRECT", "total_amount", "Total billed incl tax"),
        },
    )
    imp_r1 = svc.import_workbook(
        wb_r1,
        req,
        canonical_fields=canon,
        actor_ref="cust_r1",
        actor_kind=ApprovalActorKind.CUSTOMER,
    )
    assert imp_r1.valid is True and imp_r1.request is not None
    assert imp_r1.needs_clarification_count == 1
    assert imp_r1.request.can_proceed_to_consolidation is False

    # 5. Re-export workbook after clarification & confirm previous decisions preserved!
    wb_v2 = tmp_path / "wb_v2.xlsx"
    svc.export_workbook(imp_r1.request, wb_v2)
    with zipfile.ZipFile(wb_v2, "r") as zf:
        s2_v2 = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
        assert "NEEDS_CLARIFICATION" in s2_v2
        assert "Confirmed customer id" in s2_v2

    # 6. Round 2: Resolve clarification via re-exported workbook & verify full audit history!
    wb_r2 = tmp_path / "wb_r2.xlsx"
    _edit_workbook(
        wb_v2,
        wb_r2,
        {"Inv_Date": ("CORRECT", "invoice_date", "Confirmed invoice issue date")},
    )
    imp_r2 = svc.import_workbook(
        wb_r2,
        imp_r1.request,
        canonical_fields=canon,
        actor_ref="cust_r2",
        actor_kind=ApprovalActorKind.CUSTOMER,
    )
    assert imp_r2.valid is True and imp_r2.request is not None
    assert imp_r2.request.can_proceed_to_consolidation is True
    # Audit log keeps SYSTEM -> cust_r1 -> cust_r2 history!
    actors = [ev.actor_ref for ev in imp_r2.request.audit_log]
    assert "ism_engine" in actors and "cust_r1" in actors and "cust_r2" in actors

    # 7. E5 consumes approved mappings cleanly!
    cons_src = svc.prepare_e5_consolidation_source(
        file_metadata=ing.accepted_files[0], schema=schema, request=imp_r2.request
    )
    cons_cfg = ConsolidationConfig(
        canonical_column_order=("customer_id", "invoice_date", "total_amount"),
        field_configs={
            "customer_id": FieldStandardisationConfig(
                "customer_id", InferredDataType.IDENTIFIER, required=True
            ),
            "invoice_date": FieldStandardisationConfig(
                "invoice_date", InferredDataType.DATE, required=True
            ),
            "total_amount": FieldStandardisationConfig(
                "total_amount", InferredDataType.DECIMAL, required=True
            ),
        },
        unmapped_policy=UnmappedColumnPolicy.RETAIN_SEPARATE,
        output_formats=(OutputFormat.CSV,),
    )
    res_e5 = consolidate_datasets([cons_src], cons_cfg, limits=_limits(), storage=storage)
    assert res_e5.output_record_count == 2
    assert res_e5.reconciliation_ok is True
    out_csv = storage.root_dir / next(
        a.storage_key for a in res_e5.output_artifacts if "consolidated.csv" in a.storage_key
    )
    out_rows = list(csv.DictReader(out_csv.open(encoding="utf-8")))
    assert out_rows[0]["customer_id"] == "000501"
    assert sum((Decimal(r["total_amount"]) for r in out_rows), Decimal("0")) == Decimal("400.00")
