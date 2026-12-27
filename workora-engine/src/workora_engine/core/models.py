"""Immutable, type-safe core domain models and deterministic fingerprints."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.status import JobStatus, QualityStatus, ServiceCode
from workora_engine.core.version import ENGINE_VERSION

_SHA256_HEX_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_JOB_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^job_[0-9a-f]{32}$")
_EXECUTION_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^exec_[0-9a-f]{32}$")
_FILE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^file_[0-9a-f]{32}$")


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""
    return datetime.now(tz=UTC)


def _require_utc(ts: datetime, *, field_name: str) -> datetime:
    if ts.tzinfo is None or ts.utcoffset() != timedelta(0):
        raise ProcessingError(
            f"{field_name} must be a timezone-aware UTC datetime.",
            code=ErrorCode.INVALID_STATE_TRANSITION,
            details={"field": field_name},
        )
    return ts


def _require_sha256(value: str, *, field_name: str) -> str:
    if not _SHA256_HEX_PATTERN.fullmatch(value):
        raise ProcessingError(
            f"{field_name} must be a 64-character lowercase SHA-256 hex digest.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": field_name},
        )
    return value


def _require_non_negative_int(value: int, *, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ProcessingError(
            f"{field_name} must be a non-negative integer.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": field_name},
        )
    return value


def _require_non_empty_str(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProcessingError(
            f"{field_name} must be a non-empty string.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": field_name},
        )
    return value


def canonical_sha256(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical JSON."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class JobId:
    """Unique identifier for a logical processing job."""

    value: str

    def __post_init__(self) -> None:
        if not _JOB_ID_PATTERN.fullmatch(self.value):
            raise ProcessingError(
                "Invalid JobId format: expected 'job_<32 lowercase hex chars>'.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    @classmethod
    def generate(cls) -> JobId:
        return cls(f"job_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class ExecutionId:
    """Unique identifier for one concrete execution attempt of a job."""

    value: str

    def __post_init__(self) -> None:
        if not _EXECUTION_ID_PATTERN.fullmatch(self.value):
            raise ProcessingError(
                "Invalid ExecutionId format: expected 'exec_<32 lowercase hex chars>'.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    @classmethod
    def generate(cls) -> ExecutionId:
        return cls(f"exec_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class FileId:
    """Internal generated identifier for an untrusted uploaded file."""

    value: str

    def __post_init__(self) -> None:
        if not _FILE_ID_PATTERN.fullmatch(self.value):
            raise ProcessingError(
                "Invalid FileId format: expected 'file_<32 lowercase hex chars>'.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    @classmethod
    def generate(cls) -> FileId:
        return cls(f"file_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class InputFileRef:
    """Metadata reference for an ingested input file (never a raw untrusted path)."""

    file_id: FileId
    storage_key: str
    display_name: str
    detected_format: str
    size_bytes: int
    sha256: str

    def __post_init__(self) -> None:
        _require_non_empty_str(self.storage_key, field_name="storage_key")
        _require_non_empty_str(self.display_name, field_name="display_name")
        _require_non_empty_str(self.detected_format, field_name="detected_format")
        _require_non_negative_int(self.size_bytes, field_name="size_bytes")
        _require_sha256(self.sha256, field_name="sha256")


@dataclass(frozen=True, slots=True)
class OutputArtifactRef:
    """Metadata reference for a verified output deliverable artifact."""

    artifact_id: str
    storage_key: str
    format: str
    size_bytes: int
    sha256: str
    record_count: int | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.artifact_id, field_name="artifact_id")
        _require_non_empty_str(self.storage_key, field_name="storage_key")
        _require_non_empty_str(self.format, field_name="format")
        _require_non_negative_int(self.size_bytes, field_name="size_bytes")
        _require_sha256(self.sha256, field_name="sha256")
        if self.record_count is not None:
            _require_non_negative_int(self.record_count, field_name="record_count")


@dataclass(frozen=True, slots=True)
class ResourceUsage:
    """Optional measured resource metrics recorded during job execution."""

    peak_memory_bytes: int | None = None
    temp_disk_bytes: int | None = None
    cpu_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.peak_memory_bytes is not None:
            _require_non_negative_int(self.peak_memory_bytes, field_name="peak_memory_bytes")
        if self.temp_disk_bytes is not None:
            _require_non_negative_int(self.temp_disk_bytes, field_name="temp_disk_bytes")
        if self.cpu_seconds is not None and (
            isinstance(self.cpu_seconds, bool) or self.cpu_seconds < 0.0
        ):
            raise ProcessingError(
                "cpu_seconds must be a non-negative number.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )


def compute_input_fingerprint(files: Sequence[InputFileRef]) -> str:
    """Compute a deterministic SHA-256 fingerprint over input files regardless of order."""
    canonical = sorted(
        (
            {
                "format": f.detected_format,
                "sha256": f.sha256,
                "size_bytes": f.size_bytes,
            }
            for f in files
        ),
        key=lambda item: (item["sha256"], item["format"], item["size_bytes"]),
    )
    return canonical_sha256(canonical)


@dataclass(frozen=True, slots=True)
class JobRecord:
    """Immutable snapshot of a processing job's metadata and lifecycle state."""

    job_id: JobId
    execution_id: ExecutionId
    service_code: ServiceCode
    pipeline_version: str
    config_version: str
    config_fingerprint: str
    input_files: tuple[InputFileRef, ...]
    status: JobStatus = JobStatus.CREATED
    created_at: datetime = field(default_factory=utc_now)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    current_stage: str | None = None
    completed_stages: tuple[str, ...] = ()
    failed_stages: tuple[str, ...] = ()
    retry_count: int = 0
    duration_ms: int | None = None
    resource_usage: ResourceUsage | None = None
    output_artifacts: tuple[OutputArtifactRef, ...] = ()
    quality_status: QualityStatus | None = None
    error_summary: str | None = None
    parent_job_id: JobId | None = None
    engine_version: str = ENGINE_VERSION

    def __post_init__(self) -> None:
        _require_non_empty_str(self.pipeline_version, field_name="pipeline_version")
        _require_non_empty_str(self.config_version, field_name="config_version")
        _require_sha256(self.config_fingerprint, field_name="config_fingerprint")
        _require_non_negative_int(self.retry_count, field_name="retry_count")
        _require_utc(self.created_at, field_name="created_at")
        if self.duration_ms is not None:
            _require_non_negative_int(self.duration_ms, field_name="duration_ms")
        if self.started_at is not None:
            _require_utc(self.started_at, field_name="started_at")
            if self.started_at < self.created_at:
                raise ProcessingError(
                    "started_at cannot be earlier than created_at.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
        if self.completed_at is not None:
            _require_utc(self.completed_at, field_name="completed_at")
            anchor = self.started_at if self.started_at is not None else self.created_at
            if self.completed_at < anchor:
                raise ProcessingError(
                    "completed_at cannot be earlier than started_at/created_at.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
        if self.status is JobStatus.COMPLETED and self.quality_status is QualityStatus.FAIL:
            raise ProcessingError(
                "A job with QualityStatus.FAIL cannot carry JobStatus.COMPLETED.",
                code=ErrorCode.INVALID_STATE_TRANSITION,
            )

    @property
    def idempotency_fingerprint(self) -> str:
        """Compute composite fingerprint of inputs, pipeline version, and config."""
        return canonical_sha256(
            {
                "config_fingerprint": self.config_fingerprint,
                "input_fingerprint": compute_input_fingerprint(self.input_files),
                "pipeline_version": self.pipeline_version,
                "service_code": self.service_code.value,
            }
        )


@dataclass(frozen=True, slots=True)
class ExecutionManifest:
    """Immutable manifest describing a completed execution and its verified outputs."""

    job_id: JobId
    execution_id: ExecutionId
    service_code: ServiceCode
    pipeline_version: str
    config_version: str
    config_fingerprint: str
    source_file_hashes: tuple[str, ...]
    output_artifacts: tuple[OutputArtifactRef, ...]
    record_counts: Mapping[str, int]
    quality_status: QualityStatus
    warnings_count: int = 0
    exceptions_count: int = 0
    generated_at: datetime = field(default_factory=utc_now)
    engine_version: str = ENGINE_VERSION

    def __post_init__(self) -> None:
        _require_non_empty_str(self.pipeline_version, field_name="pipeline_version")
        _require_non_empty_str(self.config_version, field_name="config_version")
        _require_sha256(self.config_fingerprint, field_name="config_fingerprint")
        for digest in self.source_file_hashes:
            _require_sha256(digest, field_name="source_file_hashes[]")
        for key, count in self.record_counts.items():
            _require_non_empty_str(key, field_name="record_counts key")
            _require_non_negative_int(count, field_name=f"record_counts[{key}]")
        _require_non_negative_int(self.warnings_count, field_name="warnings_count")
        _require_non_negative_int(self.exceptions_count, field_name="exceptions_count")
        _require_utc(self.generated_at, field_name="generated_at")
        object.__setattr__(self, "record_counts", dict(sorted(self.record_counts.items())))

    def to_dict(self) -> dict[str, Any]:
        """Serialize the manifest to a deterministic JSON-compatible dictionary."""
        return {
            "engine_version": self.engine_version,
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "service_code": self.service_code.value,
            "pipeline_version": self.pipeline_version,
            "config_version": self.config_version,
            "config_fingerprint": self.config_fingerprint,
            "source_file_hashes": list(self.source_file_hashes),
            "output_artifacts": [
                {
                    "artifact_id": artifact.artifact_id,
                    "storage_key": artifact.storage_key,
                    "format": artifact.format,
                    "size_bytes": artifact.size_bytes,
                    "sha256": artifact.sha256,
                    "record_count": artifact.record_count,
                }
                for artifact in self.output_artifacts
            ],
            "record_counts": dict(self.record_counts),
            "quality_status": self.quality_status.value,
            "warnings_count": self.warnings_count,
            "exceptions_count": self.exceptions_count,
            "generated_at": self.generated_at.isoformat(),
        }
