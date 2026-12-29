"""Milestone E11 end-to-end acceptance tests (Scenarios A-E, G-I, lifecycle, security, API)."""

from __future__ import annotations

import csv
import io
import stat
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

import workora_engine
from workora_engine.core.config import load_app_config
from workora_engine.core.exceptions import ErrorCode, InfrastructureError, ProcessingError
from workora_engine.core.logging import configure_logging
from workora_engine.core.status import (
    ALLOWED_JOB_TRANSITIONS,
    ExceptionSeverity,
    JobStatus,
    QualityStatus,
    validate_transition,
)
from workora_engine.delivery import (
    ArtifactRegistry,
    DeliveryPackageConfig,
    DeliveryReason,
    DeliveryService,
    PackageFormat,
    PublicationStatus,
    verify_delivery_package,
)
from workora_engine.exceptions import QualityDimension
from workora_engine.ingestion.service import ingest_files
from workora_engine.processing import (
    DataProcessingPipelineInputs,
    PipelineConfig,
    PipelineOrchestrator,
    ReexecutionPolicy,
    StageId,
    StageOutput,
    run_data_processing_pipeline,
)
from workora_engine.schema import (
    MappingOutcome,
    discover_schemas_from_ingestion,
    load_mapping_policy,
    map_schema_columns,
)
from workora_engine.services.data_processing import (
    ConsolidationSource,
    DeduplicationConfig,
    DuplicateClassification,
    FieldStandardisationConfig,
    MatchStatus,
    OutputFormat,
    ReconciliationConfig,
    RelationshipType,
    SourceRecord,
    consolidate_datasets,
    deduplicate_records,
    load_consolidation_config,
    reconcile_datasets,
)
from workora_engine.storage import LocalMetadataStore, LocalStorageBackend
from workora_engine.validation import (
    QualityAssessmentConfig,
    QualityRule,
    RuleType,
    assess_data_quality,
    load_quality_config,
)
from workora_engine.storage import TenantExecutionContext

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_ROOT = Path(__file__).resolve().parents[2]


def _rec(rid: str, row_no: int, **vals: str) -> SourceRecord:
    return SourceRecord(rid, "ds", "f1", "", row_no, dict(vals))


def _base_inputs(
    *,
    with_xlsx: bool = False,
    with_dedup: bool = True,
    recon_b: Path | None = None,
) -> DataProcessingPipelineInputs:
    app_cfg = load_app_config(_ROOT / "config" / "engine.json", _ROOT / "config" / "limits.json")
    c_cfg = load_consolidation_config(_ROOT / "config" / "consolidation.example.json")
    if with_xlsx:
        c_cfg = replace(c_cfg, output_formats=(OutputFormat.CSV, OutputFormat.XLSX))
    d_cfg = (
        DeduplicationConfig(
            exact_match_enabled=True,
            business_key_fields=("customer_id", "invoice_date"),
            conflict_check_fields=("net_amount",),
            numeric_fields=("net_amount",),
            fuzzy_enabled=False,
        )
        if with_dedup
        else None
    )
    r_cfg = (
        ReconciliationConfig(
            relationship_type=RelationshipType.ONE_TO_ONE,
            match_fields_a=("customer_id",),
            match_fields_b=("customer_id",),
            amount_field_a="net_amount",
            amount_field_b="net_amount",
            date_field_a="invoice_date",
            date_field_b="invoice_date",
            default_currency_a="USD",
            default_currency_b="USD",
            numeric_tolerance=Decimal("0.00"),
            date_tolerance_days=2,
        )
        if recon_b is not None
        else None
    )
    return DataProcessingPipelineInputs(
        limits=app_cfg.limits,
        mapping_policy=load_mapping_policy(_ROOT / "config" / "mapping_policy.example.json"),
        consolidation_config=c_cfg,
        quality_config=load_quality_config(_ROOT / "config" / "quality_rules.example.json"),
        deduplication_config=d_cfg,
        reconciliation_config=r_cfg,
        reconciliation_source_b_csv=recon_b,
        dataset_id="e11_sales",
    )


