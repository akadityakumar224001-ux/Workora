"""Integration, security, reliability, and CLI tests for Milestone E7."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from workora_engine.cli.main import main
from workora_engine.storage import TenantExecutionContext

from workora_engine.core.config import load_app_config
from workora_engine.core.exceptions import ErrorCode, InfrastructureError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.core.status import ExceptionSeverity, QualityStatus
from workora_engine.exceptions import QualityDimension
from workora_engine.exceptions.reports import publish_quality_reports
from workora_engine.ingestion.service import ingest_files
from workora_engine.schema import (
    ApprovedColumnSpec,
    ApprovedSchemaDefinition,
    InferredDataType,
    detect_schema_drift,
    discover_schemas_from_ingestion,
    load_mapping_policy,
    map_schema_columns,
)
from workora_engine.services.data_processing import (
    ConsolidationSource,
    DeduplicationConfig,
    OutputFormat,
    ReconciliationConfig,
    RelationshipType,
    SourceRecord,
    consolidate_datasets,
    deduplicate_records,
    load_consolidation_config,
    reconcile_datasets,
)
from workora_engine.storage import LocalStorageBackend
from workora_engine.validation import (
    QualityAssessmentConfig,
    QualityRule,
    RuleType,
    assess_data_quality,
    load_quality_config,
)

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_ROOT = Path(__file__).resolve().parents[2]


def test_full_cross_module_e3_to_e7_integration_and_all_12_reports(tmp_path: Path) -> None:
    app_cfg = load_app_config(_ROOT / "config" / "engine.json", _ROOT / "config" / "limits.json")
    storage = LocalStorageBackend(tmp_path / "workspace")

    # E3: one valid CSV + one empty CSV (produces E3 validation exception).
    valid_csv = tmp_path / "sales_a.csv"
    valid_csv.write_text(
        "customer_id,customer_name,invoice_date,net_amount,currency\n"
        "001,Acme Ltd,2026-01-10,100.00,USD\n"
        "002,Beta Corp,2026-01-11,200.00,USD\n",
        encoding="utf-8",
    )
    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_bytes(b"")
    ing = ingest_files((valid_csv, empty_csv), limits=app_cfg.limits, storage=storage)
    assert len(ing.accepted_files) == 1
    assert len(ing.rejected_files) == 1

    # E4: schema discovery, mapping, and breaking drift detection.
    schemas = discover_schemas_from_ingestion(ing, storage=storage, limits=app_cfg.limits)
    mapping_policy = load_mapping_policy(_ROOT / "config" / "mapping_policy.example.json")
    map_rep = map_schema_columns(schemas[0], mapping_policy)
    baseline = ApprovedSchemaDefinition(
        schema_version="1.0.0",
        approved_by="qa",
        columns=(
            ApprovedColumnSpec("customer_id", "customer_id", InferredDataType.IDENTIFIER, 0, 0.0),
            ApprovedColumnSpec("legacy_col", "legacy_col", InferredDataType.TEXT, 1, 0.0),
        ),
        fingerprint="fp_base",
        order_insensitive_fingerprint="fp_base_oi",
    )
    drift_rep = detect_schema_drift(baseline, schemas[0])
    assert drift_rep.has_breaking_drift is True

    # E5: real consolidation reusing E3/E4.
    consol_cfg = load_consolidation_config(_ROOT / "config" / "consolidation.example.json")
    meta_by_id = {m.file_id.value: m for m in ing.accepted_files}
    assert schemas[0].source_file_id is not None
    consol_res = consolidate_datasets(
        (
            ConsolidationSource(
                file_metadata=meta_by_id[schemas[0].source_file_id.value],
                schema=schemas[0],
                mapping_report=map_rep,
                worksheet_name=schemas[0].worksheet_name,
            ),
        ),
        consol_cfg,
        limits=app_cfg.limits,
        storage=storage,
    )

    # E6: deduplication (1 legitimate repeat + 1 conflict) and reconciliation (currency mismatch).
    dedup_recs = (
        SourceRecord("d1", "sales", "f1", "", 1, {"id": "001", "amt": "10.00", "tag": "A"}),
        SourceRecord("d2", "sales", "f1", "", 2, {"id": "001", "amt": "10.00", "tag": "B"}),
        SourceRecord("d3", "sales", "f1", "", 3, {"id": "002", "amt": "50.00", "tag": "A"}),
        SourceRecord("d4", "sales", "f1", "", 4, {"id": "002", "amt": "60.00", "tag": "A"}),
    )
    dedup_res = deduplicate_records(
        dedup_recs,
        DeduplicationConfig(
            exact_match_enabled=False,
            business_key_fields=("id",),
            conflict_check_fields=("amt",),
            legitimate_repeat_fields=("tag",),
            numeric_fields=("amt",),
        ),
    )
    recon_res = reconcile_datasets(
        (SourceRecord("a1", "ledger", "fa", "", 1, {"ref": "R1", "amt": "10.00", "ccy": "USD"}),),
        (SourceRecord("b1", "bank", "fb", "", 1, {"ref": "R1", "amt": "10.00", "ccy": "EUR"}),),
        ReconciliationConfig(
            relationship_type=RelationshipType.ONE_TO_ONE,
            match_fields_a=("ref",),
            match_fields_b=("ref",),
            amount_field_a="amt",
            amount_field_b="amt",
            currency_field_a="ccy",
            currency_field_b="ccy",
            numeric_tolerance=Decimal("0.00"),
        ),
    )

    # E7: privacy-safe assessment + all 12 reports (+ XLSX).
    secret_val = "=CMD|'/C calc'!A0"
    assessed_recs = (
        SourceRecord("d1", "sales", "f1", "", 1, {"customer_id": "001", "note": secret_val}),
        SourceRecord("d2", "sales", "f1", "", 2, {"customer_id": "", "note": "ok"}),
    )
    q_cfg = QualityAssessmentConfig(
        rules=(
            QualityRule(
                rule_id="cust_req",
                name="Customer Required",
                description="Must exist",
                target_dataset="*",
                target_columns=("customer_id",),
                rule_type=RuleType.NOT_NULL,
                dimension=QualityDimension.COMPLETENESS,
                severity=ExceptionSeverity.ERROR,
            ),
            QualityRule(
                rule_id="note_rx",
                name="Safe Note",
                description="No formulas",
                target_dataset="*",
                target_columns=("note",),
                rule_type=RuleType.REGEX,
                dimension=QualityDimension.VALIDITY,
                severity=ExceptionSeverity.WARNING,
                params={"pattern": r"[A-Za-z0-9 ]+"},
            ),
        ),
        expose_actual_values=False,
        output_formats=(OutputFormat.CSV, OutputFormat.XLSX),
        sanitize_formula_injection=True,
    )
    rep = assess_data_quality(
        assessed_recs,
        q_cfg,
        job_id=JobId.generate(),
        execution_id=ExecutionId.generate(),
        dataset_id="sales",
        ingestion_result=ing,
        mapping_reports=(map_rep,),
        drift_reports=(drift_rep,),
        consolidation_result=consol_res,
        deduplication_result=dedup_res,
        reconciliation_result=recon_res,
    )
    # Count reconciliation on assessed records always holds.
    assert (
        rep.valid_records + rep.invalid_records + rep.review_required_records
        == rep.total_records_assessed
    )
    assert rep.scorecard.has_critical_errors is True  # E4 breaking drift!
    assert rep.scorecard.quality_status is QualityStatus.FAIL
    assert rep.integrity.count_reconciled is True
    # LEGITIMATE_REPEAT is NOT emitted as an exception; CONFLICTING_DUPLICATE IS emitted.
    rule_ids = {e.rule_id for e in rep.exceptions}
    assert "E3_INGESTION" in rule_ids
    assert any(r.startswith("E4_DRIFT_") for r in rule_ids)
    assert any(e.error_code is ErrorCode.CONFLICTING_RECORDS for e in rep.exceptions)
    assert any(e.error_code is ErrorCode.CURRENCY_MISMATCH for e in rep.exceptions)
    # Privacy masking ensured raw secret value is NOT present anywhere in exceptions!
    assert all(secret_val not in (e.actual_value_safe or "") for e in rep.exceptions)

    pub = publish_quality_reports(rep, q_cfg, storage=storage)
    art_ids = {a.artifact_id for a in pub.output_artifacts}
    assert {
        "overall_quality_summary",
        "quality_scorecard",
        "dimension_quality_report",
        "column_quality_report",
        "rule_execution_report",
        "exception_register",
        "exception_register_xlsx",
        "critical_exceptions",
        "rejected_records",
        "records_requiring_review",
        "suggested_corrections",
        "source_to_output_integrity",
        "execution_manifest",
    } == art_ids
    xlsx_path = storage.root_dir / next(
        a.storage_key for a in pub.output_artifacts if a.artifact_id == "exception_register_xlsx"
    )
    assert zipfile.is_zipfile(xlsx_path)


def test_formula_injection_sanitised_when_values_exposed(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path / "ws")
    rec = SourceRecord("r1", "ds", "f1", "", 1, {"note": "=1+1"})
    cfg = QualityAssessmentConfig(
        rules=(
            QualityRule(
                "rx", "Alpha only", "", "*", ("note",),
                RuleType.REGEX, QualityDimension.VALIDITY,
                params={"pattern": r"[A-Za-z]+"},
            ),
        ),
        expose_actual_values=True,
        sanitize_formula_injection=True,
    )
    rep = assess_data_quality((rec,), cfg)
    pub = publish_quality_reports(rep, cfg, storage=storage)
    exc_csv = storage.root_dir / next(
        a.storage_key for a in pub.output_artifacts if a.artifact_id == "exception_register"
    )
    with exc_csv.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["actual_value_safe"].startswith("'=")


def test_empty_dataset_truncation_cancellation_and_atomic_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_rep = assess_data_quality((), QualityAssessmentConfig())
    assert empty_rep.total_records_assessed == 0
    assert empty_rep.scorecard.overall_score is None
    assert empty_rep.scorecard.quality_status is QualityStatus.REVIEW_REQUIRED

    recs = tuple(SourceRecord(f"r{i}", "ds", "f1", "", i, {"a": ""}) for i in range(1, 6))
    trunc_cfg = QualityAssessmentConfig(
        rules=(
            QualityRule(
                "nn", "Required", "", "*", ("a",),
                RuleType.NOT_NULL, QualityDimension.COMPLETENESS,
            ),
        ),
        max_exceptions_emitted=2,
    )
    trunc_rep = assess_data_quality(recs, trunc_cfg)
    assert trunc_rep.exceptions_truncated is True
    assert len(trunc_rep.exceptions) == 2

    with pytest.raises(InfrastructureError) as exc_info:
        assess_data_quality(recs, trunc_cfg, cancellation_check=lambda: True)
    assert exc_info.value.code is ErrorCode.PROCESS_INTERRUPTED

    # Simulate failure mid-publication and verify no partial outputs remain.
    storage = LocalStorageBackend(tmp_path / "fail_ws")
    import workora_engine.exceptions.reports as reports_mod

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(reports_mod, "write_json_file", _boom)
    with pytest.raises(InfrastructureError) as pub_exc:
        publish_quality_reports(trunc_rep, trunc_cfg, storage=storage)
    assert pub_exc.value.code is ErrorCode.DISK_FULL
    out_dir = (
        storage.root_dir
        / "outputs"
        / trunc_rep.job_id.value
        / trunc_rep.execution_id.value
        / "quality"
    )
    assert not out_dir.exists()


def test_cli_assess_quality_clean_and_critical_exit_codes(tmp_path: Path) -> None:
    cfg_path = _ROOT / "config" / "quality_rules.example.json"
    clean_csv = tmp_path / "clean.csv"
    clean_csv.write_text(
        "customer_id,invoice_date,net_amount,currency\n"
        "001,2026-03-01,100.00,USD\n",
        encoding="utf-8",
    )
    orig_bytes = clean_csv.read_bytes()
    out_ok = io.StringIO()
    rc_ok = main(
        [
            "assess-quality",
            "--config",
            str(cfg_path),
            "--workspace",
            str(tmp_path / "cli_ws"),
            str(clean_csv),
        ],
        stdout=out_ok,
        tenant_context=_TEST_CTX,
    )
    assert rc_ok == 0
    payload_ok = json.loads(out_ok.getvalue())
    assert payload_ok["quality_status"] == "PASS"
    assert clean_csv.read_bytes() == orig_bytes

    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text(
        "customer_id,invoice_date,net_amount,currency\n"
        ",2026-03-01,-10.00,USD\n",
        encoding="utf-8",
    )
    out_bad = io.StringIO()
    rc_bad = main(
        [
            "assess-quality",
            "--config",
            str(cfg_path),
            "--workspace",
            str(tmp_path / "cli_ws"),
            "--dataset-id",
            "sales_bad",
            str(bad_csv),
        ],
        stdout=out_bad,
        tenant_context=_TEST_CTX,
    )
    assert rc_bad == 1
    payload_bad = json.loads(out_bad.getvalue())
    assert payload_bad["has_critical_errors"] is True
    assert payload_bad["quality_status"] == "FAIL"
    assert len(payload_bad["output_artifacts"]) == 12
    assert load_quality_config(cfg_path).expose_actual_values is False
    # Verify determinism of same config/rules across repeated runs.
    r1 = assess_data_quality(
        (SourceRecord("r1", "ds", "f1", "", 1, {"customer_id": "001", "net_amount": "5.00"}),),
        replace(load_quality_config(cfg_path)),
        execution_id=ExecutionId("exec_" + "a" * 32),
        job_id=JobId("job_" + "b" * 32),
    )
    r2 = assess_data_quality(
        (SourceRecord("r1", "ds", "f1", "", 1, {"customer_id": "001", "net_amount": "5.00"}),),
        replace(load_quality_config(cfg_path)),
        execution_id=ExecutionId("exec_" + "a" * 32),
        job_id=JobId("job_" + "b" * 32),
    )
    assert r1.scorecard.to_dict() == r2.scorecard.to_dict()
    assert [e.exception_id for e in r1.exceptions] == [e.exception_id for e in r2.exceptions]
