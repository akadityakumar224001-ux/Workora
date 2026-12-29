"""Integration tests for E3 -> E4 -> E5 consolidation, lineage, safety, and CLI."""

import csv
import io
import json
from dataclasses import replace
from pathlib import Path

import pytest

from tests.fixtures.ooxml_builder import SheetSpec, build_workbook
from workora_engine.cli.main import main
from workora_engine.core.config import load_limits_config
from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    ProcessingError,
)
from workora_engine.core.status import QualityStatus
from workora_engine.ingestion import ingest_files
from workora_engine.schema import (
    discover_schemas_from_ingestion,
    load_mapping_policy,
    map_schema_columns,
)
from workora_engine.services.data_processing import (
    ConsolidationSource,
    OutputFormat,
    ProcessingMode,
    UnmappedColumnPolicy,
    consolidate_datasets,
    load_consolidation_config,
)
from workora_engine.storage import LocalStorageBackend, TenantExecutionContext

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_ROOT = Path(__file__).resolve().parents[2]
_LIMITS = load_limits_config(_ROOT / "config" / "limits.json")


def _build_sources(
    paths: list[Path], storage: LocalStorageBackend
) -> list[ConsolidationSource]:
    ing = ingest_files(paths, limits=_LIMITS, storage=storage)
    assert ing.all_files_accepted is True
    schemas = discover_schemas_from_ingestion(ing, storage=storage, limits=_LIMITS)
    policy = load_mapping_policy(_ROOT / "config" / "mapping_policy.example.json")
    meta_by_id = {m.file_id.value: m for m in ing.accepted_files}
    return [
        ConsolidationSource(
            file_metadata=meta_by_id[s.source_file_id.value],
            schema=s,
            mapping_report=map_schema_columns(s, policy),
            worksheet_name=s.worksheet_name,
        )
        for s in schemas
        if s.source_file_id is not None
    ]


