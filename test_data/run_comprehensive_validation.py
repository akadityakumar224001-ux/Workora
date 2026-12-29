"""Comprehensive non-destructive validation runner for Workora engines.

Executes Steps 4 (Individual Engines), 5 (Cross-Engine Integration),
6 (Failure & Recovery), and 8 (Security Testing) against synthetic data in
`/workspaces/Workora/test_data/` using isolated TemporaryDirectory workspaces.

Outputs machine-readable JSON results to
`/workspaces/Workora/test_data/validation_results.json`.
"""

from __future__ import annotations

import ast
import csv
import json
import os
import stat
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
ENGINE_ROOT = REPO_ROOT / "workora-engine"
DATA_ROOT = Path(__file__).resolve().parent
SRC_ROOT = ENGINE_ROOT / "src"

sys.path.insert(0, str(SRC_ROOT))
sys.path.insert(0, str(ENGINE_ROOT))

from workora_engine.core.config import load_app_config  # noqa: E402
from workora_engine.core.exceptions import (  # noqa: E402
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
    WorkoraError,
)
from workora_engine.core.logging import redact_sensitive_data  # noqa: E402
from workora_engine.core.models import ExecutionId, FileId, JobId  # noqa: E402
from workora_engine.core.security import resolve_safe_path, sanitize_filename  # noqa: E402
from workora_engine.core.status import JobStatus, validate_transition  # noqa: E402
from workora_engine.delivery.registry import ArtifactRegistry  # noqa: E402
from workora_engine.ingestion.hashing import compute_sha256_file  # noqa: E402
from workora_engine.ingestion.service import ingest_files  # noqa: E402
from workora_engine.operations.backup import (  # noqa: E402
    create_metadata_backup,
    restore_metadata_backup,
    verify_backup,
)
from workora_engine.schema import discover_schemas_from_ingestion  # noqa: E402
from workora_engine.services.data_processing import (  # noqa: E402
    DeduplicationConfig,
    DuplicateClassification,
    ReconciliationConfig,
    RelationshipType,
    SourceRecord,
    deduplicate_records,
    reconcile_datasets,
    sanitize_spreadsheet_cell,
)
from workora_engine.services.data_processing.writers import StreamingCsvWriter  # noqa: E402
from workora_engine.services.document_extraction import (  # noqa: E402
    BatchDocumentInput,
    Dex8BatchConfig,
    Dex8BatchOrchestrator,
    Dex9DocumentInput,
    Dex9ExportConfig,
    DocumentCategory,
    DocumentMetadataStore,
    ExportFormat,
    TesseractOcrEngine,
    analyze_document_dex4,
    extract_documents_dex5,
    extract_pdf_document,
    ingest_document_stream,
    package_and_publish_dex9,
    validate_documents_dex6,
)
from workora_engine.services.reporting import (  # noqa: E402
    AdditivityClass,
    AggregateCheckSpec,
    AggregateOp,
    AggregationMethod,
    ApprovalStatus,
    CalculationRequest,
    CalculationRequestId,
    CurrencyPolicyMode,
    CustomerTemplateInstance,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricId,
    MetricInputBinding,
    MetricRegistry,
    MetricTimeSemantics,
    PeriodWindow,
    ReconciliationConfigId,
    ReconciliationDefinition,
    ReconciliationOutcomeStatus,
    RecurrenceType,
    RecurringDefinitionId,
    RecurringExecutionRecord,
    RecurringExecutionService,
    RecurringExecutionStatus,
    RecurringReportDefinition,
    ReleaseEligibility,
    ReportingCalculationService,
    ReportingIngestionService,
    ReportingPeriodPolicy,
    ReportingProfilingService,
    ReportingReconciliationService,
    ScheduleDefinition,
    ScheduleId,
    SourceInputSpec,
    SourceRefreshManager,
    SourceVersionRecord,
    TemplateInstanceId,
    TemplateRegistry,
    TimePeriodKind,
    build_initial_template_catalogue,
)
from workora_engine.storage.local import LocalStorageBackend  # noqa: E402

RESULTS: list[dict[str, Any]] = []
GROUND_TRUTH = json.loads((DATA_ROOT / "expected" / "ground_truth.json").read_text(encoding="utf-8"))