def test_scenario_a_and_i_multifile_consolidation_packaging_and_data_verification(
    tmp_path: Path,
) -> None:
    """Scenario A + I: multi-file reordered CSV -> XLSX/CSV/ZIP -> independent verification."""
    f1 = tmp_path / "branch_north.csv"
    f1.write_text(
        "customer_id,customer_name,invoice_date,net_amount,currency,notes\n"
        "00010,Acme Ltd,2026-03-01,0.10,USD,first\n"
        "00020,Beta Corp,2026-03-02,0.20,USD,\n",
        encoding="utf-8",
    )
    f2 = tmp_path / "branch_south.csv"
    f2.write_text(
        "net_amount,invoice_date,currency,customer_name,customer_id\n"
        "100.25,2026-03-03,USD,Gamma Inc,00030\n",
        encoding="utf-8",
    )
    store = LocalStorageBackend(tmp_path / "ws")
    meta = LocalMetadataStore(tmp_path / "ws" / "metadata", context=_P181_CTX)
    reg = ArtifactRegistry(tmp_path / "ws" / "registry", context=_TEST_TENANT_CTX)

    res = run_data_processing_pipeline(
        (f1, f2),
        _base_inputs(with_xlsx=True),
        PipelineConfig(),
        storage=store,
        metadata_store=meta,
    )
    assert res.job_record.status is JobStatus.COMPLETED
    assert res.output_manifest_key is not None

    svc = DeliveryService(store, reg, DeliveryPackageConfig(format=PackageFormat.BOTH))
    deliv = svc.build_and_publish_from_manifest(res.output_manifest_key)
    assert deliv.verification.valid is True
    assert deliv.package.zip_key is not None
    assert verify_delivery_package(store.root_dir / deliv.package.zip_key).valid is True

    # Independently reopen consolidated CSV inside delivery package & verify exact Decimal sum!
    assert deliv.package.directory_key is not None
    pkg_dir = store.root_dir / deliv.package.directory_key
    csv_path = pkg_dir / "01_PRIMARY_OUTPUTS" / "consolidated.csv"
    with csv_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 3
    assert sorted(r["customer_id"] for r in rows) == ["00010", "00020", "00030"]
    total = sum((Decimal(r["net_amount"]) for r in rows), Decimal("0.00"))
    assert total == Decimal("100.55")

    # Independently reopen consolidated XLSX and confirm valid OOXML sheet XML + row count.
    xlsx_path = pkg_dir / "01_PRIMARY_OUTPUTS" / "consolidated.xlsx"
    assert zipfile.is_zipfile(xlsx_path)
    with zipfile.ZipFile(xlsx_path, "r") as zf:
        root = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        assert len(root.findall(".//s:sheetData/s:row", ns)) == 4


def test_scenario_b_inconsistent_schemas_review_and_unmapped_retention(tmp_path: Path) -> None:
    """Scenario B: renamed columns, mixed date/numeric formats, extra cols, unmapped kept."""
    f1 = tmp_path / "eu_format.csv"
    f1.write_text(
        "Client,Bill Date,Total Net,account_id,Extra Region\n"
        'Acme,15/03/2026,"1,250.50",001,EMEA\n',
        encoding="utf-8",
    )
    f2 = tmp_path / "ambig_col.csv"
    f2.write_text(
        "customer_id,customer_name,invoice_date,net_amount,payment_amt_note\n"
        "002,Beta,2026-03-16,50.00,paid\n",
        encoding="utf-8",
    )
    app_cfg = load_app_config(_ROOT / "config" / "engine.json", _ROOT / "config" / "limits.json")
    store = LocalStorageBackend(tmp_path / "ws")
    ing = ingest_files((f1, f2), limits=app_cfg.limits, storage=store)
    schemas = discover_schemas_from_ingestion(ing, storage=store, limits=app_cfg.limits)
    policy = load_mapping_policy(_ROOT / "config" / "mapping_policy.example.json")
    mr1 = map_schema_columns(schemas[0], policy)
    mr2 = map_schema_columns(schemas[1], policy)
    assert any(
        m.original_column == "Extra Region" and m.outcome is MappingOutcome.UNMAPPED
        for m in mr1.mappings
    )
    mapped_targets = {m.proposed_canonical_field for m in mr1.auto_approved}
    assert {"customer_id", "customer_name", "invoice_date", "net_amount"} <= mapped_targets

    base_c = load_consolidation_config(_ROOT / "config" / "consolidation.example.json")
    eu_fields = dict(base_c.field_configs)
    eu_fields["invoice_date"] = FieldStandardisationConfig(
        field_name="invoice_date",
        target_type=base_c.field_configs["invoice_date"].target_type,
        required=True,
        allow_null=False,
        input_date_formats=("%d/%m/%Y", "%Y-%m-%d"),
        output_date_format="%Y-%m-%d",
    )
    c_cfg = replace(base_c, field_configs=eu_fields)
    meta_map = {m.file_id.value: m for m in ing.accepted_files}
    fid0, fid1 = schemas[0].source_file_id, schemas[1].source_file_id
    assert fid0 is not None and fid1 is not None
    sources = (
        ConsolidationSource(meta_map[fid0.value], schemas[0], mr1),
        ConsolidationSource(meta_map[fid1.value], schemas[1], mr2),
    )
    c_res = consolidate_datasets(sources, c_cfg, limits=app_cfg.limits, storage=store)
    assert c_res.reconciliation_ok is True
    assert c_res.output_record_count == 2
    assert "extra_region" in c_res.unmapped_columns_retained
    out_csv = next(a for a in c_res.output_artifacts if a.artifact_id == "consolidated_csv")
    with (store.root_dir / out_csv.storage_key).open(encoding="utf-8", newline="") as h:
        out_rows = {r["customer_id"]: r for r in csv.DictReader(h)}
    assert out_rows["001"]["invoice_date"] == "2026-03-15"
    assert out_rows["001"]["net_amount"] == "1250.50"


