"""Provider-neutral storage and metadata interfaces per WORKORA-ENGINE-001 §19.

Concrete backends (local filesystem + SQLite first; object storage + PostgreSQL
later) will implement these contracts in Milestones E3 and E9.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence

from workora_engine.core.models import (
    ExecutionId,
    FileId,
    JobId,
    JobRecord,
)
from workora_engine.core.status import JobStatus


class StorageBackend(ABC):
    """Abstract blob/file storage backend decoupled from processing engines."""

    @abstractmethod
    def save_input(self, job_id: JobId, file_id: FileId, content: bytes) -> str:
        """Persist raw input bytes and return an opaque internal storage key."""

    @abstractmethod
    def retrieve_input(self, storage_key: str) -> bytes:
        """Retrieve input bytes identified by an opaque storage key."""

    @abstractmethod
    def save_intermediate(
        self,
        job_id: JobId,
        execution_id: ExecutionId,
        stage: str,
        name: str,
        content: bytes,
    ) -> str:
        """Persist intermediate stage data and return its opaque storage key."""

    @abstractmethod
    def retrieve_intermediate(self, storage_key: str) -> bytes:
        """Retrieve intermediate stage bytes identified by an opaque storage key."""

    @abstractmethod
    def publish_output(
        self,
        job_id: JobId,
        execution_id: ExecutionId,
        name: str,
        content: bytes,
    ) -> str:
        """Atomically publish a validated final output and return its storage key."""

    @abstractmethod
    def delete_temporary(self, job_id: JobId, execution_id: ExecutionId) -> int:
        """Delete temporary artifacts for one execution; return count removed."""

    @abstractmethod
    def generate_reference(self, storage_key: str, *, ttl_seconds: int = 900) -> str:
        """Return a secure, scoped reference for authorised access."""

    @abstractmethod
    def exists(self, storage_key: str) -> bool:
        """Return True if an object exists for the given storage key."""


class MetadataStore(ABC):
    """Abstract persistent metadata store for jobs and execution transitions."""

    @abstractmethod
    def save_job(self, job: JobRecord) -> None:
        """Persist a new or updated immutable JobRecord snapshot."""

    @abstractmethod
    def get_job(self, job_id: JobId, execution_id: ExecutionId | None = None) -> JobRecord | None:
        """Fetch a job record (latest execution if `execution_id` is omitted)."""

    @abstractmethod
    def record_transition(
        self,
        job_id: JobId,
        execution_id: ExecutionId,
        from_status: JobStatus,
        to_status: JobStatus,
        *,
        reason: str | None = None,
    ) -> None:
        """Append an auditable job status transition record."""

    @abstractmethod
    def find_by_fingerprint(self, idempotency_fingerprint: str) -> Sequence[JobRecord]:
        """Return previously recorded jobs matching an idempotency fingerprint."""
