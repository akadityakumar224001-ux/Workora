"""Integration tests for multi-file ingestion, CLI, cleanup, and performance."""

import io
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from tests.fixtures.ooxml_builder import SheetSpec, build_workbook
from workora_engine.cli.main import main
from workora_engine.core.config import load_limits_config
from workora_engine.core.exceptions import ErrorCode
from workora_engine.ingestion import IngestionOptions, ingest_files
from workora_engine.storage import LocalStorageBackend, TenantExecutionContext

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_LIMITS = load_limits_config(_PROJECT_ROOT / "config" / "limits.json")


def test_multi_file_partial_failure_isolates_accepted_and_cleans_rejected(tmp_path: Path) -> None:
    good_csv = tmp_path / "good.csv"
    good_csv.write_text("id,name\n1,Alice\n2,Bob\n", encoding="utf-8")
    good_xlsx = build_workbook(
        tmp_path / "good.xlsx",
        [SheetSpec(name="Orders", rows=[["order_id", "total"], [10, 99.5]])],
    )
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text('a,b\n"unclosed,1\n', encoding="utf-8")
    missing = tmp_path / "missing.csv"

    storage = LocalStorageBackend(tmp_path / "store")
    res = ingest_files([good_csv, bad_csv, good_xlsx, missing], limits=_LIMITS, storage=storage)

    assert res.processing_eligible is True
    assert res.all_files_accepted is False
    assert len(res.accepted_files) == 2
    assert len(res.rejected_files) == 2

    # Only accepted files should exist inside isolated storage.
    stored_files = list((tmp_path / "store").rglob("*.bin"))
    assert len(stored_files) == 2
    for meta in res.accepted_files:
        ref = meta.to_input_file_ref()
        assert storage.exists(ref.storage_key) is True
    assert res.duration_ms >= 0
    assert res.peak_memory_bytes is not None


def test_duplicate_file_detection_and_rejected_does_not_poison_hashes(tmp_path: Path) -> None:
    f1 = tmp_path / "one.csv"
    f2 = tmp_path / "two.csv"
    content = "id,val\n1,100\n"
    f1.write_text(content, encoding="utf-8")
    f2.write_text(content, encoding="utf-8")

    res_warn = ingest_files([f1, f2], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(res_warn.accepted_files) == 2
    assert res_warn.accepted_files[0].is_duplicate is False
    assert res_warn.accepted_files[1].is_duplicate is True
    assert res_warn.accepted_files[1].duplicate_of_file_id == res_warn.accepted_files[0].file_id

    res_fail = ingest_files(
        [f1, f2],
        limits=_LIMITS,
        options=IngestionOptions(fail_on_duplicate_file=True),
        tenant_context=_TEST_CTX,
    )
    assert len(res_fail.accepted_files) == 1
    assert len(res_fail.rejected_files) == 1

    # Two identical rejected files must not register hashes as accepted.
    bad1 = tmp_path / "b1.csv"
    bad2 = tmp_path / "b2.csv"
    bad1.write_text('a,b\n"bad,1\n', encoding="utf-8")
    bad2.write_text('a,b\n"bad,1\n', encoding="utf-8")
    res_bad = ingest_files([bad1, bad2], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert len(res_bad.rejected_files) == 2
    assert all(not m.is_duplicate for m in res_bad.rejected_files)


def test_batch_count_and_total_size_limits(tmp_path: Path) -> None:
    f1 = tmp_path / "f1.csv"
    f2 = tmp_path / "f2.csv"
    f3 = tmp_path / "f3.csv"
    for f in (f1, f2, f3):
        f.write_text("col1,col2\nvalue1,value2\n", encoding="utf-8")

    tight_count = replace(_LIMITS, max_file_count=2)
    res_count = ingest_files([f1, f2, f3], limits=tight_count, tenant_context=_TEST_CTX)
    assert len(res_count.accepted_files) == 2
    assert len(res_count.rejected_files) == 1
    assert any(v.error_code is ErrorCode.FILE_LIMIT_EXCEEDED for v in res_count.errors)

    tight_total = replace(_LIMITS, max_file_size_bytes=40, max_total_input_bytes=40)
    res_total = ingest_files([f1, f2], limits=tight_total, tenant_context=_TEST_CTX)
    assert len(res_total.accepted_files) == 1
    assert len(res_total.rejected_files) == 1
    assert any(v.error_code is ErrorCode.FILE_LIMIT_EXCEEDED for v in res_total.errors)


def test_permission_error_is_classified_cleanly(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("Root ignores chmod 0o000 read restrictions.")
    restricted = tmp_path / "locked.csv"
    restricted.write_text("a,b\n1,2\n", encoding="utf-8")
    restricted.chmod(0o000)
    try:
        res = ingest_files([restricted], limits=_LIMITS, tenant_context=_TEST_CTX)
        assert len(res.rejected_files) == 1
        assert any(v.error_code is ErrorCode.PERMISSION_DENIED for v in res.errors)
    finally:
        restricted.chmod(0o600)


def test_cli_ingest_command_and_large_csv_streaming_metric(tmp_path: Path) -> None:
    good = tmp_path / "large.csv"
    with good.open("w", encoding="utf-8") as handle:
        handle.write("id,region,amount\n")
        for i in range(50_000):
            handle.write(f"{i},North,123.45\n")

    bad = tmp_path / "empty.csv"
    bad.write_bytes(b"")

    engine_cfg = str(_PROJECT_ROOT / "config" / "engine.json")
    limits_cfg = str(_PROJECT_ROOT / "config" / "limits.json")

    out_ok = io.StringIO()
    rc_ok = main(
        ["ingest", "--engine", engine_cfg, "--limits", limits_cfg, str(good)],
        stdout=out_ok,
        tenant_context=_TEST_CTX,
    )
    assert rc_ok == 0
    payload_ok = json.loads(out_ok.getvalue())
    assert payload_ok["all_files_accepted"] is True
    assert payload_ok["accepted_files"][0]["csv_metadata"]["data_row_count"] == 50_000
    assert payload_ok["peak_memory_bytes"] < 20 * 1024 * 1024

    # Repeated ingestion yields identical SHA-256 and row counts.
    rep1 = ingest_files([good], limits=_LIMITS, tenant_context=_TEST_CTX)
    rep2 = ingest_files([good], limits=_LIMITS, tenant_context=_TEST_CTX)
    assert rep1.accepted_files[0].sha256 == rep2.accepted_files[0].sha256
    assert rep1.accepted_files[0].csv_metadata == rep2.accepted_files[0].csv_metadata

    out_mix = io.StringIO()
    rc_mix = main(
        ["ingest", "--engine", engine_cfg, "--limits", limits_cfg, str(good), str(bad)],
        stdout=out_mix,
        tenant_context=_TEST_CTX,
    )
    assert rc_mix == 1
    payload_mix = json.loads(out_mix.getvalue())
    assert payload_mix["accepted_count"] == 1
    assert payload_mix["rejected_count"] == 1
    assert all("technical_diagnostic" not in v for v in payload_mix["validation_results"])