def test_scenario_c_duplicates_conflicts_and_legitimate_repeats() -> None:
    """Scenario C: exact, business-key, probable fuzzy, conflicting, and legitimate repeat."""
    recs = (
        _rec("1", 1, vendor="V1", inv="INV-1", name="Acme Ltd", amt="100.00", line="1"),
        _rec("2", 2, vendor="V1", inv="INV-1", name="Acme Ltd", amt="100.00", line="1"),
        _rec("3", 3, vendor="V2", inv="INV-2", name="Beta Corp", amt="50.00", line="1"),
        _rec("4", 4, vendor="V2", inv="INV-2", name="Beta Corp", amt="50.00", line="2"),
        _rec("5", 5, vendor="V3", inv="INV-3", name="Gamma Co", amt="75.00", line="1"),
        _rec("6", 6, vendor="V3", inv="INV-3", name="Gamma Co", amt="99.00", line="1"),
        _rec("7", 7, vendor="V4", inv="INV-4", name="Delta Services Ltd", amt="10.00", line="1"),
        _rec("8", 8, vendor="V5", inv="INV-5", name="Delta Service Ltd", amt="10.00", line="1"),
    )
    res = deduplicate_records(
        recs,
        DeduplicationConfig(
            exact_match_enabled=True,
            business_key_fields=("vendor", "inv"),
            conflict_check_fields=("amt",),
            legitimate_repeat_fields=("line",),
            numeric_fields=("amt",),
            fuzzy_enabled=True,
            fuzzy_fields=("name",),
            blocking_fields=("name",),
            blocking_prefix_length=4,
            fuzzy_similarity_threshold=0.80,
        ),
    )
    classes = {g.classification for g in res.groups}
    assert DuplicateClassification.EXACT_DUPLICATE in classes
    assert DuplicateClassification.LEGITIMATE_REPEAT in classes
    assert DuplicateClassification.CONFLICTING_DUPLICATE in classes
    assert DuplicateClassification.PROBABLE_DUPLICATE in classes
    assert len(res.retained_records) == 8
    assert len(res.excluded_records) == 0


