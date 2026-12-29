"""Unit tests for XLSX/XLSM ingestion, worksheets, formulas, and corruption handling."""

import zipfile
from pathlib import Path

from tests.fixtures.ooxml_builder import SheetSpec, build_encrypted_ole2_stub, build_workbook
from workora_engine.core.config import load_limits_config
from workora_engine.core.exceptions import ErrorCode
from workora_engine.ingestion import EligibilityStatus, IngestionOptions, ingest_files
from workora_engine.storage import TenantExecutionContext

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_LIMITS = load_limits_config(Path(__file__).resolve().parents[2] / "config" / "limits.json")


def test_valid_multisheet_xlsx_with_hidden_empty_merged_and_formulas(tmp_path: Path) -> None:
    wb = build_workbook(
        tmp_path / "report.xlsx",
        [
            SheetSpec(
                name="Sales",
                rows=[["Region", "Amount", "Region"], ["North", 100, "x"]],
                merged_ranges=("A1:B1",),
                formulas={"B3": ("SUM(B2:B2)", None), "C3": ("B2*2", "200")},
            ),
            SheetSpec(name="Archive", rows=[["Id"], [1]], state="hidden"),
            SheetSpec(name="Scratch", rows=[]),
        ],
    )

    res = ingest_files([wb], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert res.all_files_accepted is True
    meta = res.accepted_files[0]
    assert meta.detected_format == "xlsx"
    assert meta.eligibility is EligibilityStatus.ELIGIBLE_WITH_WARNINGS
    assert meta.worksheet_count == 3
    assert meta.has_macros is False

    sales = meta.worksheets[0]
    assert sales.duplicate_headers == ("Region",)
    assert sales.merged_cell_count == 1
    assert sales.formula_cell_count == 2
    assert sales.formula_without_cached_value_count == 1
    assert meta.worksheets[1].state == "hidden"
    assert meta.worksheets[2].is_empty is True

    # Ensure formula stale-cache and macro warnings are explicit.
    warn_msgs = " ".join(v.message for v in res.warnings)
    assert "formula" in warn_msgs.lower()
    assert "not recalculated" in warn_msgs.lower()
    assert "merged" in warn_msgs.lower()
    assert "hidden" in warn_msgs.lower()


def test_xlsm_accepted_without_executing_macros_and_policy_block(tmp_path: Path) -> None:
    xlsm = build_workbook(
        tmp_path / "macro_book.xlsm",
        [SheetSpec(name="Data", rows=[["Id", "Val"], [1, 42]])],
        macro_enabled=True,
    )

    res = ingest_files([xlsm], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert res.all_files_accepted is True
    meta = res.accepted_files[0]
    assert meta.detected_format == "xlsm"
    assert meta.has_macros is True
    assert any("never executed" in v.message.lower() for v in res.warnings)

    blocked = ingest_files(
        [xlsm],
        limits=_LIMITS,
        options=IngestionOptions(excel_allow_xlsm=False),
        tenant_context=_TEST_CTX,
    )
    assert len(blocked.rejected_files) == 1
    assert any(v.error_code is ErrorCode.UNSUPPORTED_FORMAT for v in blocked.errors)


def test_all_empty_corrupted_missing_workbook_and_encrypted_files(tmp_path: Path) -> None:
    all_empty = build_workbook(tmp_path / "empty_sheets.xlsx", [SheetSpec(name="S1", rows=[])])
    r_empty = ingest_files([all_empty], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(r_empty.rejected_files) == 1
    assert any(v.error_code is ErrorCode.EMPTY_FILE for v in r_empty.errors)

    missing_wb = build_workbook(
        tmp_path / "missing_wb.xlsx",
        [SheetSpec(name="S1", rows=[["a"], [1]])],
        include_workbook_xml=False,
    )
    r_missing = ingest_files([missing_wb], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(r_missing.rejected_files) == 1
    assert any(v.error_code is ErrorCode.CORRUPTED_FILE for v in r_missing.errors)

    corrupt_xml = build_workbook(
        tmp_path / "bad_xml.xlsx",
        [SheetSpec(name="S1", rows=[["a"], [1]])],
    )
    # Replace sheet1.xml with broken XML.
    broken_path = tmp_path / "broken_sheet.xlsx"
    with zipfile.ZipFile(corrupt_xml, "r") as zin, zipfile.ZipFile(broken_path, "w") as zout:
        for item in zin.infolist():
            data = (
                b"<worksheet><broken>" if item.filename.endswith("sheet1.xml") else zin.read(item)
            )
            zout.writestr(item, data)
    r_broken = ingest_files([broken_path], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(r_broken.rejected_files) == 1
    assert any(v.error_code is ErrorCode.EXCEL_PARSE_ERROR for v in r_broken.errors)

    encrypted_ole2 = build_encrypted_ole2_stub(tmp_path / "locked.xlsx")
    r_enc = ingest_files([encrypted_ole2], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(r_enc.rejected_files) == 1
    assert any(v.error_code is ErrorCode.PASSWORD_PROTECTED_FILE for v in r_enc.errors)

    ws_limit = ingest_files(
        [
            build_workbook(
                tmp_path / "many_sheets.xlsx",
                [SheetSpec(name=f"S{i}", rows=[["a"], [i]]) for i in range(4)],
            )
        ],
        limits=_LIMITS,
        options=IngestionOptions(excel_max_worksheets=2),
        tenant_context=_TEST_CTX,
    )
    assert len(ws_limit.rejected_files) == 1
    assert any(v.error_code is ErrorCode.RESOURCE_LIMIT_EXCEEDED for v in ws_limit.errors)
