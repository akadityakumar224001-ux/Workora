"""Security tests for untrusted file ingestion, spoofed signatures, and hostile archives."""

import zipfile
from dataclasses import replace
from pathlib import Path

from tests.fixtures.ooxml_builder import SheetSpec, build_workbook
from workora_engine.core.config import load_limits_config
from workora_engine.core.exceptions import ErrorCode
from workora_engine.ingestion import ingest_files
from workora_engine.storage import TenantExecutionContext

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_LIMITS = load_limits_config(Path(__file__).resolve().parents[2] / "config" / "limits.json")


def test_spoofed_extensions_and_binary_signatures_rejected(tmp_path: Path) -> None:
    pdf_as_csv = tmp_path / "invoice.csv"
    pdf_as_csv.write_bytes(b"%PDF-1.7\nfake content")

    elf_as_xlsx = tmp_path / "report.xlsx"
    elf_as_xlsx.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 64)

    pe_as_csv = tmp_path / "data.csv"
    pe_as_csv.write_bytes(b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 64)

    script_as_csv = tmp_path / "run.csv"
    script_as_csv.write_bytes(b"#!/bin/sh\necho pwned\n")

    txt_as_xlsx = tmp_path / "fake.xlsx"
    txt_as_xlsx.write_text("col1,col2\n1,2\n", encoding="utf-8")

    xlsm_as_xlsx = build_workbook(
        tmp_path / "disguised_macro.xlsx",
        [SheetSpec(name="S1", rows=[["a"], [1]])],
        macro_enabled=True,
    )

    res = ingest_files(
        [pdf_as_csv, elf_as_xlsx, pe_as_csv, script_as_csv, txt_as_xlsx, xlsm_as_xlsx],
        limits=_LIMITS,
        tenant_context=_TEST_CTX,
    )
    assert len(res.accepted_files) == 0
    assert len(res.rejected_files) == 6
    assert all(v.error_code is ErrorCode.INVALID_FILE_SIGNATURE for v in res.errors)