def test_scenario_d_reconciliation_decimal_currency_and_ambiguity() -> None:
    """Scenario D: exact, variance, currency mismatch, unmatched A/B, and ambiguous matches."""
    src_a = (
        _rec("a1", 1, ref="R1", amt="0.30", ccy="USD", dt="2026-01-01"),
        _rec("a2", 2, ref="R2", amt="100.00", ccy="USD", dt="2026-01-01"),
        _rec("a3", 3, ref="R3", amt="50.00", ccy="USD", dt="2026-01-01"),
        _rec("a4", 4, ref="R4", amt="20.00", ccy="USD", dt="2026-01-01"),
        _rec("a5", 5, ref="R5", amt="10.00", ccy="USD", dt="2026-01-01"),
    )
    src_b = (
        _rec("b1", 1, ref="R1", amt="0.30", ccy="USD", dt="2026-01-01"),
        _rec("b2", 2, ref="R2", amt="100.05", ccy="USD", dt="2026-01-02"),
        _rec("b3", 3, ref="R3", amt="50.00", ccy="EUR", dt="2026-01-01"),
        _rec("b5a", 4, ref="R5", amt="10.00", ccy="USD", dt="2026-01-01"),
        _rec("b5b", 5, ref="R5", amt="10.00", ccy="USD", dt="2026-01-01"),
        _rec("b6", 6, ref="R6", amt="9.00", ccy="USD", dt="2026-01-01"),
    )
    res = reconcile_datasets(
        src_a,
        src_b,
        ReconciliationConfig(
            relationship_type=RelationshipType.ONE_TO_ONE,
            match_fields_a=("ref",),
            match_fields_b=("ref",),
            amount_field_a="amt",
            amount_field_b="amt",
            currency_field_a="ccy",
            currency_field_b="ccy",
            date_field_a="dt",
            date_field_b="dt",
            numeric_tolerance=Decimal("0.10"),
            date_tolerance_days=2,
        ),
    )
    by_ref = {g.source_a_record_ids[0]: g for g in res.groups if g.source_a_record_ids}
    assert by_ref["a1"].status is MatchStatus.EXACT_MATCH
    assert by_ref["a2"].status is MatchStatus.MATCHED_WITH_VARIANCE
    assert Decimal(by_ref["a2"].variance or "0") == Decimal("-0.05")
    assert by_ref["a3"].status is MatchStatus.CONFLICT
    assert by_ref["a5"].status is MatchStatus.AMBIGUOUS_MATCH
    assert [r.record_id for r in res.unmatched_source_a] == ["a4"]
    assert [r.record_id for r in res.unmatched_source_b] == ["b6"]


def test_scenario_e_quality_failures_and_critical_visibility() -> None:
    """Scenario E: critical failure forces FAIL even with high overall pass rate."""
    recs = tuple(
        _rec(f"r{i}", i, cid=f"C{i:03d}", dt="2026-03-01", amt="10.00", gross="12.00")
        for i in range(1, 21)
    ) + (_rec("rbad", 21, cid="", dt="bad-dt", amt="-5.00", gross="1.00"),)
    cfg = QualityAssessmentConfig(
        rules=(
            QualityRule(
                "nn", "CID", "", "*", ("cid",),
                RuleType.NOT_NULL, QualityDimension.COMPLETENESS, ExceptionSeverity.CRITICAL,
            ),
            QualityRule(
                "dt", "Date", "", "*", ("dt",),
                RuleType.DATE_RANGE, QualityDimension.VALIDITY, ExceptionSeverity.ERROR,
                params={"min": "2026-01-01"},
            ),
            QualityRule(
                "rng", "Range", "", "*", ("amt",),
                RuleType.NUMERIC_RANGE, QualityDimension.VALIDITY, ExceptionSeverity.ERROR,
                params={"min": "0"},
            ),
            QualityRule(
                "xf", "Gross>=Amt", "", "*", ("gross", "amt"),
                RuleType.CROSS_FIELD_VALIDATION, QualityDimension.CONSISTENCY,
                ExceptionSeverity.ERROR, params={"op": "ge", "compare_as": "DECIMAL"},
            ),
        ),
        expose_actual_values=False,
    )
    rep = assess_data_quality(recs, cfg)
    assert rep.scorecard.overall_score is not None and rep.scorecard.overall_score > 90.0
    assert rep.scorecard.has_critical_errors is True
    assert rep.scorecard.quality_status is QualityStatus.FAIL
    assert rep.valid_records + rep.invalid_records + rep.review_required_records == len(recs)
    assert all(e.actual_value_safe is None for e in rep.exceptions)


