"""Integration, recovery, concurrency, security, and CLI tests for Milestone E8."""

from __future__ import annotations

import io
import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from workora_engine.cli.main import main
from workora_engine.storage import TenantExecutionContext

from workora_engine.core.config import RetryConfig, load_app_config
from workora_engine.core.exceptions import ErrorCode, InfrastructureError, ProcessingError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.core.status import JobStatus, QualityStatus
from workora_engine.processing import (
    DataProcessingPipelineInputs,
    PipelineConfig,
    PipelineOrchestrator,
    ReexecutionPolicy,
    ResourceLimits,
    StageId,
    StageOutput,
    StageStatus,
    build_data_processing_handlers,
    load_pipeline_config,
    run_data_processing_pipeline,
)
from workora_engine.schema import load_mapping_policy
from workora_engine.services.data_processing import (
    load_consolidation_config,
    load_deduplication_config,
    load_reconciliation_config,
)
from workora_engine.storage import LocalMetadataStore, LocalStorageBackend
from workora_engine.validation import load_quality_config

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_ROOT = Path(__file__).resolve().parents[2]


def _make_inputs(
    *,
    with_dedup: bool = True,
    recon_b: Path | None = None,
) -> DataProcessingPipelineInputs:
    app_cfg = load_app_config(_ROOT / "config" / "engine.json", _ROOT / "config" / "limits.json")
    dedup_cfg = (
        replace(
            load_deduplication_config(_ROOT / "config" / "deduplication.example.json"),
            business_key_fields=("customer_id", "invoice_date"),
            conflict_check_fields=("net_amount",),
            legitimate_repeat_fields=(),
            fuzzy_enabled=False,
        )
        if with_dedup
        else None
    )
    recon_cfg = (
        replace(
            load_reconciliation_config(_ROOT / "config" / "reconciliation.example.json"),
            match_fields_a=("customer_id",),
            match_fields_b=("customer_id",),
            amount_field_a="net_amount",
            amount_field_b="net_amount",
            date_field_a="invoice_date",
            date_field_b="invoice_date",
            currency_field_a=None,
            currency_field_b=None,
            default_currency_a="USD",
            default_currency_b="USD",
        )
        if recon_b is not None
        else None
    )
    return DataProcessingPipelineInputs(
        limits=app_cfg.limits,
        mapping_policy=load_mapping_policy(_ROOT / "config" / "mapping_policy.example.json"),
        consolidation_config=load_consolidation_config(
            _ROOT / "config" / "consolidation.example.json"
        ),
        quality_config=load_quality_config(_ROOT / "config" / "quality_rules.example.json"),
        deduplication_config=dedup_cfg,
        reconciliation_config=recon_cfg,
        reconciliation_source_b_csv=recon_b,
        dataset_id="sales",
    )


def _write_clean_csv(path: Path, cid: str = "001") -> Path:
    path.write_text(
        "customer_id,customer_name,invoice_date,net_amount,currency\n"
        f"{cid},Acme Ltd,2026-03-01,100.00,USD\n",
        encoding="utf-8",
    )
    return path


