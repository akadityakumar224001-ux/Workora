"""Unit tests for core identifiers, immutable models, and fingerprints."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone

import pytest

from workora_engine.core.exceptions import ProcessingError
from workora_engine.core.models import (
    ExecutionId,
    ExecutionManifest,
    FileId,
    InputFileRef,
    JobId,
    JobRecord,
    OutputArtifactRef,
    ResourceUsage,
    canonical_sha256,
    compute_input_fingerprint,
)
from workora_engine.core.status import JobStatus, QualityStatus, ServiceCode

_HASH_A = "a" * 64
_HASH_B = "b" * 64


def test_identifier_generation_and_validation() -> None:
    job_id = JobId.generate()
    exec_id = ExecutionId.generate()
    file_id = FileId.generate()

    assert str(job_id).startswith("job_")
    assert str(exec_id).startswith("exec_")
    assert str(file_id).startswith("file_")

    with pytest.raises(ProcessingError):
        JobId("job_not-valid")
    with pytest.raises(ProcessingError):
        ExecutionId("exec_123")
    with pytest.raises(ProcessingError):
        FileId("../escape")


def test_input_and_output_ref_validation() -> None:
    ref = InputFileRef(
        file_id=FileId.generate(),
        storage_key="inputs/f1.csv",
        display_name="sales.csv",
        detected_format="csv",
        size_bytes=128,
        sha256=_HASH_A,
    )
    assert ref.size_bytes == 128

    with pytest.raises(FrozenInstanceError):
        ref.size_bytes = 256  # type: ignore[misc]

    with pytest.raises(ProcessingError):
        InputFileRef(
            file_id=FileId.generate(),
            storage_key="inputs/f1.csv",
            display_name="sales.csv",
            detected_format="csv",
            size_bytes=-1,
            sha256=_HASH_A,
        )

    with pytest.raises(ProcessingError):
        OutputArtifactRef(
            artifact_id="out_1",
            storage_key="outputs/o1.csv",
            format="csv",
            size_bytes=10,
            sha256="BADHASH",
        )


def test_input_fingerprint_is_order_independent_and_deterministic() -> None:
    f1 = InputFileRef(FileId.generate(), "k1", "a.csv", "csv", 10, _HASH_A)
    f2 = InputFileRef(FileId.generate(), "k2", "b.csv", "csv", 20, _HASH_B)
    assert compute_input_fingerprint([f1, f2]) == compute_input_fingerprint([f2, f1])
    assert canonical_sha256({"b": 1, "a": 2}) == canonical_sha256({"a": 2, "b": 1})


def test_job_record_timestamp_and_quality_invariants() -> None:
    t0 = datetime(2026, 12, 27, 4, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=5)
    t2 = t1 + timedelta(seconds=10)
    f1 = InputFileRef(FileId.generate(), "k1", "a.csv", "csv", 10, _HASH_A)

    job = JobRecord(
        job_id=JobId.generate(),
        execution_id=ExecutionId.generate(),
        service_code=ServiceCode.DATA_PROCESSING,
        pipeline_version="0.1.0",
        config_version="1.0.0",
        config_fingerprint=_HASH_B,
        input_files=(f1,),
        status=JobStatus.COMPLETED,
        created_at=t0,
        started_at=t1,
        completed_at=t2,
        duration_ms=10000,
        resource_usage=ResourceUsage(peak_memory_bytes=1024, temp_disk_bytes=512, cpu_seconds=0.5),
        quality_status=QualityStatus.PASS,
    )
    assert len(job.idempotency_fingerprint) == 64

    with pytest.raises(ProcessingError):
        JobRecord(
            job_id=JobId.generate(),
            execution_id=ExecutionId.generate(),
            service_code=ServiceCode.DATA_PROCESSING,
            pipeline_version="0.1.0",
            config_version="1.0.0",
            config_fingerprint=_HASH_B,
            input_files=(f1,),
            created_at=t0,
            started_at=t0 - timedelta(seconds=1),
        )

    with pytest.raises(ProcessingError):
        JobRecord(
            job_id=JobId.generate(),
            execution_id=ExecutionId.generate(),
            service_code=ServiceCode.DATA_PROCESSING,
            pipeline_version="0.1.0",
            config_version="1.0.0",
            config_fingerprint=_HASH_B,
            input_files=(f1,),
            created_at=datetime(2026, 12, 27, 4, 0, tzinfo=timezone(timedelta(hours=5))),
        )

    with pytest.raises(ProcessingError):
        JobRecord(
            job_id=JobId.generate(),
            execution_id=ExecutionId.generate(),
            service_code=ServiceCode.DATA_PROCESSING,
            pipeline_version="0.1.0",
            config_version="1.0.0",
            config_fingerprint=_HASH_B,
            input_files=(f1,),
            status=JobStatus.COMPLETED,
            quality_status=QualityStatus.FAIL,
        )


def test_execution_manifest_serialization_and_count_validation() -> None:
    artifact = OutputArtifactRef("art_1", "out/a.csv", "csv", 50, _HASH_B, record_count=10)
    ts = datetime(2026, 12, 27, 5, 0, tzinfo=UTC)
    manifest = ExecutionManifest(
        job_id=JobId.generate(),
        execution_id=ExecutionId.generate(),
        service_code=ServiceCode.DATA_PROCESSING,
        pipeline_version="0.1.0",
        config_version="1.0.0",
        config_fingerprint=_HASH_A,
        source_file_hashes=(_HASH_A,),
        output_artifacts=(artifact,),
        record_counts={"output_rows": 10, "input_rows": 10},
        quality_status=QualityStatus.PASS,
        generated_at=ts,
    )
    data = manifest.to_dict()
    assert list(data["record_counts"].keys()) == ["input_rows", "output_rows"]
    assert data["generated_at"] == ts.isoformat()

    with pytest.raises(ProcessingError):
        ExecutionManifest(
            job_id=JobId.generate(),
            execution_id=ExecutionId.generate(),
            service_code=ServiceCode.DATA_PROCESSING,
            pipeline_version="0.1.0",
            config_version="1.0.0",
            config_fingerprint=_HASH_A,
            source_file_hashes=(_HASH_A,),
            output_artifacts=(artifact,),
            record_counts={"input_rows": True},  # bool is not a valid int count
            quality_status=QualityStatus.PASS,
        )