def test_end_to_end_multi_file_csv_xlsx_consolidation_and_lineage(tmp_path: Path) -> None:
    f_csv = tmp_path / "jan.csv"
    f_csv.write_text(
        "customer_id,Client,Invoice Dt,net_amount,extra_note\n"
        "00101,  Acme Corp ,2026-01-01,100.10,=HYPERLINK(\"bad\")\n"
        "00102,Beta Inc,2026-01-02,200.20,ok\n",
        encoding="utf-8",
    )
    f_xlsx = build_workbook(
        tmp_path / "feb.xlsx",
        [
            SheetSpec(
                name="SheetA",
                rows=[
                    ["net_amount", "bill_date", "cust_id", "customer_name"],
                    [300.30, "2026-02-01", "00103", "Gamma LLC"],
                ],
            ),
            SheetSpec(
                name="SheetB",
                rows=[
                    ["customer_name", "cust_id", "net_amount", "bill_date"],
                    ["Delta Co", "00104", 400.40, "2026-02-02"],
                ],
            ),
        ],
    )
    orig_csv_bytes = f_csv.read_bytes()

    storage = LocalStorageBackend(tmp_path / "store")
    sources = _build_sources([f_csv, f_xlsx], storage)
    cfg = load_consolidation_config(_ROOT / "config" / "consolidation.example.json")
    cfg_both = replace(cfg, output_formats=(OutputFormat.CSV, OutputFormat.XLSX))

    seen_ids: set[str] = set()
    res = consolidate_datasets(
        sources,
        cfg_both,
        limits=_LIMITS,
        storage=storage,
        completed_fingerprints=seen_ids,
    )
    assert res.reconciliation_ok is True
    assert res.input_file_count == 3  # 1 CSV + 2 XLSX worksheets
    assert res.input_record_count == 4
    assert res.accepted_record_count == 4
    assert res.rejected_record_count == 0
    assert res.output_record_count == 4
    assert res.quality_status is QualityStatus.PASS
    assert res.unmapped_columns_retained == ("extra_note",)

    # Original input file must remain untouched.
    assert f_csv.read_bytes() == orig_csv_bytes

    # Verify consolidated CSV content, leading zeros, decimal precision, and formula neutralisation.
    csv_art = next(a for a in res.output_artifacts if a.artifact_id == "consolidated_csv")
    csv_path = storage.resolve_internal_path(csv_art.storage_key)
    with csv_path.open("r", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 4
    assert {r["customer_id"] for r in rows} == {"00101", "00102", "00103", "00104"}
    assert {r["estimated_tax"] for r in rows} == {"10.0100", "20.0200", "30.0300", "40.0400"}
    assert all(r["_source_file_id"] and r["_source_row_number"] for r in rows)

    # Unmapped column retained separately with formula injection neutralised.
    unm_art = next(a for a in res.output_artifacts if a.artifact_id == "unmapped_columns")
    unm_text = storage.resolve_internal_path(unm_art.storage_key).read_text(encoding="utf-8")
    assert "'=HYPERLINK" in unm_text

    # Re-running with matching idempotency fingerprint skips safely (no duplicates).
    dup_run = consolidate_datasets(
        sources, cfg_both, limits=_LIMITS, storage=storage, completed_fingerprints=seen_ids
    )
    assert dup_run.skipped_duplicate_execution is True
    assert dup_run.output_record_count == 0

    # Ensure deterministic output across fresh storage runs.
    res_repeat = consolidate_datasets(sources, cfg_both, limits=_LIMITS, storage=storage)
    assert res_repeat.idempotency_fingerprint == res.idempotency_fingerprint
    assert res_repeat.config_fingerprint == res.config_fingerprint


def test_permissive_rejection_threshold_strict_mode_and_no_partial_publish(tmp_path: Path) -> None:
    f_dirty = tmp_path / "dirty.csv"
    f_dirty.write_text(
        "customer_id,customer_name,invoice_date,net_amount\n"
        "C001,Acme,2026-01-01,100.00\n"
        "C002,Beta,not-a-date,200.00\n"
        "C003,Gamma,2026-01-03,300.00\n",
        encoding="utf-8",
    )
    storage = LocalStorageBackend(tmp_path / "store")
    sources = _build_sources([f_dirty], storage)
    base_cfg = load_consolidation_config(_ROOT / "config" / "consolidation.example.json")

    # 33.3% > 10% threshold -> halts and publishes NOTHING in outputs/.
    with pytest.raises(DataError) as thresh_exc:
        consolidate_datasets(sources, base_cfg, limits=_LIMITS, storage=storage)
    assert thresh_exc.value.code is ErrorCode.QUALITY_THRESHOLD_EXCEEDED
    assert list((storage.root_dir / "outputs").glob("*")) == []

    # Raising threshold allows permissive run with exact reconciliation (3 = 2 + 0 + 1).
    perm_cfg = replace(base_cfg, max_rejection_rate_percent=50.0)
    res = consolidate_datasets(sources, perm_cfg, limits=_LIMITS, storage=storage)
    assert res.reconciliation_ok is True
    assert res.input_record_count == 3
    assert res.accepted_record_count == 2
    assert res.rejected_record_count == 1
    assert res.output_record_count == 2
    assert res.quality_status is QualityStatus.PASS_WITH_WARNINGS

    # Privacy default: raw bad value not exposed in rejected_records.csv.
    rej_art = next(a for a in res.output_artifacts if a.artifact_id == "rejected_records")
    rej_text = storage.resolve_internal_path(rej_art.storage_key).read_text(encoding="utf-8")
    assert "not-a-date" not in rej_text

    # Strict mode halts immediately and publishes NOTHING.
    strict_cfg = replace(base_cfg, mode=ProcessingMode.STRICT)
    out_before = set((storage.root_dir / "outputs").rglob("*"))
    with pytest.raises(DataError):
        consolidate_datasets(sources, strict_cfg, limits=_LIMITS, storage=storage)
    assert set((storage.root_dir / "outputs").rglob("*")) == out_before


def test_cancellation_parquet_rejection_excel_limit_and_cli(tmp_path: Path) -> None:
    f_csv = tmp_path / "ok.csv"
    f_csv.write_text(
        "customer_id,customer_name,invoice_date,net_amount\n"
        "C001,Acme,2026-01-01,10.00\n"
        "C002,Beta,2026-01-02,20.00\n",
        encoding="utf-8",
    )
    storage = LocalStorageBackend(tmp_path / "store")
    sources = _build_sources([f_csv], storage)
    base_cfg = load_consolidation_config(_ROOT / "config" / "consolidation.example.json")

    with pytest.raises(InfrastructureError) as cancel_exc:
        consolidate_datasets(
            sources,
            base_cfg,
            limits=_LIMITS,
            storage=storage,
            cancellation_check=lambda: True,
        )
    assert cancel_exc.value.code is ErrorCode.PROCESS_INTERRUPTED
    assert list((storage.root_dir / "outputs").glob("*")) == []

    # Parquet honestly rejected (no fake .parquet file).
    with pytest.raises(ProcessingError, match="pyarrow"):
        consolidate_datasets(
            sources,
            replace(base_cfg, output_formats=(OutputFormat.PARQUET,)),
            limits=_LIMITS,
            storage=storage,
        )

    # Excel row limit enforced without silent truncation.
    with pytest.raises(ProcessingError, match="Excel"):
        consolidate_datasets(
            sources,
            replace(base_cfg, output_formats=(OutputFormat.XLSX,), excel_max_rows=2),
            limits=_LIMITS,
            storage=storage,
        )

    # Unmapped policy REJECT enforced before running.
    f_extra = tmp_path / "extra.csv"
    f_extra.write_text(
        "customer_id,customer_name,invoice_date,net_amount,surprise\n"
        "C001,Acme,2026-01-01,10.00,hi\n",
        encoding="utf-8",
    )
    src_extra = _build_sources([f_extra], storage)
    with pytest.raises(DataError):
        consolidate_datasets(
            src_extra,
            replace(base_cfg, unmapped_policy=UnmappedColumnPolicy.REJECT),
            limits=_LIMITS,
            storage=storage,
        )

    # CLI consolidate command smoke test.
    cli_out = io.StringIO()
    rc = main(
        [
            "consolidate",
            "--engine",
            str(_ROOT / "config" / "engine.json"),
            "--limits",
            str(_ROOT / "config" / "limits.json"),
            "--mapping",
            str(_ROOT / "config" / "mapping_policy.example.json"),
            "--consolidation",
            str(_ROOT / "config" / "consolidation.example.json"),
            "--workspace",
            str(tmp_path / "cli_store"),
            str(f_csv),
        ],
        stdout=cli_out,
        tenant_context=_TEST_CTX,
    )
    assert rc == 0
    payload = json.loads(cli_out.getvalue())
    assert payload["reconciliation_ok"] is True
    assert payload["output_record_count"] == 2

    # Source file tampering (SHA-256 mismatch) halts before publishing any output.
    tampered_path = storage.resolve_internal_path(sources[0].file_metadata.storage_key or "")
    tampered_path.write_text("tampered\n", encoding="utf-8")
    with pytest.raises(Exception) as tamper_exc:
        consolidate_datasets(sources, base_cfg, limits=_LIMITS, storage=storage)
    assert "SHA-256" in str(tamper_exc.value)