def test_path_traversal_reserved_names_and_symlinks_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real.csv"
    real.write_text("a,b\n1,2\n", encoding="utf-8")

    sub = tmp_path / "sub"
    sub.mkdir()
    traversal_path = sub / ".." / "real.csv"

    reserved = tmp_path / "CON.csv"
    reserved.write_text("a,b\n1,2\n", encoding="utf-8")

    link = tmp_path / "linked.csv"
    link.symlink_to(real)

    res = ingest_files([traversal_path, reserved, link], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(res.accepted_files) == 0
    assert len(res.rejected_files) == 3
    assert all(v.error_code is ErrorCode.PATH_TRAVERSAL_DETECTED for v in res.errors)


def test_zip_bomb_entry_limit_traversal_nested_and_symlink_entries(tmp_path: Path) -> None:
    # 1. High compression ratio zip bomb
    bomb = tmp_path / "bomb.xlsx"
    build_workbook(bomb, [SheetSpec(name="S1", rows=[["a"], [1]])])
    with zipfile.ZipFile(bomb, "a", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/bloat.xml", b"A" * (512 * 1024))
    r_bomb = ingest_files(
        [bomb],
        limits=replace(_LIMITS, max_archive_compression_ratio=5.0),
        tenant_context=_TEST_CTX,
    )
    assert len(r_bomb.rejected_files) == 1
    assert any(v.error_code is ErrorCode.ARCHIVE_BOMB_DETECTED for v in r_bomb.errors)

    # 2. Entry count limit
    many = build_workbook(
        tmp_path / "entries.xlsx",
        [SheetSpec(name="S1", rows=[["a"], [1]])],
        extra_entries={f"xl/extra_{i}.xml": b"<x/>" for i in range(10)},
    )
    r_entries = ingest_files(
        [many], limits=replace(_LIMITS, max_archive_entries=6), tenant_context=_TEST_CTX
    )
    assert len(r_entries.rejected_files) == 1
    assert any(v.error_code is ErrorCode.ARCHIVE_BOMB_DETECTED for v in r_entries.errors)

    # 3. ZIP member traversal
    zip_trav = build_workbook(
        tmp_path / "trav.xlsx",
        [SheetSpec(name="S1", rows=[["a"], [1]])],
        extra_entries={"../outside.txt": b"nope"},
    )
    r_trav = ingest_files([zip_trav], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(r_trav.rejected_files) == 1
    assert any(v.error_code is ErrorCode.PATH_TRAVERSAL_DETECTED for v in r_trav.errors)

    # 4. Nested archive entry
    nested = build_workbook(
        tmp_path / "nested.xlsx",
        [SheetSpec(name="S1", rows=[["a"], [1]])],
        extra_entries={"xl/payload.zip": b"PK\x03\x04dummy"},
    )
    r_nested = ingest_files([nested], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(r_nested.rejected_files) == 1
    assert any(v.error_code is ErrorCode.ARCHIVE_BOMB_DETECTED for v in r_nested.errors)

    # 5. Symlink member inside ZIP
    sym_zip = build_workbook(tmp_path / "sym.xlsx", [SheetSpec(name="S1", rows=[["a"], [1]])])
    with zipfile.ZipFile(sym_zip, "a") as zf:
        info = zipfile.ZipInfo("xl/evil_link")
        info.create_system = 3  # Unix
        info.external_attr = (0o120777 << 16)
        zf.writestr(info, b"/etc/passwd")
    r_sym = ingest_files([sym_zip], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(r_sym.rejected_files) == 1
    assert any(v.error_code is ErrorCode.MALICIOUS_FILE_DETECTED for v in r_sym.errors)


def test_xxe_doctype_and_chunk_boundary_attacks_rejected(tmp_path: Path) -> None:
    xxe_wb = build_workbook(tmp_path / "xxe.xlsx", [SheetSpec(name="S1", rows=[["a"], [1]])])
    xxe_payload = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<worksheet><sheetData/></worksheet>"
    )
    xxe_out = tmp_path / "xxe_injected.xlsx"
    with zipfile.ZipFile(xxe_wb, "r") as zin, zipfile.ZipFile(xxe_out, "w") as zout:
        for item in zin.infolist():
            data = xxe_payload if item.filename.endswith("sheet1.xml") else zin.read(item)
            zout.writestr(item, data)
    res_xxe = ingest_files([xxe_out], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(res_xxe.rejected_files) == 1
    assert any(v.error_code is ErrorCode.MALICIOUS_FILE_DETECTED for v in res_xxe.errors)

    # Split "<!DOCTYPE" right across the 65536-byte read boundary (ZIP_STORED so ratio == 1.0).
    pad = b"<!-- " + (b"x" * (65536 - 25)) + b" -->"
    split_payload = b'<?xml version="1.0"?>' + pad + b"<!DOCTYPE bomb><worksheet/>"
    split_out = tmp_path / "xxe_split.xlsx"
    with (
        zipfile.ZipFile(xxe_wb, "r") as zin,
        zipfile.ZipFile(split_out, "w", compression=zipfile.ZIP_STORED) as zout,
    ):
        for item in zin.infolist():
            data = split_payload if item.filename.endswith("sheet1.xml") else zin.read(item)
            zout.writestr(item.filename, data, compress_type=zipfile.ZIP_STORED)
    res_split = ingest_files([split_out], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(res_split.rejected_files) == 1
    assert any(v.error_code is ErrorCode.MALICIOUS_FILE_DETECTED for v in res_split.errors)


def test_oversized_file_rejected(tmp_path: Path) -> None:
    big = tmp_path / "oversized.csv"
    big.write_bytes(b"a,b\n" + b"1,2\n" * 500)
    tight = replace(_LIMITS, max_file_size_bytes=100, max_total_input_bytes=200)
    res = ingest_files([big], limits=tight, tenant_context=_TEST_CTX)
    assert len(res.rejected_files) == 1
    assert any(v.error_code is ErrorCode.FILE_TOO_LARGE for v in res.errors)
