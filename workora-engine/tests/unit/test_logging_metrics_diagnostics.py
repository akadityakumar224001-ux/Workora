"""Unit tests for E10 logging hardening, redaction, metrics, and read-only diagnostics."""

from __future__ import annotations

import io
import json
import os
import time
from pathlib import Path

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.logging import REDACTED, LogContext, configure_logging
from workora_engine.operations import (
    FailureClass,
    HealthStatus,
    MetricsCollector,
    diagnose_error,
    run_health_diagnostics,
)

_ROOT = Path(__file__).resolve().parents[2]


def test_structured_logging_traceability_redaction_and_broken_stream() -> None:
    buf = io.StringIO()
    logger = configure_logging(level="INFO", component="e10-test", stream=buf)
    ctx = LogContext(
        component="pipeline",
        job_id="job_1",
        execution_id="exec_1",
        stage="FILE_INGESTION",
        stage_id="FILE_INGESTION",
        artifact_id="art_1",
        event_name="stage_completed",
        retry_attempt=2,
        correlation_id="corr_abc",
    )
    logger.info(
        "Done token=supersecret123",
        extra=ctx.to_extra(
            duration_ms=42,
            iban="GB82WEST12345698765432",
            card_number="4111-1111-1111-1111",
            account_number="99887766",
            customer_data={"email": "alice@example.com"},
            invoice_content="secret invoice line",
            raw_record="001,Acme,1000.00",
        ),
    )
    event = json.loads(buf.getvalue().strip())
    assert event["event_name"] == "stage_completed"
    assert event["stage_id"] == "FILE_INGESTION"
    assert event["artifact_id"] == "art_1"
    assert event["retry_attempt"] == 2
    assert event["correlation_id"] == "corr_abc"
    assert event["duration_ms"] == 42
    raw_line = buf.getvalue()
    for leaked in (
        "supersecret123",
        "GB82WEST12345698765432",
        "4111-1111-1111-1111",
        "99887766",
        "alice@example.com",
        "secret invoice line",
        "001,Acme,1000.00",
    ):
        assert leaked not in raw_line
    assert event["iban"] == REDACTED
    assert event["raw_record"] == REDACTED

    # Logging I/O failure MUST NOT raise or corrupt execution.
    class _BrokenStream(io.StringIO):
        def write(self, s: str) -> int:
            raise OSError("broken pipe")

    broken = _BrokenStream()
    safe_logger = configure_logging(level="INFO", component="safe", stream=broken)
    safe_logger.info("should not crash")
    handler = safe_logger.handlers[0]
    assert getattr(handler, "dropped_records") == 1


def test_failure_diagnosis_covers_all_five_classes() -> None:
    assert diagnose_error(InputError("x", code=ErrorCode.EMPTY_FILE)).failure_class is (
        FailureClass.PERMANENT
    )
    assert diagnose_error(
        InfrastructureError("x", code=ErrorCode.STORAGE_UNAVAILABLE)
    ).failure_class is FailureClass.TRANSIENT
    assert diagnose_error(
        ProcessingError("x", code=ErrorCode.RESOURCE_LIMIT_EXCEEDED)
    ).failure_class is FailureClass.RESOURCE
    assert diagnose_error(
        ProcessingError("x", code=ErrorCode.CHECKPOINT_ERROR)
    ).failure_class is FailureClass.INTEGRITY
    assert diagnose_error(
        SecurityError("x", code=ErrorCode.INVALID_FILE_SIGNATURE)
    ).failure_class is FailureClass.INTEGRITY
    assert diagnose_error(RuntimeError("boom")).failure_class is FailureClass.INTERNAL


def test_metrics_collector_export_and_summary(tmp_path: Path) -> None:
    mc = MetricsCollector()
    out_file = mc.export_json(tmp_path / "metrics.json")
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["total_jobs"] == 0
    assert "jobs=0" in mc.render_summary()


def test_health_diagnostics_read_only_and_detects_faults(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    for sub in ("inputs", "tmp", "outputs", "metadata", "registry", "deliveries"):
        (ws / sub).mkdir(parents=True)

    healthy = run_health_diagnostics(
        ws,
        engine_config_path=_ROOT / "config" / "engine.json",
        limits_config_path=_ROOT / "config" / "limits.json",
        min_free_disk_bytes=1,
    )
    assert healthy.overall_status is HealthStatus.HEALTHY

    # Corrupt metadata, corrupt checkpoint, missing published artifact, stale tmp dir.
    bad_job = ws / "metadata" / "jobs" / "j1" / "e1.json"
    bad_job.parent.mkdir(parents=True)
    bad_job.write_text("{corrupt", encoding="utf-8")

    bad_cp = ws / "tmp" / "j1" / "e1" / "cp_x" / "checkpoint_x_json"
    bad_cp.parent.mkdir(parents=True)
    bad_cp.write_text(json.dumps({"payload": {"a": 1}, "payload_sha256": "0" * 64}))
    old_ts = time.time() - 48 * 3600
    os.utime(ws / "tmp" / "j1" / "e1", (old_ts, old_ts))

    bad_art = ws / "registry" / "artifacts" / "art_1.json"
    bad_art.parent.mkdir(parents=True)
    bad_art.write_text(
        json.dumps({"publication_status": "PUBLISHED", "storage_key": "deliveries/missing.csv"})
    )

    degraded = run_health_diagnostics(ws, min_free_disk_bytes=1)
    assert degraded.overall_status is HealthStatus.DEGRADED
    by_name = {c.name: c for c in degraded.checks}
    assert by_name["metadata_store"].status is HealthStatus.DEGRADED
    assert by_name["checkpoints"].status is HealthStatus.DEGRADED
    assert by_name["artifact_registry"].status is HealthStatus.DEGRADED
    assert by_name["pending_cleanup"].status is HealthStatus.WARNING
    # Confirm read-only: corrupt files were NOT removed by diagnostics.
    assert bad_job.exists() and bad_cp.exists()

    # Symlink workspace rejected as UNAVAILABLE.
    sym = tmp_path / "sym_ws"
    sym.symlink_to(ws)
    assert run_health_diagnostics(sym).overall_status is HealthStatus.UNAVAILABLE
