"""Integrity-verified stage checkpoint persistence and recovery (Milestone E8 §8)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.processing.models import (
    CHECKPOINT_FORMAT_VERSION,
    CheckpointRecord,
    StageId,
)
from workora_engine.storage.interfaces import StorageBackend
from workora_engine.storage.tenant import tenant_storage_prefix
from workora_engine.storage.tenant_local import TenantScopedStorageBackend


@dataclass(frozen=True, slots=True)
class CheckpointVerificationResult:
    """Outcome of verifying a stored checkpoint before safe stage resumption."""

    valid: bool
    checkpoint: CheckpointRecord | None
    reason: str
    storage_key: str


class CheckpointManager:
    """Saves, retrieves, and strictly verifies stage checkpoints via StorageBackend."""

    def __init__(self, storage: StorageBackend) -> None:
        self._storage = storage

    def checkpoint_name(self, stage_id: StageId) -> str:
        return f"checkpoint_{stage_id.value.lower()}.json"

    def save_checkpoint(
        self,
        *,
        job_id: JobId,
        execution_id: ExecutionId,
        stage_id: StageId,
        completed_boundary: str,
        input_fingerprint: str,
        config_fingerprint: str,
        pipeline_version: str,
        output_refs: tuple[str, ...],
        lineage_metadata: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> tuple[str, CheckpointRecord]:
        """Persist an atomic, checksum-sealed checkpoint record via StorageBackend."""
        payload_dict = dict(payload)
        payload_hash = canonical_sha256(payload_dict)
        record = CheckpointRecord(
            checkpoint_version=CHECKPOINT_FORMAT_VERSION,
            execution_id=execution_id.value,
            job_id=job_id.value,
            stage_id=stage_id,
            completed_boundary=completed_boundary,
            input_fingerprint=input_fingerprint,
            config_fingerprint=config_fingerprint,
            pipeline_version=pipeline_version,
            output_refs=output_refs,
            lineage_metadata=dict(lineage_metadata),
            payload=payload_dict,
            payload_sha256=payload_hash,
            created_at=utc_now(),
        )
        raw = json.dumps(record.to_dict(), sort_keys=True, indent=2, ensure_ascii=True).encode(
            "utf-8"
        )
        storage_key = self._storage.save_intermediate(
            job_id,
            execution_id,
            f"cp_{stage_id.value.lower()}",
            self.checkpoint_name(stage_id),
            raw,
        )
        return storage_key, record

    def load_and_verify(
        self,
        *,
        job_id: JobId,
        source_execution_id: ExecutionId,
        stage_id: StageId,
        expected_input_fingerprint: str,
        expected_config_fingerprint: str,
        expected_pipeline_version: str,
    ) -> CheckpointVerificationResult:
        """Load and validate a checkpoint; returns invalid on any tamper/drift/missing ref."""
        # Probe expected storage key using LocalStorageBackend convention via save key formula.
        safe_name = self.checkpoint_name(stage_id).replace(".", "_")
        rel_key = (
            f"tmp/{job_id.value}/{source_execution_id.value}/"
            f"cp_{stage_id.value.lower()}/{safe_name}"
        )
        storage_key = (
            f"{tenant_storage_prefix(self._storage.context.tenant_id)}{rel_key}"
            if isinstance(self._storage, TenantScopedStorageBackend)
            else rel_key
        )
        if not self._storage.exists(storage_key):
            return CheckpointVerificationResult(
                valid=False,
                checkpoint=None,
                reason="Checkpoint artifact not found.",
                storage_key=storage_key,
            )

        try:
            raw_bytes = self._storage.retrieve_intermediate(storage_key)
            data = json.loads(raw_bytes.decode("utf-8"))
        except (InfrastructureError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return CheckpointVerificationResult(
                valid=False,
                checkpoint=None,
                reason=f"Checkpoint unreadable or corrupted: {type(exc).__name__}",
                storage_key=storage_key,
            )

        if not isinstance(data, dict):
            return CheckpointVerificationResult(
                valid=False,
                checkpoint=None,
                reason="Checkpoint payload must be a JSON object.",
                storage_key=storage_key,
            )
        if data.get("job_id") != job_id.value or data.get("execution_id") != (
            source_execution_id.value
        ):
            return CheckpointVerificationResult(
                valid=False,
                checkpoint=None,
                reason="Checkpoint job or execution identity mismatch.",
                storage_key=storage_key,
            )
        if isinstance(self._storage, TenantScopedStorageBackend):
            meta_tid = (data.get("lineage_metadata") or {}).get("tenant_id")
            if meta_tid is not None and meta_tid != self._storage.context.tenant_id:
                raise SecurityError(
                    "Checkpoint tenant ownership mismatch.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )

        try:
            version = str(data["checkpoint_version"])
            if version != CHECKPOINT_FORMAT_VERSION:
                return CheckpointVerificationResult(
                    valid=False,
                    checkpoint=None,
                    reason=f"Incompatible checkpoint version: {version}",
                    storage_key=storage_key,
                )
            payload = data["payload"]
            if not isinstance(payload, dict):
                raise ValueError("payload must be an object")
            recorded_hash = str(data["payload_sha256"])
            actual_hash = canonical_sha256(payload)
            if actual_hash != recorded_hash:
                return CheckpointVerificationResult(
                    valid=False,
                    checkpoint=None,
                    reason="Checkpoint payload SHA-256 mismatch (corrupted or modified).",
                    storage_key=storage_key,
                )
            if str(data["input_fingerprint"]) != expected_input_fingerprint:
                return CheckpointVerificationResult(
                    valid=False,
                    checkpoint=None,
                    reason="Input fingerprint changed since checkpoint was created.",
                    storage_key=storage_key,
                )
            if str(data["config_fingerprint"]) != expected_config_fingerprint:
                return CheckpointVerificationResult(
                    valid=False,
                    checkpoint=None,
                    reason="Configuration fingerprint changed since checkpoint was created.",
                    storage_key=storage_key,
                )
            if str(data["pipeline_version"]) != expected_pipeline_version:
                return CheckpointVerificationResult(
                    valid=False,
                    checkpoint=None,
                    reason="Pipeline version changed since checkpoint was created.",
                    storage_key=storage_key,
                )
            out_refs = tuple(str(r) for r in data.get("output_refs", ()))
            for ref in out_refs:
                if ref and not self._storage.exists(ref):
                    return CheckpointVerificationResult(
                        valid=False,
                        checkpoint=None,
                        reason=f"Referenced intermediate output missing: {ref}",
                        storage_key=storage_key,
                    )
            checkpoint = CheckpointRecord(
                checkpoint_version=version,
                execution_id=str(data["execution_id"]),
                job_id=str(data["job_id"]),
                stage_id=StageId(str(data["stage_id"])),
                completed_boundary=str(data["completed_boundary"]),
                input_fingerprint=str(data["input_fingerprint"]),
                config_fingerprint=str(data["config_fingerprint"]),
                pipeline_version=str(data["pipeline_version"]),
                output_refs=out_refs,
                lineage_metadata=dict(data.get("lineage_metadata", {})),
                payload=dict(payload),
                payload_sha256=recorded_hash,
                created_at=datetime.fromisoformat(str(data["created_at"])),
            )
            if checkpoint.stage_id is not stage_id:
                return CheckpointVerificationResult(
                    valid=False,
                    checkpoint=None,
                    reason="Checkpoint stage_id does not match requested stage.",
                    storage_key=storage_key,
                )
            return CheckpointVerificationResult(
                valid=True,
                checkpoint=checkpoint,
                reason="Checkpoint verified.",
                storage_key=storage_key,
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise ProcessingError(
                f"Malformed checkpoint structure: {type(exc).__name__}",
                code=ErrorCode.CHECKPOINT_ERROR,
                stage=stage_id.value,
            ) from exc
