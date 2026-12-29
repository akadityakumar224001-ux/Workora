"""Integrity-verified document checkpoint store backed by shared `StorageBackend` (DEX-8)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from workora_engine.core.exceptions import InfrastructureError
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.services.document_extraction.dex8_models import DocumentCheckpointRecord
from workora_engine.storage.interfaces import StorageBackend
from workora_engine.storage.tenant import tenant_storage_prefix
from workora_engine.storage.tenant_local import TenantScopedStorageBackend


@dataclass(frozen=True, slots=True)
class DocCheckpointLoadResult:
    valid: bool
    checkpoint: DocumentCheckpointRecord | None
    payload: dict[str, Any] | None
    reason: str
    storage_key: str


class DocumentCheckpointStore:
    """Saves and strictly verifies per-document stage checkpoints via `StorageBackend`."""

    def __init__(self, storage: StorageBackend) -> None:
        self._storage = storage

    def _stage_tag(self, document_id: str, stage_name: str) -> str:
        return f"dex8cp_{document_id}_{stage_name.lower()}"

    def _name(self) -> str:
        return "checkpoint.json"

    def expected_key(self, job_id: JobId, execution_id: ExecutionId, document_id: str, stage: str) -> str:  # noqa: E501
        safe_name = self._name().replace(".", "_")
        rel = (
            f"tmp/{job_id.value}/{execution_id.value}/"
            f"{self._stage_tag(document_id, stage)}/{safe_name}"
        )
        if isinstance(self._storage, TenantScopedStorageBackend):
            return f"{tenant_storage_prefix(self._storage.context.tenant_id)}{rel}"
        return rel

    def save(
        self,
        *,
        job_id: JobId,
        execution_id: ExecutionId,
        batch_id: str,
        document_id: str,
        stage_name: str,
        stage_version: str,
        input_fingerprint: str,
        config_fingerprint: str,
        output_ref: str,
        payload: Mapping[str, Any],
    ) -> tuple[str, DocumentCheckpointRecord]:
        payload_dict = dict(payload)
        payload_sha = canonical_sha256(payload_dict)
        cp_id = (
            f"dcp_{hashlib.sha256(f'{batch_id}:{document_id}:{stage_name}:{payload_sha}'.encode()).hexdigest()[:20]}"  # noqa: E501
        )
        rec = DocumentCheckpointRecord(
            checkpoint_id=cp_id,
            batch_id=batch_id,
            document_id=document_id,
            execution_id=execution_id.value,
            stage_name=stage_name,
            stage_version=stage_version,
            input_fingerprint=input_fingerprint,
            config_fingerprint=config_fingerprint,
            output_ref=output_ref,
            output_sha256=payload_sha,
            created_at=utc_now(),
            verified=True,
        )
        envelope = {"meta": rec.to_dict(), "payload": payload_dict}
        raw = json.dumps(envelope, sort_keys=True, ensure_ascii=True).encode("utf-8")
        key = self._storage.save_intermediate(
            job_id,
            execution_id,
            self._stage_tag(document_id, stage_name),
            self._name(),
            raw,
        )
        return key, rec

    def load_and_verify(
        self,
        *,
        job_id: JobId,
        execution_id: ExecutionId,
        document_id: str,
        stage_name: str,
        expected_stage_version: str,
        expected_input_fingerprint: str,
        expected_config_fingerprint: str,
    ) -> DocCheckpointLoadResult:
        key = self.expected_key(job_id, execution_id, document_id, stage_name)
        if not self._storage.exists(key):
            return DocCheckpointLoadResult(
                valid=False,
                checkpoint=None,
                payload=None,
                reason="Checkpoint not found.",
                storage_key=key,
            )
        try:
            raw = self._storage.retrieve_intermediate(key)
            data = json.loads(raw.decode("utf-8"))
        except (InfrastructureError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return DocCheckpointLoadResult(
                valid=False,
                checkpoint=None,
                payload=None,
                reason=f"Checkpoint unreadable: {type(exc).__name__}",
                storage_key=key,
            )
        if not isinstance(data, dict) or not isinstance(data.get("meta"), dict) or not isinstance(data.get("payload"), dict):  # noqa: E501
            return DocCheckpointLoadResult(
                valid=False,
                checkpoint=None,
                payload=None,
                reason="Checkpoint structure invalid or incomplete.",
                storage_key=key,
            )
        meta: dict[str, Any] = data["meta"]
        payload: dict[str, Any] = data["payload"]
        if meta.get("stage_version") != expected_stage_version:
            return DocCheckpointLoadResult(
                valid=False, checkpoint=None, payload=None,
                reason="Checkpoint stage_version mismatch.", storage_key=key,
            )
        if meta.get("input_fingerprint") != expected_input_fingerprint:
            return DocCheckpointLoadResult(
                valid=False, checkpoint=None, payload=None,
                reason="Checkpoint input_fingerprint changed.", storage_key=key,
            )
        if meta.get("config_fingerprint") != expected_config_fingerprint:
            return DocCheckpointLoadResult(
                valid=False, checkpoint=None, payload=None,
                reason="Checkpoint config_fingerprint changed.", storage_key=key,
            )
        if canonical_sha256(payload) != meta.get("output_sha256"):
            return DocCheckpointLoadResult(
                valid=False, checkpoint=None, payload=None,
                reason="Checkpoint payload SHA-256 integrity mismatch.", storage_key=key,
            )
        cp = DocumentCheckpointRecord(
            checkpoint_id=str(meta["checkpoint_id"]),
            batch_id=str(meta["batch_id"]),
            document_id=str(meta["document_id"]),
            execution_id=str(meta["execution_id"]),
            stage_name=str(meta["stage_name"]),
            stage_version=str(meta["stage_version"]),
            input_fingerprint=str(meta["input_fingerprint"]),
            config_fingerprint=str(meta["config_fingerprint"]),
            output_ref=str(meta["output_ref"]),
            output_sha256=str(meta["output_sha256"]),
            verified=True,
        )
        return DocCheckpointLoadResult(
            valid=True, checkpoint=cp, payload=payload, reason="Verified.", storage_key=key
        )


def cleanup_temp_artifacts(
    storage: StorageBackend,
    job_id: JobId,
    execution_id: ExecutionId,
    *,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Cleanup temporary execution artifacts with mandatory dry-run support."""
    if dry_run:
        return {"dry_run": True, "deleted_count": 0, "job_id": job_id.value}
    deleted = storage.delete_temporary(job_id, execution_id)
    return {"dry_run": False, "deleted_count": deleted, "job_id": job_id.value}
