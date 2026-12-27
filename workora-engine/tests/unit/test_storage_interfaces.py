"""Contract tests for provider-neutral storage and metadata interfaces."""

from collections.abc import Sequence

import pytest

from workora_engine.core.models import ExecutionId, FileId, JobId, JobRecord
from workora_engine.core.status import JobStatus, ServiceCode
from workora_engine.storage import MetadataStore, StorageBackend


class _InMemoryStorage(StorageBackend):
    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}

    def save_input(self, job_id: JobId, file_id: FileId, content: bytes) -> str:
        key = f"input/{job_id}/{file_id}"
        self._blobs[key] = content
        return key

    def retrieve_input(self, storage_key: str) -> bytes:
        return self._blobs[storage_key]

    def save_intermediate(
        self, job_id: JobId, execution_id: ExecutionId, stage: str, name: str, content: bytes
    ) -> str:
        key = f"tmp/{job_id}/{execution_id}/{stage}/{name}"
        self._blobs[key] = content
        return key

    def retrieve_intermediate(self, storage_key: str) -> bytes:
        return self._blobs[storage_key]

    def publish_output(
        self, job_id: JobId, execution_id: ExecutionId, name: str, content: bytes
    ) -> str:
        key = f"output/{job_id}/{execution_id}/{name}"
        self._blobs[key] = content
        return key

    def delete_temporary(self, job_id: JobId, execution_id: ExecutionId) -> int:
        prefix = f"tmp/{job_id}/{execution_id}/"
        keys = [k for k in self._blobs if k.startswith(prefix)]
        for k in keys:
            del self._blobs[k]
        return len(keys)

    def generate_reference(self, storage_key: str, *, ttl_seconds: int = 900) -> str:
        return f"mem://{storage_key}?ttl={ttl_seconds}"

    def exists(self, storage_key: str) -> bool:
        return storage_key in self._blobs


class _InMemoryMetadata(MetadataStore):
    def __init__(self) -> None:
        self._jobs: dict[tuple[str, str], JobRecord] = {}
        self.transitions: list[tuple[str, str, JobStatus, JobStatus, str | None]] = []

    def save_job(self, job: JobRecord) -> None:
        self._jobs[(job.job_id.value, job.execution_id.value)] = job

    def get_job(self, job_id: JobId, execution_id: ExecutionId | None = None) -> JobRecord | None:
        if execution_id is not None:
            return self._jobs.get((job_id.value, execution_id.value))
        matches = [j for (jid, _), j in self._jobs.items() if jid == job_id.value]
        return matches[-1] if matches else None

    def record_transition(
        self,
        job_id: JobId,
        execution_id: ExecutionId,
        from_status: JobStatus,
        to_status: JobStatus,
        *,
        reason: str | None = None,
    ) -> None:
        self.transitions.append((job_id.value, execution_id.value, from_status, to_status, reason))

    def find_by_fingerprint(self, idempotency_fingerprint: str) -> Sequence[JobRecord]:
        return [
            j
            for j in self._jobs.values()
            if j.idempotency_fingerprint == idempotency_fingerprint
        ]


def test_abstract_interfaces_cannot_be_instantiated() -> None:
    with pytest.raises(TypeError):
        StorageBackend()  # type: ignore[abstract]
    with pytest.raises(TypeError):
        MetadataStore()  # type: ignore[abstract]


def test_in_memory_storage_and_metadata_contracts() -> None:
    storage = _InMemoryStorage()
    job_id = JobId.generate()
    exec_id = ExecutionId.generate()
    file_id = FileId.generate()

    in_key = storage.save_input(job_id, file_id, b"col1\nval1\n")
    tmp_key = storage.save_intermediate(job_id, exec_id, "stage1", "chunk.csv", b"val1")
    out_key = storage.publish_output(job_id, exec_id, "final.csv", b"col1\nval1\n")

    assert storage.exists(in_key) is True
    assert storage.retrieve_input(in_key) == b"col1\nval1\n"
    assert storage.retrieve_intermediate(tmp_key) == b"val1"
    assert storage.delete_temporary(job_id, exec_id) == 1
    assert storage.exists(tmp_key) is False
    assert storage.exists(out_key) is True
    assert "ttl=60" in storage.generate_reference(out_key, ttl_seconds=60)

    meta = _InMemoryMetadata()
    job = JobRecord(
        job_id=job_id,
        execution_id=exec_id,
        service_code=ServiceCode.DATA_PROCESSING,
        pipeline_version="0.1.0",
        config_version="1.0.0",
        config_fingerprint="c" * 64,
        input_files=(),
    )
    meta.save_job(job)
    meta.record_transition(
        job_id, exec_id, JobStatus.CREATED, JobStatus.VALIDATING_INPUT, reason="start"
    )
    assert meta.get_job(job_id) == job
    assert meta.get_job(job_id, exec_id) == job
    assert len(meta.find_by_fingerprint(job.idempotency_fingerprint)) == 1
    assert len(meta.transitions) == 1