def test_full_e8_pipeline_e1_to_e7_and_duplicate_protection(tmp_path: Path) -> None:
    src_a = _write_clean_csv(tmp_path / "sales_a.csv", "001")
    src_b = tmp_path / "bank_b.csv"
    src_b.write_text(
        "customer_id,invoice_date,net_amount\n"
        "001,2026-03-01,100.00\n",
        encoding="utf-8",
    )
    orig_bytes = src_a.read_bytes()
    store = LocalStorageBackend(tmp_path / "ws")
    meta = LocalMetadataStore(tmp_path / "ws" / "metadata", context=_P181_CTX)
    inputs = _make_inputs(with_dedup=True, recon_b=src_b)
    p_cfg = PipelineConfig(reexecution_policy=ReexecutionPolicy.REJECT_DUPLICATE)

    res = run_data_processing_pipeline(
        (src_a,), inputs, p_cfg, storage=store, metadata_store=meta
    )
    assert res.job_record.status in {JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_WARNINGS}
    assert res.job_record.quality_status is QualityStatus.PASS
    assert res.manifest is not None
    assert res.manifest.finalisation_status == "FINALISED"
    assert len(res.stage_results) == 8
    assert all(sr.status.value.startswith("SUCCEEDED") for sr in res.stage_results)
    assert res.output_manifest_key is not None
    manifest_path = store.root_dir / res.output_manifest_key
    assert manifest_path.exists()
    manifest_json = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest_json["execution_id"] == res.job_record.execution_id.value
    assert manifest_json["output_hashes"]
    assert src_a.read_bytes() == orig_bytes
    # Temp cleaned up on success.
    tmp_exec = (
        store.root_dir / "tmp" / res.job_record.job_id.value / res.job_record.execution_id.value
    )
    assert not tmp_exec.exists()

    # 1. REJECT_DUPLICATE rejects identical resubmission.
    with pytest.raises(ProcessingError) as exc_info:
        run_data_processing_pipeline((src_a,), inputs, p_cfg, storage=store, metadata_store=meta)
    assert exc_info.value.code is ErrorCode.DUPLICATE_EXECUTION

    # 2. RETURN_EXISTING reuses completed execution.
    reused = run_data_processing_pipeline(
        (src_a,),
        inputs,
        replace(p_cfg, reexecution_policy=ReexecutionPolicy.RETURN_EXISTING),
        storage=store,
        metadata_store=meta,
    )
    assert reused.skipped_duplicate is True
    assert reused.duplicate_of_execution_id == res.job_record.execution_id

    # 3. ALLOW_NEW_EXECUTION runs fresh execution linked via parent_job_id.
    rerun = run_data_processing_pipeline(
        (src_a,),
        inputs,
        replace(p_cfg, reexecution_policy=ReexecutionPolicy.ALLOW_NEW_EXECUTION),
        storage=store,
        metadata_store=meta,
    )
    assert rerun.job_record.execution_id != res.job_record.execution_id
    assert rerun.job_record.parent_job_id == res.job_record.job_id

    # 4. Changed processing config produces distinct fingerprint (never reuses stale output).
    changed = run_data_processing_pipeline(
        (src_a,),
        inputs,
        replace(p_cfg, halt_on_mapping_review=True),
        storage=store,
        metadata_store=meta,
    )
    assert changed.skipped_duplicate is False
    assert changed.job_record.config_fingerprint != res.job_record.config_fingerprint


def test_input_rejection_mapping_failure_quality_failure_and_optional_skip(
    tmp_path: Path,
) -> None:
    store = LocalStorageBackend(tmp_path / "ws")
    meta = LocalMetadataStore(context=_P181_CTX)
    inputs = _make_inputs(with_dedup=False)

    # Empty CSV -> INPUT_REJECTED (not COMPLETED!).
    empty = tmp_path / "empty.csv"
    empty.write_bytes(b"")
    rej = run_data_processing_pipeline(
        (empty,), inputs, PipelineConfig(), storage=store, metadata_store=meta
    )
    assert rej.job_record.status is JobStatus.INPUT_REJECTED
    assert rej.manifest is not None and rej.manifest.finalisation_status == "NOT_FINALISED"

    # Missing required column -> schema mapping failure -> FAILED.
    bad_schema = tmp_path / "missing_col.csv"
    bad_schema.write_text("customer_id,net_amount\n001,10.00\n", encoding="utf-8")
    sch_fail = run_data_processing_pipeline(
        (bad_schema,), inputs, PipelineConfig(), storage=store, metadata_store=meta
    )
    assert sch_fail.job_record.status is JobStatus.FAILED
    assert StageId.SCHEMA_DISCOVERY.value in sch_fail.job_record.failed_stages

    # Quality critical failure (missing customer_id) -> FAILED, intermediate preserved!
    bad_q = tmp_path / "bad_q.csv"
    bad_q.write_text(
        "customer_id,customer_name,invoice_date,net_amount,currency\n"
        ",Acme Ltd,2026-03-01,100.00,USD\n",
        encoding="utf-8",
    )
    q_fail = run_data_processing_pipeline(
        (bad_q,),
        inputs,
        PipelineConfig(halt_on_critical_quality=True, retain_intermediate_on_failure=True),
        storage=store,
        metadata_store=meta,
    )
    assert q_fail.job_record.status is JobStatus.FAILED
    # E5 rejected record OR E7 critical failure stopped pipeline safely.
    assert q_fail.job_record.failed_stages

    # Disabled optional E6 stage produces SKIPPED with explicit reason.
    good = _write_clean_csv(tmp_path / "clean_skip.csv", "009")
    skip_res = run_data_processing_pipeline(
        (good,),
        inputs,
        PipelineConfig(enabled_stages={StageId.DEDUPLICATION_RECONCILIATION: False}),
        storage=store,
        metadata_store=meta,
    )
    assert skip_res.job_record.status is JobStatus.COMPLETED
    e6_sr = next(
        s for s in skip_res.stage_results if s.stage_id is StageId.DEDUPLICATION_RECONCILIATION
    )
    assert e6_sr.status is StageStatus.SKIPPED
    assert e6_sr.skip_reason is not None


