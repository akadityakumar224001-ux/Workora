"""Integration tests for E6 atomic publication, lineage preservation, and CLI commands."""

import io
import json
from dataclasses import replace
from pathlib import Path

from workora_engine.cli.main import main
from workora_engine.services.data_processing import (
    OutputFormat,
    deduplicate_records,
    load_deduplication_config,
    load_reconciliation_config,
    load_source_records_from_csv,
    publish_deduplication_outputs,
    publish_reconciliation_outputs,
    reconcile_datasets,
)
from workora_engine.storage import LocalStorageBackend, TenantExecutionContext

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_ROOT = Path(__file__).resolve().parents[2]


def test_e6_atomic_delivery_and_cli_roundtrip(tmp_path: Path) -> None:
    dedup_csv = tmp_path / "invoices.csv"
    dedup_csv.write_text(
        "vendor_id,invoice_number,line_no,vendor_name,invoice_date,amount,updated_at\n"
        "001,INV-1,1,Acme Ltd,2026-01-01,100.00,2026-01-01\n"
        "001,INV-1,1,Acme Ltd,2026-01-01,100.00,2026-01-02\n"
        "002,INV-2,1,Beta Corp,2026-01-02,200.00,2026-01-02\n"
        "002,INV-2,1,Beta Corp,2026-01-02,250.00,2026-01-03\n"
        "003,INV-3,1,Acme Ltd.,2026-01-03,50.00,2026-01-03\n",
        encoding="utf-8",
    )
    orig_dedup_bytes = dedup_csv.read_bytes()

    store = LocalStorageBackend(tmp_path / "store")
    d_cfg = replace(
        load_deduplication_config(_ROOT / "config" / "deduplication.example.json"),
        output_formats=(OutputFormat.CSV, OutputFormat.XLSX),
    )
    recs = load_source_records_from_csv(dedup_csv, source_dataset_id="erp_export")
    d_res = deduplicate_records(recs, d_cfg)
    d_pub = publish_deduplication_outputs(d_res, d_cfg, storage=store)
    artifact_ids = {a.artifact_id for a in d_pub.output_artifacts}
    assert {
        "deduplication_summary",
        "duplicate_groups",
        "exact_duplicates",
        "probable_duplicates_review",
        "conflicting_records",
        "retained_records",
        "retained_records_xlsx",
        "exceptions",
        "lineage_audit",
        "execution_manifest",
    } <= artifact_ids
    assert dedup_csv.read_bytes() == orig_dedup_bytes

    # Reconciliation delivery + CLI smoke test.
    src_a = tmp_path / "ledger.csv"
    src_b = tmp_path / "bank.csv"
    src_a.write_text(
        "reference_id,amount,currency,tx_date\n"
        "REF1,100.00,USD,2026-01-01\n"
        "REF2,50.00,USD,2026-01-02\n",
        encoding="utf-8",
    )
    src_b.write_text(
        "reference_id,amount,currency,tx_date\n"
        "REF1,60.00,USD,2026-01-01\n"
        "REF1,40.00,USD,2026-01-02\n"
        "REF3,15.00,USD,2026-01-03\n",
        encoding="utf-8",
    )
    r_cfg = replace(
        load_reconciliation_config(_ROOT / "config" / "reconciliation.example.json"),
        output_formats=(OutputFormat.CSV, OutputFormat.XLSX),
    )
    r_res = reconcile_datasets(
        load_source_records_from_csv(src_a, source_dataset_id="ledger", record_id_prefix="a"),
        load_source_records_from_csv(src_b, source_dataset_id="bank", record_id_prefix="b"),
        r_cfg,
    )
    r_pub = publish_reconciliation_outputs(r_res, r_cfg, storage=store)
    r_ids = {a.artifact_id for a in r_pub.output_artifacts}
    assert {
        "reconciliation_summary",
        "reconciliation_results",
        "reconciliation_results_xlsx",
        "unmatched_source_a",
        "unmatched_source_b",
        "ambiguous_matches",
        "exceptions",
        "lineage_audit",
        "execution_manifest",
    } <= r_ids

    out_dedup = io.StringIO()
    rc1 = main(
        [
            "deduplicate",
            "--config",
            str(_ROOT / "config" / "deduplication.example.json"),
            "--workspace",
            str(tmp_path / "cli_store"),
            str(dedup_csv),
        ],
        stdout=out_dedup,
        tenant_context=_TEST_CTX,
    )
    assert rc1 == 0
    assert json.loads(out_dedup.getvalue())["reconciliation_ok"] is True

    out_recon = io.StringIO()
    rc2 = main(
        [
            "reconcile",
            "--config",
            str(_ROOT / "config" / "reconciliation.example.json"),
            "--workspace",
            str(tmp_path / "cli_store"),
            str(src_a),
            str(src_b),
        ],
        stdout=out_recon,
        tenant_context=_TEST_CTX,
    )
    assert rc2 == 0
    recon_payload = json.loads(out_recon.getvalue())
    assert recon_payload["reconciliation_ok"] is True
    assert recon_payload["groups_by_status"]["MATCHED_WITH_VARIANCE"] == 1
    assert recon_payload["unmatched_source_a_count"] == 1
    assert recon_payload["unmatched_source_b_count"] == 1
