"""Unit tests for CSV ingestion, encoding/delimiter detection, and validation."""

from pathlib import Path

from workora_engine.core.config import load_limits_config
from workora_engine.core.exceptions import ErrorCode
from workora_engine.ingestion import (
    EligibilityStatus,
    IngestionOptions,
    ValidationCategory,
    ingest_files,
    iter_csv_chunks,
)
from workora_engine.storage import TenantExecutionContext

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_LIMITS = load_limits_config(Path(__file__).resolve().parents[2] / "config" / "limits.json")


def test_valid_utf8_and_bom_csv_files(tmp_path: Path) -> None:
    p_utf8 = tmp_path / "sales.csv"
    p_utf8.write_text('id,name,notes\n1,Alice,"quoted, ""value"""\n2,Bob,"multi\nline"\n', "utf-8")

    p_bom = tmp_path / "bom.csv"
    p_bom.write_bytes("\ufeffcol_a,col_b\n10,20\n".encode("utf-8"))

    p_mz = tmp_path / "ticker.csv"
    p_mz.write_text("MZ_CODE,price\nMZ01,100\n", encoding="utf-8")

    res = ingest_files([p_utf8, p_bom, p_mz], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert res.all_files_accepted is True
    assert len(res.accepted_files) == 3

    meta_utf8 = res.accepted_files[0]
    assert meta_utf8.csv_metadata is not None
    assert meta_utf8.csv_metadata.encoding == "utf-8"
    assert meta_utf8.csv_metadata.delimiter == ","
    assert meta_utf8.csv_metadata.data_row_count == 2
    assert meta_utf8.csv_metadata.headers == ("id", "name", "notes")
    assert meta_utf8.sha256 is not None and len(meta_utf8.sha256) == 64

    meta_bom = res.accepted_files[1]
    assert meta_bom.csv_metadata is not None
    assert meta_bom.csv_metadata.has_bom is True
    assert meta_bom.csv_metadata.encoding == "utf-8-sig"


def test_delimiters_and_fallback_encodings(tmp_path: Path) -> None:
    for delim, name in ((";", "semi.csv"), ("\t", "tab.csv"), ("|", "pipe.csv")):
        f = tmp_path / name
        f.write_text(f"a{delim}b{delim}c\n1{delim}2{delim}3\n4{delim}5{delim}6\n", encoding="utf-8")
        res = ingest_files([f], limits=_LIMITS, tenant_context=_TEST_CTX)
        assert res.all_files_accepted is True
        assert res.accepted_files[0].csv_metadata is not None
        assert res.accepted_files[0].csv_metadata.delimiter == delim

    cp1252_file = tmp_path / "legacy.csv"
    cp1252_file.write_bytes("name,amount\nCaf\xe9,10.00\n".encode("latin-1"))
    warn_res = ingest_files([cp1252_file], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert warn_res.accepted_files[0].eligibility is EligibilityStatus.ELIGIBLE_WITH_WARNINGS
    assert warn_res.accepted_files[0].csv_metadata is not None
    assert warn_res.accepted_files[0].csv_metadata.encoding in {"cp1252", "latin-1"}

    strict_opts = IngestionOptions(csv_encodings=("utf-8-sig", "utf-8"))
    rej_res = ingest_files(
        [cp1252_file], limits=_LIMITS, options=strict_opts, tenant_context=_TEST_CTX
    )
    assert len(rej_res.rejected_files) == 1
    assert any(v.error_code is ErrorCode.INVALID_ENCODING for v in rej_res.errors)


def test_duplicate_missing_headers_empty_rows_and_malformed_csv(tmp_path: Path) -> None:
    dup_file = tmp_path / "dup.csv"
    dup_file.write_text("id,Amount,amount\n1,10,20\n\n2,30,40\n", encoding="utf-8")
    res_warn = ingest_files([dup_file], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert res_warn.accepted_files[0].eligibility is EligibilityStatus.ELIGIBLE_WITH_WARNINGS
    assert res_warn.accepted_files[0].csv_metadata is not None
    assert res_warn.accepted_files[0].csv_metadata.empty_row_count == 1
    assert any(v.error_code is ErrorCode.DUPLICATE_HEADER for v in res_warn.warnings)

    res_rej = ingest_files(
        [dup_file],
        limits=_LIMITS,
        options=IngestionOptions(csv_allow_duplicate_headers=False),
        tenant_context=_TEST_CTX,
    )
    assert len(res_rej.rejected_files) == 1

    blank_hdr = tmp_path / "blank_hdr.csv"
    blank_hdr.write_text("id,,amount\n1,x,10\n", encoding="utf-8")
    res_hdr = ingest_files([blank_hdr], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(res_hdr.rejected_files) == 1
    assert any(
        v.category is ValidationCategory.HEADER and v.error_code is ErrorCode.MISSING_HEADER
        for v in res_hdr.errors
    )

    jagged = tmp_path / "jagged.csv"
    jagged.write_text("a,b\n1,2\n3,4,5\n", encoding="utf-8")
    res_jag = ingest_files(
        [jagged],
        limits=_LIMITS,
        options=IngestionOptions(csv_allow_inconsistent_rows=False),
        tenant_context=_TEST_CTX,
    )
    assert len(res_jag.rejected_files) == 1
    assert any(v.error_code is ErrorCode.INVALID_CSV_STRUCTURE for v in res_jag.errors)

    malformed = tmp_path / "bad_quote.csv"
    malformed.write_text('a,b\n"unclosed,123\n', encoding="utf-8")
    res_mal = ingest_files([malformed], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(res_mal.rejected_files) == 1
    assert any(v.error_code is ErrorCode.CSV_PARSE_ERROR for v in res_mal.errors)

    empty = tmp_path / "empty.csv"
    empty.write_bytes(b"")
    res_empty = ingest_files([empty], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(res_empty.rejected_files) == 1
    assert any(v.error_code is ErrorCode.EMPTY_FILE for v in res_empty.errors)


def test_iter_csv_chunks_streams_cleanly(tmp_path: Path) -> None:
    path = tmp_path / "rows.csv"
    lines = ["id,val"] + [f"{i},{i * 2}" for i in range(1, 26)] + [""]
    path.write_text("\n".join(lines), encoding="utf-8")

    chunks = list(iter_csv_chunks(path, encoding="utf-8", delimiter=",", chunk_size=10))
    assert [len(c) for c in chunks] == [10, 10, 6]  # header + 25 data rows