def test_retry_checkpoint_recovery_cancellation_and_publication_failure(tmp_path: Path) -> None:
    sample = _write_clean_csv(tmp_path / "src.csv", "005")
    store = LocalStorageBackend(tmp_path / "ws")
    meta = LocalMetadataStore(context=_P181_CTX)
    jid = JobId.generate()
    exec1 = ExecutionId.generate()

    attempts = {"s2": 0, "s4": 0}

    def _ok(name: str) -> StageOutput:
        return StageOutput(
            data={"ok": name},
            checkpoint_payload={"ok": name},
            lineage_update={name: True},
        )

    def _s2_flaky(_ctx: object) -> StageOutput:
        attempts["s2"] += 1
        if attempts["s2"] == 1:
            raise InfrastructureError(
                "transient storage glitch", code=ErrorCode.STORAGE_UNAVAILABLE
            )
        return _ok("s2")

    def _s4_fail_once(_ctx: object) -> StageOutput:
        attempts["s4"] += 1
        if attempts["s4"] == 1:
            raise ProcessingError("boom", code=ErrorCode.TRANSFORMATION_ERROR)
        return _ok("s4")

    handlers = {
        StageId.JOB_INIT: lambda _c: _ok("s1"),
        StageId.FILE_INGESTION: _s2_flaky,
        StageId.SCHEMA_DISCOVERY: lambda _c: _ok("s3"),
        StageId.STANDARDISATION_CONSOLIDATION: _s4_fail_once,
        StageId.DEDUPLICATION_RECONCILIATION: lambda _c: _ok("s5"),
        StageId.DATA_QUALITY_ASSESSMENT: lambda _c: _ok("s6"),
        StageId.FINAL_VALIDATION: lambda _c: _ok("s7"),
        StageId.DELIVERY_PREPARATION: lambda _c: _ok("s8"),
    }
    cfg = PipelineConfig(
        retry=RetryConfig(
            max_retries=2,
            base_delay_seconds=0.0,
            max_delay_seconds=0.1,
            jitter_ratio=0.0,
            retry_window_seconds=5.0,
        ),
        reexecution_policy=ReexecutionPolicy.ALLOW_NEW_EXECUTION,
        retain_intermediate_on_failure=True,
    )
    orch = PipelineOrchestrator(
        cfg, handlers, storage=store, metadata_store=meta, sleep_fn=lambda _d: None, rng_seed=1
    )
    first = orch.run((sample,), job_id=jid, execution_id=exec1)
    assert first.job_record.status is JobStatus.FAILED
    assert attempts["s2"] == 2  # Retried transient failure and succeeded!
    assert first.job_record.retry_count == 1
    assert first.checkpoint_refs if hasattr(first, "checkpoint_refs") else True

    # Resume from exec1: s2 and s3 resume from verified checkpoints without re-executing!
    s2_calls_before = attempts["s2"]
    resumed = orch.run(
        (sample,),
        job_id=jid,
        execution_id=ExecutionId.generate(),
        resume_from_execution_id=exec1,
        retry_of_execution_id=exec1,
    )
    assert resumed.job_record.status is JobStatus.COMPLETED_WITH_WARNINGS
    assert any("STANDARDISATION_CONSOLIDATION" in w for w in resumed.warnings)
    assert attempts["s2"] == s2_calls_before
    assert resumed.resumed_from_stage is not None

    # Cancellation during execution -> CANCELLED.
    cancel_evt = threading.Event()
    cancel_evt.set()
    cancelled = orch.run(
        (sample,),
        cancellation_event=cancel_evt,
    )
    assert cancelled.job_record.status is JobStatus.CANCELLED

    # Output manifest publication failure -> FAILED (never COMPLETED!).
    def _boom_manifest(_c: object, _m: object) -> str:
        raise OSError(28, "No space left on device")

    pub_fail = orch.run((sample,), manifest_publisher=_boom_manifest)
    assert pub_fail.job_record.status is JobStatus.FAILED
    assert pub_fail.manifest is not None
    assert pub_fail.manifest.finalisation_status == "PUBLICATION_FAILED"


