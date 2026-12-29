"""Orchestration service for RBI-2 profiling snapshots, comparisons, prep & artifacts.

Integrates directly with:
- RBI-1 `ReportingIngestionService` (`open_source_records`, `verify_source_integrity`)
- Shared `LocalStorageBackend` (`0o700`/`0o600` atomic writes)
- Optional E9 `ArtifactRegistry` (`QUALITY_REPORT`, `EXCEPTION_REPORT`, `PROCESSED_DATA`,
  `AUDIT_REPORT`, `MANIFEST`, `EXECUTION_SUMMARY`)
- Structured logging with redaction (`core.logging`)
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, SecurityError
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.core.security import resolve_safe_path
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    PublicationStatus,
)
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.reporting.comparison import (
    compare_dataset_profiles,
    generate_recommendations,
)
from workora_engine.services.reporting.ingestion import ReportingIngestionService
from workora_engine.services.reporting.models import SourceId
from workora_engine.services.reporting.preparation import prepare_dataset
from workora_engine.services.reporting.profiler import profile_source_stream
from workora_engine.services.reporting.profiling_models import (
    CrossFileComparisonReport,
    DatasetProfilingReport,
    PreparationPlan,
    PreparedDatasetRecord,
    ProfilingExecutionBundle,
    RbiProfilingConfig,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant import assert_registry_context_match
from workora_engine.storage.tenant_local import TenantScopedStorageBackend

_logger = get_logger("reporting.profiling")


def _write_json_artifact(
    storage: LocalStorageBackend | TenantScopedStorageBackend,
    rel_key: str,
    payload: Any,
) -> tuple[str, int, str]:
    if not isinstance(storage, TenantScopedStorageBackend):
        raise SecurityError(
            "TenantScopedStorageBackend is strictly required for profiling artifacts.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    if storage.root_dir.is_symlink() or storage.tenant_root_dir.is_symlink():
        raise SecurityError(
            "Storage root must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    top_dir = rel_key.split("/", 1)[0]
    if top_dir and (storage.tenant_root_dir / top_dir).is_symlink():
        raise SecurityError(
            "Profiling output directory must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    target = resolve_safe_path(storage.tenant_root_dir, rel_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".rbip_", delete=False
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise InfrastructureError(
            f"Failed to write RBI-2 JSON artifact: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
            details={"os_errno": exc.errno},
        ) from exc
    return f"tenants/{storage.context.tenant_id}/{rel_key}", len(encoded), digest


class ReportingProfilingService:
    """Reusable RBI-2 profiling, comparison, recommendation & controlled prep service."""

    def __init__(
        self,
        ingestion_service: ReportingIngestionService,
        storage: LocalStorageBackend | TenantScopedStorageBackend,
        *,
        artifact_registry: ArtifactRegistry | None = None,
        config: RbiProfilingConfig | None = None,
    ) -> None:
        self._ingestion = ingestion_service
        self._storage = storage
        self._artifacts = artifact_registry
        self._config = config if config is not None else RbiProfilingConfig()
        self._idempotency: dict[str, ProfilingExecutionBundle] = {}

    @property
    def config(self) -> RbiProfilingConfig:
        return self._config

    def _register_artifact_if_enabled(
        self,
        *,
        artifact_id: str,
        execution_id: ExecutionId,
        job_id: JobId,
        name: str,
        artifact_type: ArtifactType,
        storage_key: str,
        file_format: str,
        mime_type: str,
        size_bytes: int,
        sha256: str,
        lineage_ref: str,
        record_count: int | None = None,
    ) -> str | None:
        if self._artifacts is None:
            return None
        record = ArtifactRecord(
            artifact_id=artifact_id,
            execution_id=execution_id.value,
            job_id=job_id.value,
            artifact_name=name,
            logical_name=name,
            artifact_type=artifact_type,
            original_filename=name,
            storage_key=storage_key,
            file_format=file_format,
            mime_type=mime_type,
            size_bytes=size_bytes,
            sha256=sha256,
            created_at=utc_now(),
            artifact_version="1.0.0",
            source_stage="rbi_profiling_preparation",
            lineage_ref=lineage_ref,
            validation_status=ArtifactValidationStatus.VALID,
            publication_status=PublicationStatus.STAGED,
            record_count=record_count,
            tenant_id=self._artifacts.tenant_id,
        )
        self._artifacts.register_artifact(record)
        return record.artifact_id

    def profile_and_prepare(
        self,
        source_id: SourceId,
        *,
        sheet_name: str | None = None,
        config: RbiProfilingConfig | None = None,
        compare_with_profiles: Sequence[DatasetProfilingReport] = (),
        preparation_plan: PreparationPlan | None = None,
        job_id: JobId | None = None,
        idempotent: bool = True,
    ) -> ProfilingExecutionBundle:
        """Profile an RBI-1 source, compare, recommend, optionally prepare & register."""
        cfg = config if config is not None else self._config
        src = self._ingestion.get_source(source_id)
        # Resolve duplicate submissions transparently to canonical source record.
        if src.storage_key is None and src.duplicate_of_source_id is not None:
            src = self._ingestion.get_source(src.duplicate_of_source_id)

        # Always verify SHA-256 before reading to catch tampered/changed sources!
        check = self._ingestion.verify_source_integrity(src.source_id, raise_on_mismatch=False)
        if not check.intact:
            raise SecurityError(
                f"Source integrity check failed for '{src.source_id.value}': {check.reason}",
                code=(
                    ErrorCode.HASH_MISMATCH
                    if check.actual_sha256 is not None
                    else ErrorCode.SOURCE_INTEGRITY_FAILED
                ),
                customer_message="Source content failed integrity verification before profiling.",
            )

        plan_fp = preparation_plan.config_fingerprint() if preparation_plan else "none"
        cmp_fp = canonical_sha256([p.profile_id.value for p in compare_with_profiles])
        idem_key = canonical_sha256(
            {
                "source_id": src.source_id.value,
                "source_sha256": src.sha256,
                "sheet_name": sheet_name,
                "config_fp": cfg.fingerprint(),
                "plan_fp": plan_fp,
                "cmp_fp": cmp_fp,
            }
        )
        if idempotent and idem_key in self._idempotency:
            prior = self._idempotency[idem_key]
            return replace(prior, reused_from_execution_id=prior.execution_id)

        resolved_job = job_id if job_id is not None else src.job_id
        execution_id = ExecutionId.generate()
        ctx = LogContext(
            component="reporting.profiling",
            job_id=resolved_job.value,
            execution_id=execution_id.value,
            stage="rbi_profiling_preparation",
        )

        # 1. Stream-profile verified RBI-1 source.
        chunks = self._ingestion.open_source_records(
            src.source_id,
            sheet_name=sheet_name,
            chunk_size=cfg.chunk_size_rows,
            verify_checksum=False,  # Verified above immediately before entering stream.
            skip_empty_rows=False,
        )
        profile = profile_source_stream(src, chunks, config=cfg, sheet_name=sheet_name)

        # 2. Cross-file schema & distribution comparisons.
        comparisons = tuple(
            compare_dataset_profiles(other, profile, config=cfg)
            for other in compare_with_profiles
        )

        # 3. Evidence-based, approval-gated recommendations (never auto-applied).
        recommendations = generate_recommendations(profile, comparisons=comparisons)

        # 4. Controlled preparation (ONLY when caller passes an explicit PreparationPlan).
        prepared: PreparedDatasetRecord | None = None
        if preparation_plan is not None:
            if not isinstance(self._storage, TenantScopedStorageBackend):
                raise SecurityError(
                    "TenantScopedStorageBackend is strictly required for dataset preparation.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            prepared = prepare_dataset(
                source=src,
                profile=profile,
                plan=preparation_plan,
                open_chunks=lambda: self._ingestion.open_source_records(
                    src.source_id,
                    sheet_name=sheet_name,
                    chunk_size=cfg.chunk_size_rows,
                    verify_checksum=True,
                    skip_empty_rows=False,
                ),
                storage=self._storage,
                job_id=resolved_job,
                execution_id=execution_id,
                tenant_context=self._ingestion.registry.context,
                max_output_bytes=cfg.max_artifact_bytes,
            )

        # 5. Persist structured JSON outputs atomically under tenants/<tid>/profiling/<job>/<exec>/.
        if not isinstance(self._storage, TenantScopedStorageBackend):
            raise SecurityError(
                "TenantScopedStorageBackend is strictly required for profiling artifacts.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        assert_registry_context_match(
            self._ingestion.registry.context,
            self._storage.context,
            label="ReportingProfilingService",
        )
        if self._artifacts is not None:
            assert_registry_context_match(
                self._storage.context,
                self._artifacts.context,
                label="ReportingProfilingService",
            )
        base_prefix = f"profiling/{resolved_job.value}/{execution_id.value}"
        artifact_ids: list[str] = []
        lineage_ref = f"{src.source_id.value}:{src.source_version}:{profile.profile_id.value}"

        def _persist_and_reg(
            fname: str,
            payload: Any,
            atype: ArtifactType,
            rec_count: int | None = None,
        ) -> tuple[str, int, str]:
            key, sz, sha = _write_json_artifact(self._storage, f"{base_prefix}/{fname}", payload)
            aid = f"art_{execution_id.value[5:17]}_{fname.replace('.', '_')}"
            reg_id = self._register_artifact_if_enabled(
                artifact_id=aid,
                execution_id=execution_id,
                job_id=resolved_job,
                name=fname,
                artifact_type=atype,
                storage_key=key,
                file_format="json",
                mime_type="application/json",
                size_bytes=sz,
                sha256=sha,
                lineage_ref=lineage_ref,
                record_count=rec_count,
            )
            if reg_id is not None:
                artifact_ids.append(reg_id)
            return key, sz, sha

        _k1, _s1, sha_prof = _persist_and_reg(
            "dataset_profile.json",
            profile.to_dict(),
            ArtifactType.QUALITY_REPORT,
            profile.total_rows_profiled,
        )
        _k2, _s2, sha_rec = _persist_and_reg(
            "recommendations.json",
            [r.to_dict() for r in recommendations],
            ArtifactType.AUDIT_REPORT,
            len(recommendations),
        )
        _k3, _s3, sha_cmp = _persist_and_reg(
            "comparisons.json",
            [c.to_dict() for c in comparisons],
            ArtifactType.AUDIT_REPORT,
            len(comparisons),
        )
        exceptions_payload = [
            q.to_dict() for q in profile.quality_observations
        ] + (list(prepared.exceptions) if prepared else [])
        _k4, _s4, sha_exc = _persist_and_reg(
            "exceptions.json",
            exceptions_payload,
            ArtifactType.EXCEPTION_REPORT,
            len(exceptions_payload),
        )

        sha_prep: str | None = None
        if prepared is not None:
            sha_prep = prepared.output_sha256
            _persist_and_reg(
                "preparation_report.json",
                prepared.to_public_dict(),
                ArtifactType.EXECUTION_SUMMARY,
                prepared.row_count_after,
            )
            prep_aid = f"art_{execution_id.value[5:17]}_prepared_csv"
            reg_id = self._register_artifact_if_enabled(
                artifact_id=prep_aid,
                execution_id=execution_id,
                job_id=resolved_job,
                name=f"{prepared.prepared_id.value}.csv",
                artifact_type=ArtifactType.PROCESSED_DATA,
                storage_key=prepared.output_storage_key,
                file_format="csv",
                mime_type="text/csv",
                size_bytes=prepared.output_size_bytes,
                sha256=prepared.output_sha256,
                lineage_ref=lineage_ref,
                record_count=prepared.row_count_after,
            )
            if reg_id is not None:
                artifact_ids.append(reg_id)

        manifest_sha = canonical_sha256(
            {
                "profile_sha256": sha_prof,
                "recommendations_sha256": sha_rec,
                "comparisons_sha256": sha_cmp,
                "exceptions_sha256": sha_exc,
                "prepared_sha256": sha_prep,
            }
        )
        bundle = ProfilingExecutionBundle(
            execution_id=execution_id,
            job_id=resolved_job,
            profile=profile,
            recommendations=recommendations,
            comparisons=comparisons,
            prepared=prepared,
            artifact_ids=tuple(artifact_ids),
            manifest_sha256=manifest_sha,
        )
        _persist_and_reg(
            "manifest.json",
            bundle.to_manifest_dict(),
            ArtifactType.MANIFEST,
        )
        final_bundle = replace(bundle, artifact_ids=tuple(artifact_ids))
        self._idempotency[idem_key] = final_bundle

        _logger.info(
            "RBI-2 profiling completed",
            extra=ctx.to_extra(
                source_id=src.source_id.value,
                profile_id=profile.profile_id.value,
                row_basis=profile.row_measurement_basis.value,
                rows_profiled=profile.total_rows_profiled,
                recommendations=len(recommendations),
                prepared=prepared is not None,
            ),
        )
        return final_bundle

    def compare_sources(
        self,
        source_ids: Sequence[SourceId],
        *,
        config: RbiProfilingConfig | None = None,
    ) -> tuple[tuple[DatasetProfilingReport, ...], tuple[CrossFileComparisonReport, ...]]:
        """Profile multiple sources and compare each subsequent source against the first."""
        if not source_ids:
            return (), ()
        bundles = [
            self.profile_and_prepare(sid, config=config)
            for sid in source_ids
        ]
        profiles = tuple(b.profile for b in bundles)
        if len(profiles) < 2:
            return profiles, ()
        base = profiles[0]
        cmps = tuple(
            compare_dataset_profiles(base, other, config=config or self._config)
            for other in profiles[1:]
        )
        return profiles, cmps