@pytest.mark.parametrize(
    "fail_stage",
    [
        StageId.FILE_INGESTION,
        StageId.SCHEMA_DISCOVERY,
        StageId.STANDARDISATION_CONSOLIDATION,
        StageId.DEDUPLICATION_RECONCILIATION,
        StageId.DATA_QUALITY_ASSESSMENT,
        StageId.FINAL_VALIDATION,
        StageId.DELIVERY_PREPARATION,
    ],
)
def test_scenario_g_failure_injection_across_every_stage(
    tmp_path: Path, fail_stage: StageId
) -> None:
    """Scenario G: failure at any stage never produces COMPLETED."""
    sample = tmp_path / "f.csv"
    sample.write_text("a\n1\n", encoding="utf-8")
    store = LocalStorageBackend(tmp_path / "ws")

    def _boom(_c: object) -> StageOutput:
        raise InfrastructureError("injected failure", code=ErrorCode.STORAGE_UNAVAILABLE)

    def _ok(_c: object) -> StageOutput:
        return StageOutput(data={}, checkpoint_payload={"ok": True})

    handlers = {sid: (_boom if sid is fail_stage else _ok) for sid in StageId}
    orch = PipelineOrchestrator(
        PipelineConfig(),
        handlers,
        storage=store,
        sleep_fn=lambda _d: None,
        tenant_context=_P181_CTX,
    )
    res = orch.run((sample,))
    assert res.job_record.status is JobStatus.FAILED
    assert fail_stage.value in res.job_record.failed_stages


def test_scenario_h_lifecycle_security_and_public_api(tmp_path: Path) -> None:
    """Scenario H + §4 full 14-state lifecycle + §6 security + §7 public facade."""
    assert workora_engine.ENGINE_NAME == "workora-engine"
    assert hasattr(workora_engine, "run_data_processing_pipeline")
    assert hasattr(workora_engine, "DeliveryService")
    assert hasattr(workora_engine, "run_health_diagnostics")

    assert set(ALLOWED_JOB_TRANSITIONS.keys()) == set(JobStatus)
    for terminal in (
        JobStatus.INPUT_REJECTED,
        JobStatus.COMPLETED,
        JobStatus.COMPLETED_WITH_WARNINGS,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
        JobStatus.EXPIRED,
    ):
        assert ALLOWED_JOB_TRANSITIONS[terminal] == frozenset()
        with pytest.raises(ProcessingError):
            validate_transition(terminal, JobStatus.RUNNING)

    src = tmp_path / "idem.csv"
    src.write_text(
        "customer_id,customer_name,invoice_date,net_amount,currency\n"
        "001,Acme Ltd,2026-03-01,10.00,USD\n",
        encoding="utf-8",
    )
    store = LocalStorageBackend(tmp_path / "ws")
    meta = LocalMetadataStore(tmp_path / "ws" / "metadata", context=_P181_CTX)
    reg = ArtifactRegistry(tmp_path / "ws" / "registry", context=_TEST_TENANT_CTX)
    inputs = _base_inputs(with_dedup=False)

    r1 = run_data_processing_pipeline(
        (src,), inputs, PipelineConfig(), storage=store, metadata_store=meta
    )
    with pytest.raises(ProcessingError) as dup_exc:
        run_data_processing_pipeline(
            (src,), inputs, PipelineConfig(), storage=store, metadata_store=meta
        )
    assert dup_exc.value.code is ErrorCode.DUPLICATE_EXECUTION
    r2 = run_data_processing_pipeline(
        (src,),
        inputs,
        PipelineConfig(reexecution_policy=ReexecutionPolicy.ALLOW_NEW_EXECUTION),
        storage=store,
        metadata_store=meta,
    )
    assert r2.job_record.execution_id != r1.job_record.execution_id
    assert r2.job_record.parent_job_id == r1.job_record.job_id

    buf = io.StringIO()
    log = configure_logging(level="INFO", component="e11-sec", stream=buf)
    log.info("secret check password=MyTopSecretValue99")
    assert "MyTopSecretValue99" not in buf.getvalue()

    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../evil.txt", "nope")
        sym = zipfile.ZipInfo("WORKORA_DELIVERY/sym")
        sym.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(sym, "/etc/passwd")
    assert verify_delivery_package(bad_zip).valid is False

    svc = DeliveryService(store, reg)
    with pytest.raises(Exception):
        svc.retrieve_artifact("../../etc/passwd")

    assert r1.output_manifest_key is not None
    v1 = svc.build_and_publish_from_manifest(r1.output_manifest_key)
    v2 = svc.build_and_publish_from_manifest(
        r1.output_manifest_key,
        delivery_reason=DeliveryReason.CORRECTED_DELIVERY,
    )
    assert v1.package.package_id != v2.package.package_id
    v1_rec = reg.get_package(v1.package.package_id)
    assert v1_rec is not None and v1_rec.publication_status is PublicationStatus.SUPERSEDED