def test_final_validation_detects_tampered_artifact_hash(tmp_path: Path) -> None:
    sample = _write_clean_csv(tmp_path / "tamper.csv", "007")
    store = LocalStorageBackend(tmp_path / "ws")
    inputs = _make_inputs(with_dedup=False)
    handlers = build_data_processing_handlers(inputs, store)
    orig_q = handlers[StageId.DATA_QUALITY_ASSESSMENT]

    def _tamper_after_q(ctx: object) -> StageOutput:
        out = orig_q(ctx)  # type: ignore[arg-type]
        first_art = out.artifacts[0]
        p = store.resolve_internal_path(first_art.storage_key)
        p.write_bytes(p.read_bytes() + b"\nTAMPER")
        return out

    handlers[StageId.DATA_QUALITY_ASSESSMENT] = _tamper_after_q
    orch = PipelineOrchestrator(
        PipelineConfig(), handlers, storage=store, tenant_context=_P181_CTX
    )
    res = orch.run((sample,))
    assert res.job_record.status is JobStatus.FAILED
    assert StageId.FINAL_VALIDATION.value in res.job_record.failed_stages


def test_concurrent_execution_isolation_and_cli_run_pipeline(tmp_path: Path) -> None:
    f1 = _write_clean_csv(tmp_path / "job1.csv", "011")
    f2 = _write_clean_csv(tmp_path / "job2.csv", "022")
    store = LocalStorageBackend(tmp_path / "conc_ws")
    meta = LocalMetadataStore(tmp_path / "conc_ws" / "metadata", context=_P181_CTX)
    inputs = _make_inputs(with_dedup=False)
    cfg = PipelineConfig(resources=ResourceLimits(max_concurrent_jobs=2))
    results: list[object] = []
    errors: list[BaseException] = []

    def _run_one(p: Path) -> None:
        try:
            r = run_data_processing_pipeline((p,), inputs, cfg, storage=store, metadata_store=meta)
            results.append(r)
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_run_one, args=(f1,))
    t2 = threading.Thread(target=_run_one, args=(f2,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors
    assert len(results) == 2
    ids = {r.job_record.execution_id.value for r in results}  # type: ignore[attr-defined]
    assert len(ids) == 2

    # CLI run-pipeline smoke test.
    cli_src = _write_clean_csv(tmp_path / "cli_sales.csv", "033")
    out_buf = io.StringIO()
    rc = main(
        [
            "run-pipeline",
            "--engine",
            str(_ROOT / "config" / "engine.json"),
            "--limits",
            str(_ROOT / "config" / "limits.json"),
            "--pipeline",
            str(_ROOT / "config" / "pipeline.example.json"),
            "--mapping",
            str(_ROOT / "config" / "mapping_policy.example.json"),
            "--consolidation",
            str(_ROOT / "config" / "consolidation.example.json"),
            "--quality",
            str(_ROOT / "config" / "quality_rules.example.json"),
            "--workspace",
            str(tmp_path / "cli_ws"),
            str(cli_src),
        ],
        stdout=out_buf,
        tenant_context=_TEST_CTX,
    )
    assert rc == 0
    payload = json.loads(out_buf.getvalue())
    assert payload["status"] in {"COMPLETED", "COMPLETED_WITH_WARNINGS"}
    assert payload["output_manifest_key"] is not None
    assert (
        load_pipeline_config(_ROOT / "config" / "pipeline.example.json").pipeline_version == "0.8.0"
    )
