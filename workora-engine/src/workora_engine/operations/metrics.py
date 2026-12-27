"""Lightweight thread-safe operational metrics collector (zero external deps, E10 §4)."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from workora_engine.core.models import utc_now
from workora_engine.core.status import JobStatus
from workora_engine.delivery.models import DeliveryResult
from workora_engine.operations.models import OperationalMetricsSnapshot
from workora_engine.processing.models import PipelineExecutionResult, StageId


class MetricsCollector:
    """Collects non-sensitive job, stage, record, artifact, and resource metrics in memory."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total_jobs = 0
        self._succeeded = 0
        self._warnings = 0
        self._failed = 0
        self._cancelled = 0
        self._input_rejected = 0
        self._total_retries = 0
        self._failures_by_cat: dict[str, int] = {}
        self._records_processed = 0
        self._records_rejected = 0
        self._records_review = 0
        self._files_ingested = 0
        self._artifacts_generated = 0
        self._total_package_bytes = 0
        self._total_duration_ms = 0
        self._peak_memory_bytes: int | None = None
        self._disk_used_bytes: int | None = None
        self._stage_durations_ms: dict[str, int] = {}
        self._execution_ids: list[str] = []

    def record_pipeline_result(self, result: PipelineExecutionResult) -> None:
        status = result.job_record.status
        with self._lock:
            self._total_jobs += 1
            if status is JobStatus.COMPLETED:
                self._succeeded += 1
            elif status is JobStatus.COMPLETED_WITH_WARNINGS:
                self._warnings += 1
            elif status is JobStatus.FAILED:
                self._failed += 1
            elif status is JobStatus.CANCELLED:
                self._cancelled += 1
            elif status is JobStatus.INPUT_REJECTED:
                self._input_rejected += 1

            self._total_retries += result.job_record.retry_count
            self._total_duration_ms += result.job_record.duration_ms or 0
            self._execution_ids.append(result.job_record.execution_id.value)

            ru = result.job_record.resource_usage
            if ru is not None and ru.peak_memory_bytes is not None:
                if (
                    self._peak_memory_bytes is None
                    or ru.peak_memory_bytes > self._peak_memory_bytes
                ):
                    self._peak_memory_bytes = ru.peak_memory_bytes

            for sr in result.stage_results:
                key = sr.stage_id.value
                self._stage_durations_ms[key] = (
                    self._stage_durations_ms.get(key, 0) + sr.duration_ms
                )
                if sr.stage_id is StageId.FILE_INGESTION:
                    self._files_ingested += int(sr.metrics.get("accepted_files", 0))
                elif sr.stage_id is StageId.STANDARDISATION_CONSOLIDATION:
                    self._records_processed += int(sr.metrics.get("input_records", 0))
                    self._records_rejected += int(sr.metrics.get("rejected_records", 0))
                elif sr.stage_id is StageId.DATA_QUALITY_ASSESSMENT:
                    self._records_review += int(sr.metrics.get("total_issues", 0))
                if sr.status.value == "FAILED":
                    cat = sr.error_code or "UNKNOWN"
                    self._failures_by_cat[cat] = self._failures_by_cat.get(cat, 0) + 1

            self._artifacts_generated += len(result.stage_artifacts)

    def record_delivery_result(self, result: DeliveryResult) -> None:
        with self._lock:
            self._total_package_bytes += result.package.total_size_bytes
            self._disk_used_bytes = (self._disk_used_bytes or 0) + result.package.total_size_bytes

    def snapshot(self) -> OperationalMetricsSnapshot:
        with self._lock:
            return OperationalMetricsSnapshot(
                generated_at=utc_now().isoformat(),
                total_jobs=self._total_jobs,
                succeeded_jobs=self._succeeded,
                completed_with_warnings_jobs=self._warnings,
                failed_jobs=self._failed,
                cancelled_jobs=self._cancelled,
                input_rejected_jobs=self._input_rejected,
                total_retries=self._total_retries,
                failures_by_category=dict(self._failures_by_cat),
                records_processed=self._records_processed,
                records_rejected=self._records_rejected,
                records_requiring_review=self._records_review,
                files_ingested=self._files_ingested,
                artifacts_generated=self._artifacts_generated,
                total_package_bytes=self._total_package_bytes,
                total_duration_ms=self._total_duration_ms,
                peak_memory_bytes=self._peak_memory_bytes,
                disk_used_bytes=self._disk_used_bytes,
                stage_durations_ms=dict(self._stage_durations_ms),
                execution_ids=tuple(self._execution_ids),
            )

    def export_json(self, output_path: Path) -> Path:
        snap = self.snapshot()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(snap.to_dict(), sort_keys=True, indent=2, ensure_ascii=True)
        output_path.write_text(payload + "\n", encoding="utf-8")
        os.chmod(output_path, 0o600)
        return output_path

    def render_summary(self) -> str:
        s = self.snapshot()
        return (
            f"jobs={s.total_jobs} (ok={s.succeeded_jobs}, warn={s.completed_with_warnings_jobs}, "
            f"fail={s.failed_jobs}, cancel={s.cancelled_jobs}, rejected={s.input_rejected_jobs}) | "
            f"retries={s.total_retries} | records={s.records_processed} "
            f"(rejected={s.records_rejected}, review={s.records_requiring_review}) | "
            f"files={s.files_ingested} | artifacts={s.artifacts_generated} | "
            f"pkg_bytes={s.total_package_bytes} | duration_ms={s.total_duration_ms}"
        )
