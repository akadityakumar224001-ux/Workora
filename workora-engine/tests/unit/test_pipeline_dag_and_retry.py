"""Unit tests for Milestone E8 pipeline DAG validation, classification, and bounded retry."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from workora_engine.core.config import RetryConfig
from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
    SecurityError,
)
from workora_engine.processing import (
    ErrorClassification,
    PipelineConfig,
    PipelineDefinition,
    ResourceLimits,
    StageDefinition,
    StageId,
    build_default_data_processing_pipeline,
    classify_error,
    compute_backoff_delay,
    execute_with_retry,
    load_pipeline_config,
    validate_pipeline_definition,
)

_ROOT = Path(__file__).resolve().parents[2]


def test_default_pipeline_dag_order_and_optional_disable() -> None:
    cfg = PipelineConfig(enabled_stages={StageId.DEDUPLICATION_RECONCILIATION: False})
    pipe = build_default_data_processing_pipeline(cfg)
    ordered = validate_pipeline_definition(pipe, cfg)
    ids = [s.stage_id for s in ordered]
    assert ids == [
        StageId.JOB_INIT,
        StageId.FILE_INGESTION,
        StageId.SCHEMA_DISCOVERY,
        StageId.STANDARDISATION_CONSOLIDATION,
        StageId.DEDUPLICATION_RECONCILIATION,
        StageId.DATA_QUALITY_ASSESSMENT,
        StageId.FINAL_VALIDATION,
        StageId.DELIVERY_PREPARATION,
    ]
    assert ordered[4].enabled is False


@pytest.mark.parametrize(
    "mandatory_stage",
    [
        StageId.JOB_INIT,
        StageId.FILE_INGESTION,
        StageId.SCHEMA_DISCOVERY,
        StageId.STANDARDISATION_CONSOLIDATION,
        StageId.DATA_QUALITY_ASSESSMENT,
        StageId.FINAL_VALIDATION,
        StageId.DELIVERY_PREPARATION,
    ],
)
def test_cannot_disable_mandatory_or_security_stages(mandatory_stage: StageId) -> None:
    cfg = PipelineConfig(enabled_stages={mandatory_stage: False})
    pipe = build_default_data_processing_pipeline(cfg)
    with pytest.raises(ProcessingError) as exc_info:
        validate_pipeline_definition(pipe, cfg)
    assert exc_info.value.code is ErrorCode.CONFIGURATION_ERROR


def test_rejects_circular_duplicate_and_unknown_dependencies() -> None:
    cfg = PipelineConfig()
    cycle = PipelineDefinition(
        pipeline_name="cycle",
        pipeline_version="1.0.0",
        config_version="1.0.0",
        stages=(
            StageDefinition(StageId.JOB_INIT, "A", dependencies=(StageId.FILE_INGESTION,)),
            StageDefinition(StageId.FILE_INGESTION, "B", dependencies=(StageId.JOB_INIT,)),
        ),
    )
    with pytest.raises(ProcessingError, match="circular"):
        validate_pipeline_definition(cycle, cfg)

    dup = PipelineDefinition(
        pipeline_name="dup",
        pipeline_version="1.0.0",
        config_version="1.0.0",
        stages=(
            StageDefinition(StageId.JOB_INIT, "A"),
            StageDefinition(StageId.JOB_INIT, "A2"),
        ),
    )
    with pytest.raises(ProcessingError, match="Duplicate"):
        validate_pipeline_definition(dup, cfg)

    unknown = PipelineDefinition(
        pipeline_name="unk",
        pipeline_version="1.0.0",
        config_version="1.0.0",
        stages=(
            StageDefinition(StageId.JOB_INIT, "A", dependencies=(StageId.FINAL_VALIDATION,)),
        ),
    )
    with pytest.raises(ProcessingError, match="unknown stage"):
        validate_pipeline_definition(unknown, cfg)


def test_load_pipeline_config_and_reject_invalid_values(tmp_path: Path) -> None:
    cfg = load_pipeline_config(_ROOT / "config" / "pipeline.example.json")
    assert cfg.pipeline_name == "data_processing_pipeline"
    assert cfg.resources.max_concurrent_jobs == 2

    bad_key = tmp_path / "bad.json"
    bad_key.write_text(json.dumps({"exec_shell": "rm -rf /"}), encoding="utf-8")
    with pytest.raises(ProcessingError) as exc_info:
        load_pipeline_config(bad_key)
    assert exc_info.value.code is ErrorCode.CONFIGURATION_ERROR

    bad_bool = tmp_path / "bad_bool.json"
    bad_bool.write_text(json.dumps({"halt_on_critical_quality": "false"}), encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_pipeline_config(bad_bool)

    bad_res = PipelineConfig(
        resources=ResourceLimits(max_file_size_bytes=20, max_total_input_bytes=10)
    )
    pipe = build_default_data_processing_pipeline(bad_res)
    with pytest.raises(ProcessingError):
        validate_pipeline_definition(pipe, bad_res)


def test_error_classification_covers_all_categories() -> None:
    assert classify_error(InputError("x", code=ErrorCode.EMPTY_FILE)) == (
        ErrorClassification.PERMANENT_VALIDATION,
        ErrorCode.EMPTY_FILE,
        False,
    )
    assert classify_error(InfrastructureError("x", code=ErrorCode.STORAGE_UNAVAILABLE)) == (
        ErrorClassification.TRANSIENT_INFRASTRUCTURE,
        ErrorCode.STORAGE_UNAVAILABLE,
        True,
    )
    assert classify_error(ProcessingError("x", code=ErrorCode.RESOURCE_LIMIT_EXCEEDED)) == (
        ErrorClassification.RESOURCE_LIMIT,
        ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        False,
    )
    assert classify_error(ProcessingError("x", code=ErrorCode.CONFIGURATION_ERROR)) == (
        ErrorClassification.CONFIGURATION,
        ErrorCode.CONFIGURATION_ERROR,
        False,
    )
    assert classify_error(DataError("x", code=ErrorCode.QUALITY_THRESHOLD_EXCEEDED)) == (
        ErrorClassification.DATA_QUALITY,
        ErrorCode.QUALITY_THRESHOLD_EXCEEDED,
        False,
    )
    assert classify_error(ProcessingError("x", code=ErrorCode.OUTPUT_VALIDATION_ERROR)) == (
        ErrorClassification.OUTPUT_DELIVERY,
        ErrorCode.OUTPUT_VALIDATION_ERROR,
        False,
    )
    assert classify_error(SecurityError("x", code=ErrorCode.PATH_TRAVERSAL_DETECTED)) == (
        ErrorClassification.SECURITY,
        ErrorCode.PATH_TRAVERSAL_DETECTED,
        False,
    )
    assert classify_error(RuntimeError("boom")) == (
        ErrorClassification.PROCESSING,
        ErrorCode.UNEXPECTED_ERROR,
        False,
    )


def test_backoff_and_selective_bounded_retries() -> None:
    rcfg = RetryConfig(
        max_retries=2,
        base_delay_seconds=0.1,
        max_delay_seconds=0.3,
        jitter_ratio=0.2,
        retry_window_seconds=10.0,
    )
    d1 = compute_backoff_delay(1, rcfg, rng_seed=42)
    d2 = compute_backoff_delay(1, rcfg, rng_seed=42)
    assert d1 == d2
    assert 0.08 <= d1 <= 0.12
    assert compute_backoff_delay(5, rcfg, rng_seed=42) <= 0.3

    # Transient failure succeeds on attempt 3.
    calls = {"n": 0}
    sleeps: list[float] = []

    def _flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise InfrastructureError("temp down", code=ErrorCode.STORAGE_UNAVAILABLE)
        return "ok"

    val, attempts, hist = execute_with_retry(
        StageId.FILE_INGESTION,
        _flaky,
        stage_retryable=True,
        retry_cfg=rcfg,
        max_attempts_cap=3,
        deadline_monotonic=time.monotonic() + 30.0,
        sleep_fn=sleeps.append,
        rng_seed=7,
    )
    assert val == "ok"
    assert attempts == 3
    assert len(hist) == 2
    assert len(sleeps) == 2

    # Permanent failure is NEVER retried.
    perm_calls = {"n": 0}

    def _perm() -> str:
        perm_calls["n"] += 1
        raise InputError("bad file", code=ErrorCode.CORRUPTED_FILE)

    with pytest.raises(InputError):
        execute_with_retry(
            StageId.FILE_INGESTION,
            _perm,
            stage_retryable=True,
            retry_cfg=rcfg,
            max_attempts_cap=3,
            deadline_monotonic=time.monotonic() + 30.0,
            sleep_fn=sleeps.append,
        )
    assert perm_calls["n"] == 1

    # Exhausted transient failures preserve attempt history.
    with pytest.raises(InfrastructureError) as exc_info:
        execute_with_retry(
            StageId.FILE_INGESTION,
            lambda: (_ for _ in ()).throw(
                InfrastructureError("still down", code=ErrorCode.STORAGE_UNAVAILABLE)
            ),
            stage_retryable=True,
            retry_cfg=rcfg,
            max_attempts_cap=2,
            deadline_monotonic=time.monotonic() + 30.0,
            sleep_fn=lambda _d: None,
        )
    assert getattr(exc_info.value, "_workora_attempt_count") == 3
    assert len(getattr(exc_info.value, "_workora_retry_history")) == 3