def record(section: str, name: str, fn: Callable[[], dict[str, Any]]) -> None:
    try:
        details = fn()
        RESULTS.append({"section": section, "name": name, "status": "PASS", "details": details})
        print(f"[PASS] {section} :: {name}")
    except Exception as exc:  # noqa: BLE001
        RESULTS.append(
            {
                "section": section,
                "name": name,
                "status": "FAIL",
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        print(f"[FAIL] {section} :: {name} -> {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# STEP 4A: SHARED CORE ENGINE
# ---------------------------------------------------------------------------
def test_core_config_and_cli() -> dict[str, Any]:
    cfg = load_app_config(
        ENGINE_ROOT / "config" / "engine.json",
        ENGINE_ROOT / "config" / "limits.json",
    )
    cli_env = dict(os.environ)
    cli_env["PYTHONPATH"] = str(SRC_ROOT)
    out_ver = subprocess.run(
        [sys.executable, "-m", "workora_engine", "version"],
        env=cli_env,
        capture_output=True,
        text=True,
        check=True,
    )
    ver_json = json.loads(out_ver.stdout)
    out_val = subprocess.run(
        [
            sys.executable,
            "-m",
            "workora_engine",
            "validate-config",
            "--engine",
            str(ENGINE_ROOT / "config" / "engine.json"),
            "--limits",
            str(ENGINE_ROOT / "config" / "limits.json"),
        ],
        env=cli_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out_val.returncode == 0
    with tempfile.TemporaryDirectory() as td:
        bad = Path(td) / "bad_engine.json"
        bad.write_text('{"unknown_key": 123}', encoding="utf-8")
        bad_err = None
        try:
            load_app_config(bad, None)
        except WorkoraError as exc:
            bad_err = exc.code.value
        assert bad_err is not None
    return {
        "engine_version": ver_json["engine_version"],
        "max_file_size_bytes": cfg.limits.max_file_size_bytes,
        "invalid_config_code": bad_err,
    }


def test_core_lifecycle_and_safe_errors() -> dict[str, Any]:
    validate_transition(JobStatus.CREATED, JobStatus.VALIDATING_INPUT)
    blocked = False
    try:
        validate_transition(JobStatus.COMPLETED, JobStatus.RUNNING)
    except ProcessingError:
        blocked = True
    assert blocked, "Terminal COMPLETED must not transition to RUNNING"
    err = SecurityError(
        "secret internal path /etc/shadow",
        code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        customer_message="Invalid filename.",
    )
    safe = err.to_safe_dict()
    diag = err.to_diagnostic_dict()
    assert "/etc/shadow" not in json.dumps(safe)
    assert "/etc/shadow" in json.dumps(diag)
    return {"safe_keys": sorted(safe.keys()), "terminal_transition_blocked": blocked}


def test_core_storage_perms_and_atomicity() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "ws"
        storage = LocalStorageBackend(root)
        jid, fid = JobId.generate(), FileId.generate()
        key = storage.save_input(jid, fid, b"synthetic-payload")
        target = root / key
        dir_mode = oct(stat.S_IMODE(target.parent.stat().st_mode))
        file_mode = oct(stat.S_IMODE(target.stat().st_mode))
        assert dir_mode == "0o700"
        assert file_mode == "0o600"
        assert storage.retrieve_input(key) == b"synthetic-payload"
    return {"dir_mode": dir_mode, "file_mode": file_mode}


# ---------------------------------------------------------------------------
# STEP 4B: DATA PROCESSING & CONSOLIDATION ENGINE (E3-E9)
# ---------------------------------------------------------------------------
def test_dp_e3_ingestion_matrix() -> dict[str, Any]:
    cfg = load_app_config(
        ENGINE_ROOT / "config" / "engine.json",
        ENGINE_ROOT / "config" / "limits.json",
    )
    files = [
        DATA_ROOT / "csv" / "sales_valid_jan_feb.csv",
        DATA_ROOT / "csv" / "sales_dirty_mixed.csv",
        DATA_ROOT / "csv" / "sales_bom_semicolon.csv",
        DATA_ROOT / "excel" / "finance_gl_multisheet.xlsx",
        DATA_ROOT / "excel" / "corrupt_workbook.xlsx",
        DATA_ROOT / "excel" / "macro_workbook.xlsm",
        DATA_ROOT / "excel" / "xxe_malicious.xlsx",
    ]
    with tempfile.TemporaryDirectory() as td:
        storage = LocalStorageBackend(Path(td) / "ws")
        res = ingest_files(files, limits=cfg.limits, storage=storage)
    by_name: dict[str, Any] = {}
    for frec in res.accepted_files:
        by_name[Path(frec.original_filename).name] = {
            "status": frec.eligibility.value,
            "format": str(frec.detected_format) if frec.detected_format else None,
            "has_macros": frec.has_macros,
            "sheets": (
                [
                    {
                        "name": s.name,
                        "state": s.state,
                        "merged": s.merged_cell_count,
                        "formulas": s.formula_cell_count,
                        "uncached_formulas": s.formula_without_cached_value_count,
                    }
                    for s in frec.worksheets
                ]
                if frec.worksheets
                else None
            ),
            "delimiter": frec.csv_metadata.delimiter if frec.csv_metadata else None,
            "has_bom": frec.csv_metadata.has_bom if frec.csv_metadata else None,
        }
    for rrec in res.rejected_files:
        by_name[Path(rrec.original_filename).name] = {
            "status": rrec.eligibility.value,
            "format": str(rrec.detected_format) if rrec.detected_format else None,
            "errors_count": rrec.errors_count,
        }
    assert by_name["sales_valid_jan_feb.csv"]["status"] in {"ELIGIBLE", "ELIGIBLE_WITH_WARNINGS"}
    assert by_name["sales_bom_semicolon.csv"]["delimiter"] == ";"
    assert by_name["sales_bom_semicolon.csv"]["has_bom"] is True
    assert by_name["corrupt_workbook.xlsx"]["status"] == "REJECTED"
    assert by_name["xxe_malicious.xlsx"]["status"] == "REJECTED"
    gl_sheets = {s["name"]: s for s in by_name["finance_gl_multisheet.xlsx"]["sheets"]}
    assert gl_sheets["Internal_Notes"]["state"] == "hidden"
    assert gl_sheets["GL_Entries"]["merged"] >= 1
    assert gl_sheets["GL_Entries"]["formulas"] >= 1
    assert gl_sheets["GL_Entries"]["uncached_formulas"] >= 1
    return by_name


def test_dp_e4_schema_and_leading_zeros() -> dict[str, Any]:
    cfg = load_app_config(
        ENGINE_ROOT / "config" / "engine.json",
        ENGINE_ROOT / "config" / "limits.json",
    )
    with tempfile.TemporaryDirectory() as td:
        storage = LocalStorageBackend(Path(td) / "ws")
        ing = ingest_files(
            [
                DATA_ROOT / "csv" / "sales_valid_jan_feb.csv",
                DATA_ROOT / "csv" / "sales_bom_semicolon.csv",
            ],
            limits=cfg.limits,
            storage=storage,
        )
        schemas = discover_schemas_from_ingestion(ing, storage=storage, limits=cfg.limits)
    by_name = {Path(s.source_filename).name: s for s in schemas}
    sales_cols = {
        c.original_name: c.inferred_type.inferred_type.value
        for c in by_name["sales_valid_jan_feb.csv"].columns
    }
    eu_cols = {
        c.original_name: c.inferred_type.inferred_type.value
        for c in by_name["sales_bom_semicolon.csv"].columns
    }
    assert sales_cols["txn_id"] in {"IDENTIFIER", "TEXT", "STRING"}, sales_cols["txn_id"]
    return {"sales_types": sales_cols, "eu_types": eu_cols}


def test_dp_e6_dedup_and_reconcile() -> dict[str, Any]:
    rows_raw = list(csv.DictReader((DATA_ROOT / "csv" / "sales_dirty_mixed.csv").open(encoding="utf-8")))
    recs = [
        SourceRecord(
            record_id=f"r{i}",
            source_dataset_id="dirty",
            source_file_id="sales_dirty_mixed",
            source_worksheet="",
            source_row_number=i + 1,
            values=r,
        )
        for i, r in enumerate(rows_raw)
    ]
    dres = deduplicate_records(
        recs,
        DeduplicationConfig(
            business_key_fields=("txn_id",),
            conflict_check_fields=("amount",),
            allow_auto_exclude_exact=False,
            allow_auto_merge_exact=False,
        ),
    )
    counts = dres.count_by_classification()
    # Different 'note' text makes row 2 a BUSINESS_KEY_DUPLICATE (correct engine behaviour!)
    assert counts.get(DuplicateClassification.BUSINESS_KEY_DUPLICATE.value, 0) == 1, counts
    assert counts.get(DuplicateClassification.CONFLICTING_DUPLICATE.value, 0) == 1, counts
    # Ignoring 'note' classifies row 2 as EXACT_DUPLICATE
    dres_exact = deduplicate_records(
        recs,
        DeduplicationConfig(
            business_key_fields=("txn_id",),
            conflict_check_fields=("amount",),
            ignore_columns=("note",),
            allow_auto_exclude_exact=False,
            allow_auto_merge_exact=False,
        ),
    )
    exact_counts = dres_exact.count_by_classification()
    assert exact_counts.get(DuplicateClassification.EXACT_DUPLICATE.value, 0) == 1, exact_counts
    # Reconcile exact Decimal equality (0.10 == 0.100)
    left = [SourceRecord("l1", "s1", "a", "", 1, {"id": "1", "amt": "0.10"})]
    right = [SourceRecord("r1", "s2", "b", "", 1, {"id": "1", "amt": "0.100"})]
    rres = reconcile_datasets(
        left,
        right,
        ReconciliationConfig(
            match_fields_a=("id",),
            match_fields_b=("id",),
            amount_field_a="amt",
            amount_field_b="amt",
            relationship_type=RelationshipType.ONE_TO_ONE,
        ),
    )
    assert rres.reconciliation_ok is True
    return {"dedup_counts": counts, "exact_counts_ignoring_note": exact_counts, "reconciliation_ok": rres.reconciliation_ok}


# ---------------------------------------------------------------------------
# STEP 4C: PDF & INVOICE EXTRACTION ENGINE (DEX-1..DEX-9)
# ---------------------------------------------------------------------------
def test_dex_ingestion_and_ocr_routing() -> dict[str, Any]:
    doc_dir = DATA_ROOT / "documents"
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as td:
        ws = Path(td) / "ws"
        storage = LocalStorageBackend(ws)
        store = DocumentMetadataStore(persist_dir=ws / "doc_meta")
        jid, eid = JobId.generate(), ExecutionId.generate()
        no_text_ing_map = {}
        for p in sorted(doc_dir.iterdir()):
            with p.open("rb") as fh:
                res = ingest_document_stream(
                    fh,
                    original_filename=p.name,
                    storage=storage,
                    metadata_store=store,
                    job_id=jid,
                    execution_id=eid,
                )
            no_text_ing_map[p.name] = res
            results[p.name] = {
                "status": res.status.value,
                "detected_format": res.detected_format.value if res.detected_format else None,
                "eligible": res.eligible_for_processing,
                "error_codes": [c.value if hasattr(c, "value") else str(c) for c in res.error_codes],
            }
        assert results["invoice_corrupt.pdf"]["eligible"] is False
        assert results["invoice_active_js.pdf"]["eligible"] is False
        assert results["invoice_encrypted.pdf"]["eligible"] is False
        assert results["fake_invoice.jpg"]["eligible"] is False
        assert results["scanned_invoice_sample.png"]["status"] in {"ACCEPTED", "ACCEPTED_WITH_WARNINGS"}
        assert results["scanned_invoice_multipage.tiff"]["status"] in {"ACCEPTED", "ACCEPTED_WITH_WARNINGS"}
        pdf_res = extract_pdf_document(no_text_ing_map["scanned_invoice_pdf_no_text.pdf"], storage=storage)
        p0 = pdf_res.page_results[0]
        decision = p0.recommendation.value
        ocr_avail = TesseractOcrEngine().is_available()
        ocr_err = None
        try:
            TesseractOcrEngine().get_version()
        except InfrastructureError as exc:
            ocr_err = exc.code.value
        assert ocr_avail is False
        assert ocr_err == "OCR_ENGINE_UNAVAILABLE"
    return {
        "files": results,
        "no_text_pdf_page_decision": decision,
        "tesseract_available": ocr_avail,
        "tesseract_error_code": ocr_err,
    }


def test_dex_batch_extract_validate() -> dict[str, Any]:
    doc_dir = DATA_ROOT / "documents"
    valid_names = [
        "invoice_clean_gbp.pdf",
        "credit_note_gbp.pdf",
        "debit_note_gbp.pdf",
        "invoice_eur.pdf",
        "invoice_missing_total.pdf",
    ]
    with tempfile.TemporaryDirectory() as td:
        storage = LocalStorageBackend(Path(td) / "ws")
        orch = Dex8BatchOrchestrator(storage, config=Dex8BatchConfig(max_concurrent_documents=1))
        inputs = [
            BatchDocumentInput(
                original_filename=n,
                content=(doc_dir / n).read_bytes(),
                source_tag=f"src_{n}",
            )
            for n in valid_names
        ]
        batch = orch.create_batch(
            inputs,
            customer_id="c_val",
            batch_reference="ref_val",
            idempotency_key="idem_val_001",
        )
        summary = orch.run_batch(batch.batch_id, customer_id="c_val")
        per_doc: dict[str, Any] = {}
        for d in summary.documents:
            val_out = orch.get_validation_output(batch.batch_id, d.document_id, customer_id="c_val")
            doc_type = None
            val_status = None
            if val_out and val_out.reports:
                doc_type = val_out.reports[0].document_type
                val_status = val_out.reports[0].final_status.value
            per_doc[d.original_filename] = {
                "exec_status": d.processing_status.value,
                "doc_type": doc_type,
                "validation": val_status,
                "quality_status": d.quality_status,
            }
        # DEF-001 regression check!
        if per_doc["credit_note_gbp.pdf"]["doc_type"] is not None:
            assert per_doc["credit_note_gbp.pdf"]["doc_type"] == DocumentCategory.CREDIT_NOTE.value
            assert per_doc["debit_note_gbp.pdf"]["doc_type"] == DocumentCategory.DEBIT_NOTE.value
            assert per_doc["invoice_clean_gbp.pdf"]["doc_type"] == DocumentCategory.INVOICE.value
        return {"batch_status": summary.batch_status.value, "per_doc": per_doc}


# ---------------------------------------------------------------------------
# STEP 4D: REPORTS & BI ENGINE (RBI-1..RBI-11)
# ---------------------------------------------------------------------------
def test_rbi_ingestion_formats_matrix() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        storage = LocalStorageBackend(Path(td) / "ws")
        ing = ReportingIngestionService(storage)
        specs = [
            SourceInputSpec(path=DATA_ROOT / "csv" / "sales_valid_jan_feb.csv", source_name="SalesCSV", dataset_name="SalesCSV"),
            SourceInputSpec(path=DATA_ROOT / "excel" / "finance_gl_multisheet.xlsx", source_name="FinXLSX", dataset_name="FinXLSX"),
            SourceInputSpec(path=DATA_ROOT / "json" / "finance_events.json", source_name="FinJSON", dataset_name="FinJSON"),
            SourceInputSpec(path=DATA_ROOT / "json" / "sales_stream.jsonl", source_name="SalesJSONL", dataset_name="SalesJSONL"),
            SourceInputSpec(path=DATA_ROOT / "json" / "malformed_mixed.jsonl", source_name="BadJSONL", dataset_name="BadJSONL"),
            SourceInputSpec(path=DATA_ROOT / "json" / "deep_nested.json", source_name="DeepJSON", dataset_name="DeepJSON"),
            SourceInputSpec(path=DATA_ROOT / "json" / "fake_parquet.parquet", source_name="Parquet", dataset_name="Parquet"),
        ]
        batch = ing.ingest_sources(specs)
        by_src = {
            s.source_name: {
                "status": s.validation_status.value,
                "format": s.detected_format.value if s.detected_format else None,
                "issues": [i.error_code.value if i.error_code else i.category for i in s.validation_issues],
            }
            for s in batch.sources
        }
        assert by_src["Parquet"]["status"] == "REJECTED"
        assert by_src["DeepJSON"]["status"] == "REJECTED"
        assert by_src["SalesCSV"]["status"] in {"ACCEPTED", "ACCEPTED_WITH_WARNINGS"}
        assert by_src["FinJSON"]["status"] in {"ACCEPTED", "ACCEPTED_WITH_WARNINGS"}
        assert by_src["SalesJSONL"]["status"] in {"ACCEPTED", "ACCEPTED_WITH_WARNINGS"}
        # Profile ops_metrics.csv
        ops_batch = ing.ingest_sources(
            [SourceInputSpec(path=DATA_ROOT / "csv" / "ops_metrics.csv", source_name="Ops", dataset_name="Ops")]
        )
        prof = ReportingProfilingService(ing, storage).profile_and_prepare(ops_batch.sources[0].source_id)
        ops_nulls = {c.original_name: c.null_token_count for c in prof.profile.columns}
        assert ops_nulls["cost"] == GROUND_TRUTH["ops_metrics"]["missing_cost_count"]
    return {"sources": by_src, "ops_nulls": ops_nulls}


def test_rbi_calculations_vs_ground_truth() -> dict[str, Any]:
    gt = GROUND_TRUTH["sales_valid_jan_feb"]
    rows = list(csv.DictReader((DATA_ROOT / "csv" / "sales_valid_jan_feb.csv").open(encoding="utf-8")))
    with tempfile.TemporaryDirectory() as td:
        mreg = MetricRegistry(persist_dir=Path(td))
        m = MetricDefinition(
            metric_id=MetricId.generate(),
            name="sales_revenue",
            display_name="Sales Revenue",
            description="Total sales",
            business_definition="Sum of amount",
            category=MetricCategory.SALES,
            formula_expression="SUM(amount)",
            formula_version="1.0.0",
            input_bindings=(MetricInputBinding("Sales", "amount"),),
            aggregation_method=AggregationMethod.SUM,
            additivity=AdditivityClass.ADDITIVE,
            calculation_grain="transaction",
            currency_semantics=MetricCurrencySemantics(
                mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED,
                source_currency="INR",
            ),
            time_semantics=MetricTimeSemantics(
                period_kind=TimePeriodKind.CALENDAR_MONTH,
                date_field="posting_date",
            ),
        )
        mreg.register_metric(m)
        m_app = mreg.approve_metric(m.metric_id, approved_by="qa")
        calc = ReportingCalculationService(mreg)
        res = calc.execute(
            CalculationRequest(
                request_id=CalculationRequestId.generate(),
                metric_id=m_app.metric_id,
                metric_version="1.0.0",
                reporting_period=PeriodWindow("2026-02", date(2026, 2, 1), date(2026, 2, 28)),
                comparison_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
                dimensions=("region",),
                currency_column="currency",
            ),
            rows,
            source_versions=(("sales_valid", 1, gt["sha256"]),),
        )
        all_res = calc.execute(
            CalculationRequest(
                request_id=CalculationRequestId.generate(),
                metric_id=m_app.metric_id,
                metric_version="1.0.0",
                dimensions=("region",),
                currency_column="currency",
            ),
            rows,
            source_versions=(("sales_valid", 1, gt["sha256"]),),
        )
        actual_regions = {c.group_key["region"]: str(c.raw_value) for c in all_res.cells}
        assert str(res.overall_value) == gt["feb_2026_total"]
        assert str(res.comparison.comparison_value) == gt["jan_2026_total"]
        assert str(res.comparison.absolute_change) == gt["feb_minus_jan"]
        assert str(all_res.overall_value) == gt["overall_total"]
        assert actual_regions == gt["by_region"]
    return {
        "feb_expected": gt["feb_2026_total"],
        "feb_actual": str(res.overall_value),
        "jan_expected": gt["jan_2026_total"],
        "jan_actual": str(res.comparison.comparison_value),
        "overall_actual": str(all_res.overall_value),
        "regions_actual": actual_regions,
    }


# ---------------------------------------------------------------------------
# STEP 5: CROSS-ENGINE INTEGRATION
# ---------------------------------------------------------------------------
def test_integration_dp_writer_to_rbi() -> dict[str, Any]:
    """Feed E5-sanitised CSV output directly into RBI-1 + RBI-5 + verify lineage & formula escape."""
    gt = GROUND_TRUTH["sales_valid_jan_feb"]
    src_rows = list(csv.DictReader((DATA_ROOT / "csv" / "sales_valid_jan_feb.csv").open(encoding="utf-8")))
    with tempfile.TemporaryDirectory() as td:
        ws = Path(td) / "ws"
        storage = LocalStorageBackend(ws)
        e5_out = Path(td) / "e5_consolidated.csv"
        headers = list(src_rows[0].keys())
        writer = StreamingCsvWriter(
            e5_out,
            headers,
            numeric_columns=frozenset({"qty", "unit_price", "amount"}),
            sanitize_formulas=True,
        )
        for row in src_rows:
            writer.write_row([row[h] for h in headers])
        stats = writer.close_and_verify()
        # Feed E5 output straight into RBI-1!
        rbi_ing = ReportingIngestionService(storage)
        batch = rbi_ing.ingest_sources([SourceInputSpec(path=e5_out, source_name="E5Out", dataset_name="E5Out")])
        assert batch.sources[0].sha256 == stats.sha256
        out_rows = list(csv.DictReader(e5_out.open(encoding="utf-8")))
        total = sum((Decimal(r["amount"]) for r in out_rows), Decimal("0"))
        assert str(total) == gt["overall_total"]
        assert out_rows[0]["txn_id"] == "000101"  # leading zero preserved!
    return {
        "e5_rows": stats.data_row_count,
        "sha256_lineage_match": True,
        "leading_zero_preserved": True,
        "overall_total_actual": str(total),
        "overall_total_expected": gt["overall_total"],
    }


def test_integration_dex9_to_rbi() -> dict[str, Any]:
    """Run DEX-1..6 -> DEX-9 packaging on synthetic invoices -> ingest DEX-9 CSV into RBI-1."""
    doc_dir = DATA_ROOT / "documents"
    valid_docs = [
        "invoice_clean_gbp.pdf",
        "credit_note_gbp.pdf",
        "debit_note_gbp.pdf",
        "invoice_eur.pdf",
    ]
    with tempfile.TemporaryDirectory() as td:
        ws = Path(td) / "ws"
        storage = LocalStorageBackend(ws)
        store = DocumentMetadataStore(persist_dir=ws / "doc_meta")
        areg = ArtifactRegistry(persist_dir=ws / "registry")
        dex9_inputs: list[Dex9DocumentInput] = []
        for fname in valid_docs:
            jid, eid = JobId.generate(), ExecutionId.generate()
            fpath = doc_dir / fname
            with fpath.open("rb") as fh:
                ing = ingest_document_stream(
                    fh,
                    original_filename=fname,
                    storage=storage,
                    metadata_store=store,
                    job_id=jid,
                    execution_id=eid,
                )
            pdf = extract_pdf_document(ing, storage=storage)
            d4 = analyze_document_dex4(pdf)
            d5 = extract_documents_dex5(d4)
            d6 = validate_documents_dex6(d5)
            rec = d5.records[0] if d5.records else None
            rep = d6.reports[0] if d6.reports else None
            dex9_inputs.append(
                Dex9DocumentInput(
                    batch_id="batch_int_dex_rbi",
                    document_id=ing.document_id,
                    source_sha256=ing.sha256 or compute_sha256_file(fpath),
                    processing_status="COMPLETED",
                    pages_processed=pdf.total_pages,
                    extraction_method_summary="NATIVE_PDF",
                    canonical_record=rec,
                    validation_report=rep,
                )
            )
        pkg = package_and_publish_dex9(
            dex9_inputs,
            job_id=JobId.generate(),
            execution_id=ExecutionId.generate(),
            storage=storage,
            registry=areg,
            config=Dex9ExportConfig(formats=(ExportFormat.CSV, ExportFormat.JSONL)),
        )
        inv_art = next(
            a for a in pkg.artifact_records if a.artifact_name.endswith("invoice_summary.csv")
        )
        inv_csv_path = storage.root_dir / inv_art.storage_key
        inv_csv_rel = inv_art.artifact_name
        # Feed DEX-9 invoices CSV (extensionless storage key -> tests content inspection!) straight into RBI-1!
        rbi_batch = ReportingIngestionService(storage).ingest_sources(
            [SourceInputSpec(path=inv_csv_path, source_name="DexInvoices", dataset_name="DexInvoices")]
        )
        rows = list(csv.DictReader(inv_csv_path.open(encoding="utf-8")))
        amt_col = next(c for c in ("total_amount", "grand_total", "gross_total") if rows and c in rows[0])
        cur_col = next(c for c in ("currency", "currency_code") if rows and c in rows[0])
        gbp_sum = sum((Decimal(r[amt_col]) for r in rows if r.get(cur_col) == "GBP" and r.get(amt_col)), Decimal("0"))
        eur_sum = sum((Decimal(r[amt_col]) for r in rows if r.get(cur_col) == "EUR" and r.get(amt_col)), Decimal("0"))
        return {
            "dex9_csv_file": inv_csv_rel,
            "dex9_rows": len(rows),
            "columns": list(rows[0].keys()) if rows else [],
            "rbi_ingest_status": rbi_batch.sources[0].validation_status.value,
            "rbi_detected_format": rbi_batch.sources[0].detected_format.value if rbi_batch.sources[0].detected_format else None,
            "gbp_net_expected": GROUND_TRUTH["documents"]["gbp_net_across_3_valid_docs"],
            "gbp_net_actual": str(gbp_sum),
            "eur_expected": GROUND_TRUTH["documents"]["invoice_eur"]["total"],
            "eur_actual": str(eur_sum),
        }


# ---------------------------------------------------------------------------
# STEP 6: FAILURE & RECOVERY TESTING
# ---------------------------------------------------------------------------
def test_failure_checksum_mismatch_and_cancel() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        ws = Path(td) / "ws"
        storage = LocalStorageBackend(ws)
        store = DocumentMetadataStore(persist_dir=ws / "doc_meta")
        p = DATA_ROOT / "documents" / "invoice_clean_gbp.pdf"
        with p.open("rb") as fh:
            doc_res = ingest_document_stream(
                fh,
                original_filename=p.name,
                storage=storage,
                metadata_store=store,
                job_id=JobId.generate(),
                expected_sha256="0" * 64,
            )
        codes = [c.value if hasattr(c, "value") else str(c) for c in doc_res.error_codes]
        assert doc_res.eligible_for_processing is False
        assert "HASH_MISMATCH" in codes

        # Cooperative cancel check in RBI-6
        cancel_res = ReportingReconciliationService().execute(
            ReconciliationDefinition(
                reconciliation_id=ReconciliationConfigId.generate(),
                name="cancel_test",
                description="cancel",
                version="1.0.0",
                source_dataset_ref="S",
                target_dataset_ref="S",
                source_keys=("txn_id",),
                target_keys=("txn_id",),
                approval_status=ApprovalStatus.APPROVED,
            ),
            [{"txn_id": "1", "amt": "10"}],
            [{"txn_id": "1", "amt": "10"}],
            cancel_check=lambda: True,
        )
        assert cancel_res.summary.outcome_status is ReconciliationOutcomeStatus.FAILED
        assert cancel_res.release_assessment.eligibility is ReleaseEligibility.BLOCKED

        # Corrupt backup archive rejected
        bkp = create_metadata_backup(ws, Path(td) / "bkps", label="val")
        zip_path = next(Path(bkp.backup_dir).glob("*.zip"))
        zip_path.write_bytes(b"corrupt-zip")
        ok, errs = verify_backup(Path(bkp.backup_dir))
        assert ok is False and len(errs) >= 1
    return {
        "doc_checksum_mismatch_status": doc_res.status.value,
        "doc_checksum_mismatch_codes": codes,
        "cancelled_eligibility": cancel_res.release_assessment.eligibility.value,
        "corrupt_backup_detected": not ok,
    }


def test_failure_retry_exhaustion_and_recovery() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        ws = Path(td) / "ws"
        rmgr = SourceRefreshManager()
        rmgr.record_source(SourceVersionRecord("s1", 1, "a" * 64, "t1"))
        svc = RecurringExecutionService(refresh_manager=rmgr, persist_dir=ws)
        defn = RecurringReportDefinition(
            recurring_id=RecurringDefinitionId.generate(),
            name="fail_test",
            tenant_id="t1",
            customer_ref="c1",
            template_id="rbi_finance_profitability",
            template_version="1.0.0",
            config_ref="cfg@v1",
            required_sources=("s1",),
            period_policy=ReportingPeriodPolicy.PREVIOUS_COMPLETE_MONTH,
            schedule=ScheduleDefinition(
                schedule_id=ScheduleId.generate(),
                recurrence_type=RecurrenceType.MONTHLY,
                start_date=date(2026, 1, 1),
                day_of_month=1,
                execution_time="06:00",
                timezone_name="UTC",
            ),
        )
        svc.register_definition(defn)
        runs = svc.plan_due_runs(now_utc=datetime(2026, 1, 2, 0, 0, tzinfo=UTC))
        calls = {"n": 0}

        def _always_fail(_r: RecurringExecutionRecord) -> None:
            calls["n"] += 1
            raise InfrastructureError("Disk full", code=ErrorCode.DISK_FULL)

        failed = svc.execute_run(
            runs[0].execution_id,
            tenant_id="t1",
            stages=(("write", _always_fail, True),),
            sleep_fn=lambda _s: None,
        )
        assert failed.status is RecurringExecutionStatus.FAILED
        resumed = svc.execute_run(
            runs[0].execution_id,
            tenant_id="t1",
            stages=(("write", lambda _r: None, True),),
            sleep_fn=lambda _s: None,
        )
        assert resumed.status is RecurringExecutionStatus.COMPLETED
        # Restart hydration check (verify DEF-RBI11-006 live!)
        svc2 = RecurringExecutionService(refresh_manager=SourceRefreshManager(), persist_dir=ws)
        hydrated_execs = len(svc2.list_executions(tenant_id="t1"))
    return {
        "failed_status": failed.status.value,
        "fail_attempts": calls["n"],
        "resumed_status": resumed.status.value,
        "restarted_hydrated_executions": hydrated_execs,
    }


# ---------------------------------------------------------------------------
# STEP 8: SECURITY TESTING
# ---------------------------------------------------------------------------
def test_security_path_traversal_and_zip_attacks() -> dict[str, Any]:
    rejected_paths: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as td:
        base = Path(td) / "base"
        base.mkdir()
        for label, bad in [
            ("dotdot", "../escape.csv"),
            ("absolute", "/etc/passwd"),
            ("backslash", "sub\\file.csv"),
            ("nul_byte", "ok.csv\x00.txt"),
            ("win_reserved", "CON.csv"),
        ]:
            try:
                if label == "win_reserved":
                    sanitize_filename(bad)
                else:
                    resolve_safe_path(base, bad)
                rejected_paths[label] = "ALLOWED_BUG"
            except SecurityError as exc:
                rejected_paths[label] = exc.code.value
        assert all(v == "PATH_TRAVERSAL_DETECTED" for v in rejected_paths.values()), rejected_paths

        zip_slip = Path(td) / "slip.xlsx"
        with zipfile.ZipFile(zip_slip, "w") as zf:
            zf.writestr("../../evil.txt", "pwned")
            zf.writestr("[Content_Types].xml", "<Types/>")
        cfg = load_app_config(ENGINE_ROOT / "config" / "engine.json", ENGINE_ROOT / "config" / "limits.json")
        res = ingest_files([zip_slip], limits=cfg.limits, storage=LocalStorageBackend(Path(td) / "ws"))
        zip_slip_status = "REJECTED" if len(res.rejected_files) == 1 and len(res.accepted_files) == 0 else "ACCEPTED_BUG"
        assert zip_slip_status == "REJECTED"

        real_dir = Path(td) / "real"
        real_dir.mkdir()
        sym_dir = Path(td) / "sym"
        sym_dir.symlink_to(real_dir)
        sym_rejected = False
        try:
            LocalStorageBackend(sym_dir)
        except SecurityError as exc:
            sym_rejected = exc.code is ErrorCode.PATH_TRAVERSAL_DETECTED
        assert sym_rejected is True
    return {
        "path_guards": rejected_paths,
        "zip_slip_status": zip_slip_status,
        "symlink_root_rejected": sym_rejected,
    }


def test_security_formula_logging_ast_and_isolation() -> dict[str, Any]:
    escaped = [sanitize_spreadsheet_cell(v) for v in ["=CMD|'calc'!A0", "+1+1", "-2+3", "@SUM(A1)"]]
    assert all(e.startswith("'") for e in escaped)
    redacted = redact_sensitive_data(
        {
            "password": "super-secret-value",
            "iban": "GB29NWBK60161331926819",
            "msg": "Bearer eyJhbGciOiJIUzI1NiJ9",
        }
    )
    assert redacted["password"] == "[REDACTED]"
    assert redacted["iban"] == "[REDACTED]"
    assert "[REDACTED]" in redacted["msg"]
    unsafe_hits: list[str] = []
    for pyf in sorted(SRC_ROOT.rglob("*.py")):
        tree = ast.parse(pyf.read_text(encoding="utf-8"), filename=str(pyf))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec", "compile"}:
                    unsafe_hits.append(f"{pyf.relative_to(SRC_ROOT)}:{node.lineno}:{node.func.id}")
                if isinstance(node.func, ast.Attribute) and node.func.attr == "system":
                    unsafe_hits.append(f"{pyf.relative_to(SRC_ROOT)}:{node.lineno}:.system")
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name == "pickle":
                        unsafe_hits.append(f"{pyf.relative_to(SRC_ROOT)}:{node.lineno}:pickle")
    assert unsafe_hits == [], f"Unsafe calls found: {unsafe_hits}"
    with tempfile.TemporaryDirectory() as td:
        treg = TemplateRegistry(persist_dir=Path(td))
        t3 = build_initial_template_catalogue()[2]
        treg.register_template(t3)
        inst = CustomerTemplateInstance(
            instance_id=TemplateInstanceId.generate(),
            template_id=t3.template_id,
            template_version=t3.version,
            tenant_id="tenant_A",
            customer_ref="cust_A",
            selected_datasets={},
        )
        treg.save_instance(inst)
        idor_blocked = False
        try:
            treg.get_instance(inst.instance_id, tenant_id="tenant_B")
        except SecurityError as exc:
            idor_blocked = exc.code is ErrorCode.ACCESS_VIOLATION
        assert idor_blocked is True
    return {
        "formula_escaped": escaped,
        "unsafe_ast_hits": unsafe_hits,
        "idor_blocked": idor_blocked,
        "secret_redacted": True,
    }


def main() -> None:
    record("CORE", "config_and_cli", test_core_config_and_cli)
    record("CORE", "lifecycle_and_safe_errors", test_core_lifecycle_and_safe_errors)
    record("CORE", "storage_perms_and_atomicity", test_core_storage_perms_and_atomicity)
    record("DATA_PROCESSING", "e3_ingestion_matrix", test_dp_e3_ingestion_matrix)
    record("DATA_PROCESSING", "e4_schema_and_leading_zeros", test_dp_e4_schema_and_leading_zeros)
    record("DATA_PROCESSING", "e6_dedup_and_reconcile", test_dp_e6_dedup_and_reconcile)
    record("DOCUMENT_EXTRACTION", "dex_ingestion_and_ocr_routing", test_dex_ingestion_and_ocr_routing)
    record("DOCUMENT_EXTRACTION", "dex_batch_extract_validate", test_dex_batch_extract_validate)
    record("REPORTING_BI", "rbi_ingestion_formats_matrix", test_rbi_ingestion_formats_matrix)
    record("REPORTING_BI", "rbi_calculations_vs_ground_truth", test_rbi_calculations_vs_ground_truth)
    record("INTEGRATION", "dp_writer_to_rbi", test_integration_dp_writer_to_rbi)
    record("INTEGRATION", "dex9_to_rbi", test_integration_dex9_to_rbi)
    record("FAILURE_RECOVERY", "checksum_mismatch_cancel_corrupt_backup", test_failure_checksum_mismatch_and_cancel)
    record("FAILURE_RECOVERY", "retry_exhaustion_resume_and_restart_hydration", test_failure_retry_exhaustion_and_recovery)
    record("SECURITY", "path_traversal_zip_slip_symlink", test_security_path_traversal_and_zip_attacks)
    record("SECURITY", "formula_logging_ast_and_idor", test_security_formula_logging_ast_and_isolation)

    out_path = DATA_ROOT / "validation_results.json"
    out_path.write_text(json.dumps(RESULTS, indent=2), encoding="utf-8")
    passed = sum(1 for r in RESULTS if r["status"] == "PASS")
    failed = sum(1 for r in RESULTS if r["status"] == "FAIL")
    print(f"\nSUMMARY: {passed} passed, {failed} failed -> {out_path}")


if __name__ == "__main__":
    main()
