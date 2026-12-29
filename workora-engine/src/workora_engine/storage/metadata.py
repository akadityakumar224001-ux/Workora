"""Thread-safe local MetadataStore implementation (in-memory or atomic JSON persistence)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, InfrastructureError
from workora_engine.core.models import (
    ExecutionId,
    InputFileRef,
    JobId,
    JobRecord,
    OutputArtifactRef,
    ResourceUsage,
    utc_now,
)
from workora_engine.core.security import resolve_safe_path, validate_identifier
from workora_engine.core.status import JobStatus, QualityStatus, ServiceCode
from workora_engine.core.version import ENGINE_VERSION
from workora_engine.storage.interfaces import MetadataStore
from workora_engine.storage.tenant import (
    HydrationStatus,
    TenantExecutionContext,
    log_degraded_hydration,
    resolve_tenant_registry_root,
)


def _serialize_job(job: JobRecord) -> dict[str, Any]:
    return {
        "job_id": job.job_id.value,
        "execution_id": job.execution_id.value,
        "service_code": job.service_code.value,
        "pipeline_version": job.pipeline_version,
        "config_version": job.config_version,
        "config_fingerprint": job.config_fingerprint,
        "idempotency_fingerprint": job.idempotency_fingerprint,
        "input_files": [
            {
                "file_id": f.file_id.value,
                "storage_key": f.storage_key,
                "display_name": f.display_name,
                "detected_format": f.detected_format,
                "size_bytes": f.size_bytes,
                "sha256": f.sha256,
            }
            for f in job.input_files
        ],
        "status": job.status.value,
        "created_at": job.created_at.isoformat(),
        "started_at": job.started_at.isoformat() if job.started_at is not None else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at is not None else None,
        "current_stage": job.current_stage,
        "completed_stages": list(job.completed_stages),
        "failed_stages": list(job.failed_stages),
        "retry_count": job.retry_count,
        "duration_ms": job.duration_ms,
        "resource_usage": (
            {
                "peak_memory_bytes": job.resource_usage.peak_memory_bytes,
                "temp_disk_bytes": job.resource_usage.temp_disk_bytes,
                "cpu_seconds": job.resource_usage.cpu_seconds,
            }
            if job.resource_usage is not None
            else None
        ),
        "output_artifacts": [
            {
                "artifact_id": a.artifact_id,
                "storage_key": a.storage_key,
                "format": a.format,
                "size_bytes": a.size_bytes,
                "sha256": a.sha256,
                "record_count": a.record_count,
            }
            for a in job.output_artifacts
        ],
        "quality_status": job.quality_status.value if job.quality_status is not None else None,
        "error_summary": job.error_summary,
        "parent_job_id": job.parent_job_id.value if job.parent_job_id is not None else None,
        "engine_version": job.engine_version,
    }


def _deserialize_job(data: dict[str, Any]) -> JobRecord:
    from workora_engine.core.models import FileId

    ru_raw = data.get("resource_usage")
    ru = (
        ResourceUsage(
            peak_memory_bytes=ru_raw.get("peak_memory_bytes"),
            temp_disk_bytes=ru_raw.get("temp_disk_bytes"),
            cpu_seconds=ru_raw.get("cpu_seconds"),
        )
        if isinstance(ru_raw, dict)
        else None
    )
    return JobRecord(
        job_id=JobId(str(data["job_id"])),
        execution_id=ExecutionId(str(data["execution_id"])),
        service_code=ServiceCode(str(data["service_code"])),
        pipeline_version=str(data["pipeline_version"]),
        config_version=str(data["config_version"]),
        config_fingerprint=str(data["config_fingerprint"]),
        input_files=tuple(
            InputFileRef(
                file_id=FileId(str(item["file_id"])),
                storage_key=str(item["storage_key"]),
                display_name=str(item["display_name"]),
                detected_format=str(item["detected_format"]),
                size_bytes=int(item["size_bytes"]),
                sha256=str(item["sha256"]),
            )
            for item in data.get("input_files", [])
        ),
        status=JobStatus(str(data["status"])),
        created_at=datetime.fromisoformat(str(data["created_at"])),
        started_at=(
            datetime.fromisoformat(str(data["started_at"]))
            if data.get("started_at") is not None
            else None
        ),
        completed_at=(
            datetime.fromisoformat(str(data["completed_at"]))
            if data.get("completed_at") is not None
            else None
        ),
        current_stage=data.get("current_stage"),
        completed_stages=tuple(data.get("completed_stages", ())),
        failed_stages=tuple(data.get("failed_stages", ())),
        retry_count=int(data.get("retry_count", 0)),
        duration_ms=int(data["duration_ms"]) if data.get("duration_ms") is not None else None,
        resource_usage=ru,
        output_artifacts=tuple(
            OutputArtifactRef(
                artifact_id=str(a["artifact_id"]),
                storage_key=str(a["storage_key"]),
                format=str(a["format"]),
                size_bytes=int(a["size_bytes"]),
                sha256=str(a["sha256"]),
                record_count=(
                    int(a["record_count"]) if a.get("record_count") is not None else None
                ),
            )
            for a in data.get("output_artifacts", [])
        ),
        quality_status=(
            QualityStatus(str(data["quality_status"]))
            if data.get("quality_status") is not None
            else None
        ),
        error_summary=data.get("error_summary"),
        parent_job_id=(
            JobId(str(data["parent_job_id"])) if data.get("parent_job_id") is not None else None
        ),
        engine_version=str(data.get("engine_version", ENGINE_VERSION)),
    )


class LocalMetadataStore(MetadataStore):
    """Thread-safe metadata store supporting in-memory or atomic JSON-file persistence.

    Note: A SQLite/PostgreSQL operational database with migrations and backup/restore
    remains scoped for Milestone E9.
    """

    def __init__(
        self,
        persist_dir: Path | None = None,
        *,
        context: TenantExecutionContext,
    ) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[tuple[str, str], JobRecord] = {}
        self._latest_exec_by_job: dict[str, str] = {}
        self._transitions: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._fingerprints: dict[str, list[tuple[str, str]]] = {}
        self._hydration_status = HydrationStatus()
        self._context, self._persist_root = resolve_tenant_registry_root(
            persist_dir, context, label="LocalMetadataStore"
        )
        if self._persist_root is not None:
            self._load_from_disk()

    @property
    def hydration_status(self) -> HydrationStatus:
        return self._hydration_status

    @property
    def context(self) -> TenantExecutionContext:
        return self._context

    @property
    def tenant_id(self) -> str:
        return self._context.tenant_id

    def _atomic_write_json(self, rel_path: str, payload: Any) -> None:
        if self._persist_root is None:
            return
        target = resolve_safe_path(self._persist_root, rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=target.parent, prefix=".meta_", delete=False
            ) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(encoded)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise InfrastructureError(
                f"Failed to persist metadata record: {type(exc).__name__}",
                code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
            ) from exc

    def _load_from_disk(self) -> None:
        if self._persist_root is None:
            return
        loaded = 0
        malformed = 0
        quarantined = 0
        persistence_errors = 0
        jobs_dir = self._persist_root / "jobs"
        if jobs_dir.exists():
            for path in sorted(jobs_dir.rglob("*.json")):
                if path.is_symlink():
                    quarantined += 1
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    job = _deserialize_job(raw)
                except OSError:
                    persistence_errors += 1
                    continue
                except (ValueError, KeyError, TypeError):
                    malformed += 1
                    continue
                key = (job.job_id.value, job.execution_id.value)
                self._jobs[key] = job
                self._latest_exec_by_job[job.job_id.value] = job.execution_id.value
                fp = job.idempotency_fingerprint
                bucket = self._fingerprints.setdefault(fp, [])
                if key not in bucket:
                    bucket.append(key)
                loaded += 1

        trans_dir = self._persist_root / "transitions"
        if trans_dir.exists():
            for path in sorted(trans_dir.rglob("*.json")):
                if path.is_symlink():
                    quarantined += 1
                    continue
                try:
                    raw_t = json.loads(path.read_text(encoding="utf-8"))
                except OSError:
                    persistence_errors += 1
                    continue
                except ValueError:
                    malformed += 1
                    continue
                if isinstance(raw_t, list):
                    jid = path.parent.name
                    eid = path.stem
                    self._transitions[(jid, eid)] = raw_t
                    loaded += 1
                else:
                    malformed += 1
        self._hydration_status = HydrationStatus(
            loaded_count=loaded,
            skipped_malformed_count=malformed,
            quarantined_mismatched_count=quarantined,
            persistence_error_count=persistence_errors,
        )
        log_degraded_hydration("storage.metadata", self._hydration_status)

    def save_job(self, job: JobRecord) -> None:
        key = (job.job_id.value, job.execution_id.value)
        with self._lock:
            self._atomic_write_json(
                f"jobs/{job.job_id.value}/{job.execution_id.value}.json",
                _serialize_job(job),
            )
            self._jobs[key] = job
            self._latest_exec_by_job[job.job_id.value] = job.execution_id.value
            fp = job.idempotency_fingerprint
            bucket = self._fingerprints.setdefault(fp, [])
            if key not in bucket:
                bucket.append(key)

    def get_job(self, job_id: JobId, execution_id: ExecutionId | None = None) -> JobRecord | None:
        with self._lock:
            if execution_id is not None:
                return self._jobs.get((job_id.value, execution_id.value))
            latest = self._latest_exec_by_job.get(job_id.value)
            if latest is None:
                return None
            return self._jobs.get((job_id.value, latest))

    def record_transition(
        self,
        job_id: JobId,
        execution_id: ExecutionId,
        from_status: JobStatus,
        to_status: JobStatus,
        *,
        reason: str | None = None,
    ) -> None:
        key = (job_id.value, execution_id.value)
        entry = {
            "from_status": from_status.value,
            "to_status": to_status.value,
            "reason": reason or "",
            "timestamp": utc_now().isoformat(),
        }
        with self._lock:
            history = list(self._transitions.get(key, ()))
            history.append(entry)
            self._atomic_write_json(
                f"transitions/{job_id.value}/{execution_id.value}.json",
                history,
            )
            self._transitions[key] = history

    def get_transitions(
        self, job_id: JobId, execution_id: ExecutionId
    ) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(dict(item) for item in self._transitions.get(
                (job_id.value, execution_id.value), ()
            ))

    def find_by_fingerprint(self, idempotency_fingerprint: str) -> Sequence[JobRecord]:
        validate_identifier(idempotency_fingerprint, label="idempotency_fingerprint")
        with self._lock:
            keys = self._fingerprints.get(idempotency_fingerprint, ())
            return tuple(self._jobs[k] for k in keys if k in self._jobs)

    def list_jobs(self) -> tuple[JobRecord, ...]:
        with self._lock:
            return tuple(
                sorted(
                    self._jobs.values(),
                    key=lambda j: (j.created_at, j.job_id.value, j.execution_id.value),
                )
            )
