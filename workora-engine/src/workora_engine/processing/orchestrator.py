"""Core provider-neutral pipeline orchestrator (Milestone E8 §3-§16)."""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
import tracemalloc
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
    WorkoraError,
)
from workora_engine.core.logging import get_logger
from workora_engine.core.models import (
    ExecutionId,
    FileId,
    InputFileRef,
    JobId,
    JobRecord,
    ResourceUsage,
    canonical_sha256,
    utc_now,
)
from workora_engine.core.status import JobStatus, QualityStatus, ServiceCode, TERMINAL_JOB_STATUSES
from workora_engine.processing.checkpoints import CheckpointManager
from workora_engine.processing.execution import ExecutionContext
from workora_engine.processing.models import (
    PIPELINE_MANIFEST_VERSION,
    ErrorClassification,
    PipelineConfig,
    PipelineDefinition,
    PipelineExecutionManifest,
    PipelineExecutionResult,
    ReexecutionPolicy,
    RetryAttemptRecord,
    StageDefinition,
    StageId,
    StageOutput,
    StageResult,
    StageStatus,
)
from workora_engine.processing.pipeline import (
    build_default_data_processing_pipeline,
    validate_pipeline_definition,
)
from workora_engine.processing.resource_manager import ResourceManager
from workora_engine.processing.retry import classify_error, execute_with_retry
from workora_engine.storage.interfaces import MetadataStore, StorageBackend
from workora_engine.storage.metadata import LocalMetadataStore
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    require_verified_tenant_context,
)
from workora_engine.storage.tenant_local import TenantScopedStorageBackend

StageHandler = Callable[[ExecutionContext], StageOutput]
_logger = get_logger("processing.orchestrator")


def _delete_temporary_preserving_active_exception(
    storage: StorageBackend,
    job_id: JobId,
    execution_id: ExecutionId,
) -> None:
    """Raise cleanup errors on success, but retain an already active processing exception."""
    active_error = sys.exc_info()[1]
    try:
        storage.delete_temporary(job_id, execution_id)
    except Exception as cleanup_exc:
        if active_error is None:
            raise
        _logger.warning(
            "Temporary cleanup failed while preserving processing exception",
            extra={"error_type": type(cleanup_exc).__name__},
        )


def _compute_paths_fingerprint(paths: Sequence[Path]) -> tuple[str, tuple[str, ...]]:
    """Stream-hash raw input paths without loading files into memory."""
    hashes: list[tuple[str, int]] = []
    for path in paths:
        if not path.exists() or not path.is_file():
            raise InputError(
                "Input file does not exist or is not a regular file.",
                code=ErrorCode.FILE_NOT_FOUND,
                customer_message="One or more input files could not be found.",
            )
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(65_536)
                if not chunk:
                    break
                size += len(chunk)
                digest.update(chunk)
        hashes.append((digest.hexdigest(), size))
    ordered = sorted(hashes)
    fp = canonical_sha256([{"sha256": h, "size": s} for h, s in ordered])
    return fp, tuple(h for h, _ in ordered)


def _compute_idempotency_key(
    *,
    input_fp: str,
    config_fp: str,
    pipeline_version: str,
    explicit_key: str | None,
) -> str:
    return canonical_sha256(
        {
            "input_fingerprint": input_fp,
            "config_fingerprint": config_fp,
            "pipeline_version": pipeline_version,
            "explicit_key": explicit_key or "",
        }
    )


def _build_placeholder_input_refs(
    paths: Sequence[Path], hashes: Sequence[str]
) -> list[InputFileRef]:
    refs: list[InputFileRef] = []
    for path, sha in zip(paths, hashes):
        fmt = path.suffix.lstrip(".").lower() or "bin"
        refs.append(
            InputFileRef(
                file_id=FileId.generate(),
                storage_key=f"pending/{sha[:16]}",
                display_name=path.name,
                detected_format=fmt,
                size_bytes=path.stat().st_size,
                sha256=sha,
            )
        )
    return refs


class PipelineOrchestrator:
    """Coordinates staged execution with lifecycle, retry, checkpointing, and manifests."""

    def __init__(
        self,
        config: PipelineConfig,
        handlers: Mapping[StageId, StageHandler],
        *,
        storage: StorageBackend,
        metadata_store: MetadataStore | None = None,
        pipeline: PipelineDefinition | None = None,
        resource_manager: ResourceManager | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        rng_seed: int | None = None,
        tenant_context: TenantExecutionContext | None = None,
    ) -> None:
        self._config = config
        self._pipeline = (
            pipeline if pipeline is not None else build_default_data_processing_pipeline(config)
        )
        self._ordered_stages = validate_pipeline_definition(self._pipeline, config)
        self._handlers = dict(handlers)
        self._storage = storage
        if metadata_store is not None:
            self._metadata = metadata_store
        else:
            derived_ctx = (
                storage.context
                if isinstance(storage, TenantScopedStorageBackend)
                else tenant_context
            )
            self._metadata = LocalMetadataStore(
                context=require_verified_tenant_context(derived_ctx)
            )
        self._resources = (
            resource_manager if resource_manager is not None else ResourceManager(config.resources)
        )
        self._checkpoints = CheckpointManager(storage)
        self._sleep_fn = sleep_fn
        self._rng_seed = rng_seed

        for stage in self._ordered_stages:
            if stage.enabled and stage.stage_id not in self._handlers:
                raise ProcessingError(
                    f"No handler registered for enabled stage '{stage.stage_id.value}'.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )

    @property
    def ordered_stages(self) -> tuple[StageDefinition, ...]:
        return self._ordered_stages

    @property
    def metadata_store(self) -> MetadataStore:
        return self._metadata

    def run(
        self,
        input_paths: Sequence[Path],
        *,
        job_id: JobId | None = None,
        execution_id: ExecutionId | None = None,
        idempotency_key: str | None = None,
        cancellation_event: threading.Event | None = None,
        resume_from_execution_id: ExecutionId | None = None,
        retry_of_execution_id: ExecutionId | None = None,
        manifest_publisher: (
            Callable[[ExecutionContext, PipelineExecutionManifest], str] | None
        ) = None,
    ) -> PipelineExecutionResult:
        """Execute one isolated pipeline job end-to-end."""
        start_mono = time.monotonic()
        start_utc = utc_now()
        deadline = start_mono + self._config.resources.max_execution_duration_seconds
        cfg_fp = self._config.config_fingerprint()

        # Acquire concurrency slot before consuming heavy resources.
        with self._resources.acquire_job_slot(blocking=False):
            # Pre-flight input checks + deterministic fingerprints (no full file loads).
            self._resources.validate_input_paths(input_paths)
            input_fp, source_hashes = _compute_paths_fingerprint(input_paths)
            idem_key = _compute_idempotency_key(
                input_fp=input_fp,
                config_fp=cfg_fp,
                pipeline_version=self._config.pipeline_version,
                explicit_key=idempotency_key,
            )

            # Prevent accidental re-execution of a completed job ID.
            if job_id is not None and retry_of_execution_id is None:
                existing_job = self._metadata.get_job(job_id)
                if (
                    existing_job is not None
                    and existing_job.status in TERMINAL_JOB_STATUSES
                    and self._config.reexecution_policy is not ReexecutionPolicy.ALLOW_NEW_EXECUTION
                ):
                    raise ProcessingError(
                        f"Job '{job_id.value}' already finished with status "
                        f"{existing_job.status.value}.",
                        code=ErrorCode.DUPLICATE_EXECUTION,
                        job_id=job_id.value,
                    )

            # Duplicate-submission protection using MetadataStore fingerprint index.
            prior_matches = self._metadata.find_by_fingerprint(
                canonical_sha256(
                    {
                        "config_fingerprint": cfg_fp,
                        "input_fingerprint": canonical_sha256(
                            sorted(
                                (
                                    {
                                        "format": p.suffix.lstrip(".").lower() or "bin",
                                        "sha256": sha,
                                        "size_bytes": p.stat().st_size,
                                    }
                                    for p, sha in zip(input_paths, source_hashes)
                                ),
                                key=lambda item: (
                                    item["sha256"],
                                    item["format"],
                                    item["size_bytes"],
                                ),
                            )
                        ),
                        "pipeline_version": self._config.pipeline_version,
                        "service_code": ServiceCode.DATA_PROCESSING.value,
                    }
                )
            )
            completed_prior = next(
                (
                    rec
                    for rec in prior_matches
                    if rec.status in {JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_WARNINGS}
                ),
                None,
            )
            parent_job_id: JobId | None = None
            if completed_prior is not None and retry_of_execution_id is None:
                if self._config.reexecution_policy is ReexecutionPolicy.REJECT_DUPLICATE:
                    raise ProcessingError(
                        "Equivalent job execution already completed for identical inputs "
                        "and configuration.",
                        code=ErrorCode.DUPLICATE_EXECUTION,
                        job_id=completed_prior.job_id.value,
                        execution_id=completed_prior.execution_id.value,
                    )
                if self._config.reexecution_policy is ReexecutionPolicy.RETURN_EXISTING:
                    return PipelineExecutionResult(
                        job_record=completed_prior,
                        manifest=None,
                        stage_results=(),
                        transitions=(),
                        summary={
                            "reused_existing_execution": True,
                            "existing_execution_id": completed_prior.execution_id.value,
                            "idempotency_key": idem_key,
                        },
                        duplicate_of_execution_id=completed_prior.execution_id,
                        skipped_duplicate=True,
                    )
                parent_job_id = completed_prior.job_id

            resolved_job = job_id if job_id is not None else JobId.generate()
            resolved_exec = execution_id if execution_id is not None else ExecutionId.generate()
            placeholder_refs = _build_placeholder_input_refs(input_paths, source_hashes)
            job_rec = JobRecord(
                job_id=resolved_job,
                execution_id=resolved_exec,
                service_code=ServiceCode.DATA_PROCESSING,
                pipeline_version=self._config.pipeline_version,
                config_version=self._config.config_version,
                config_fingerprint=cfg_fp,
                input_files=tuple(placeholder_refs),
                status=JobStatus.CREATED,
                created_at=start_utc,
                parent_job_id=parent_job_id,
            )
            self._metadata.save_job(job_rec)
            ctx = ExecutionContext(
                job_id=resolved_job,
                execution_id=resolved_exec,
                config=self._config,
                pipeline=self._pipeline,
                input_paths=tuple(input_paths),
                storage=self._storage,
                metadata_store=self._metadata,
                checkpoint_manager=self._checkpoints,
                resources=self._config.resources,
                job_record=job_rec,
                deadline_monotonic=deadline,
                cancellation_event=cancellation_event or threading.Event(),
                input_refs=placeholder_refs,
                input_fingerprint=input_fp,
                idempotency_key=idem_key,
                is_retry_of_execution_id=(
                    retry_of_execution_id.value if retry_of_execution_id is not None else None
                ),
            )

            owns_trace = not tracemalloc.is_tracing()
            if owns_trace:
                tracemalloc.start()

            completed_stages: list[str] = []
            failed_stages: list[str] = []
            total_retries = 0
            manifest: PipelineExecutionManifest | None = None
            manifest_key: str | None = None
            peak_mem: int | None = None

            try:
                ctx.transition(JobStatus.VALIDATING_INPUT, reason="Starting pipeline pre-flight.")
                entered_running = False

                for stage_def in self._ordered_stages:
                    sid = stage_def.stage_id
                    if ctx.is_cancelled():
                        self._record_cancelled_stage(ctx, stage_def, "Cancelled before start.")
                        ctx.transition(JobStatus.CANCELLED, reason="Caller requested cancellation.")
                        break

                    if not entered_running and sid not in {
                        StageId.JOB_INIT,
                        StageId.FILE_INGESTION,
                    }:
                        ctx.transition(JobStatus.READY, reason="Inputs validated and accepted.")
                        ctx.transition(JobStatus.QUEUED, reason="Enqueued for local execution.")
                        ctx.transition(JobStatus.RUNNING, reason="Processing stages started.")
                        entered_running = True

                    if not stage_def.enabled:
                        ctx.stage_results[sid] = StageResult(
                            stage_id=sid,
                            stage_name=stage_def.name,
                            execution_id=resolved_exec.value,
                            status=StageStatus.SKIPPED,
                            started_at=None,
                            ended_at=None,
                            duration_ms=0,
                            input_refs=(),
                            output_refs=(),
                            config_version=self._config.config_version,
                            attempt_count=0,
                            skip_reason="Disabled by pipeline configuration.",
                        )
                        continue

                    # Enforce dependency completion strictly before invoking handler.
                    for dep in stage_def.dependencies:
                        dep_res = ctx.stage_results.get(dep)
                        if dep_res is None or dep_res.status not in {
                            StageStatus.SUCCEEDED,
                            StageStatus.SUCCEEDED_WITH_WARNINGS,
                            StageStatus.SKIPPED,
                        }:
                            raise ProcessingError(
                                f"Stage '{sid.value}' dependency '{dep.value}' not satisfied.",
                                code=ErrorCode.INVALID_STATE_TRANSITION,
                                stage=sid.value,
                            )

                    # Safe checkpoint recovery check when caller requests resume.
                    if (
                        resume_from_execution_id is not None
                        and stage_def.checkpointable
                        and self._config.require_checkpoint_verification
                    ):
                        cp_check = self._checkpoints.load_and_verify(
                            job_id=resolved_job,
                            source_execution_id=resume_from_execution_id,
                            stage_id=sid,
                            expected_input_fingerprint=input_fp,
                            expected_config_fingerprint=cfg_fp,
                            expected_pipeline_version=self._config.pipeline_version,
                        )
                        if cp_check.valid and cp_check.checkpoint is not None:
                            cp = cp_check.checkpoint
                            ctx.stage_outputs[sid] = dict(cp.payload)
                            ctx.checkpoint_refs.append(cp_check.storage_key)
                            ctx.resumed_from_stage = sid.value
                            ctx.stage_results[sid] = StageResult(
                                stage_id=sid,
                                stage_name=stage_def.name,
                                execution_id=resolved_exec.value,
                                status=StageStatus.SUCCEEDED,
                                started_at=utc_now(),
                                ended_at=utc_now(),
                                duration_ms=0,
                                input_refs=(),
                                output_refs=cp.output_refs,
                                config_version=self._config.config_version,
                                attempt_count=0,
                                metrics={"resumed_from_checkpoint": True},
                                checkpoint_ref=cp_check.storage_key,
                            )
                            completed_stages.append(sid.value)
                            _logger.info(
                                "Stage resumed from verified checkpoint",
                                extra=ctx.log_context(sid.value).to_extra(
                                    checkpoint_key=cp_check.storage_key
                                ),
                            )
                            continue
                        ctx.warnings.append(
                            f"Checkpoint skipped for {sid.value}: {cp_check.reason}"
                        )

                    # Execute stage inside concurrency gate with selective retry.
                    stage_start_utc = utc_now()
                    stage_start_mono = time.monotonic()
                    ctx.job_record = replace(ctx.job_record, current_stage=sid.value)
                    self._metadata.save_job(ctx.job_record)

                    def _on_retry(rec: RetryAttemptRecord, s: StageId = sid) -> None:
                        _logger.warning(
                            "Stage retry scheduled",
                            extra=ctx.log_context(s.value).to_extra(**rec.to_dict()),
                        )

                    try:
                        with self._resources.acquire_stage_slot():
                            handler = self._handlers[sid]
                            out, attempts, retry_hist = execute_with_retry(
                                sid,
                                lambda h=handler: h(ctx),  # type: ignore[misc]
                                stage_retryable=stage_def.retryable,
                                retry_cfg=self._config.retry,
                                max_attempts_cap=self._config.resources.max_retry_attempts,
                                deadline_monotonic=deadline,
                                cancellation_check=ctx.is_cancelled,
                                sleep_fn=self._sleep_fn,
                                rng_seed=self._rng_seed,
                                on_retry_pending=_on_retry,
                            )
                    except Exception as exc:
                        stage_end_utc = utc_now()
                        dur_ms = int((time.monotonic() - stage_start_mono) * 1000)
                        classification, err_code, _ = classify_error(exc)
                        retry_hist_fail: tuple[RetryAttemptRecord, ...] = getattr(
                            exc, "_workora_retry_history", ()
                        )
                        attempts_fail = int(getattr(exc, "_workora_attempt_count", 1))
                        total_retries += max(0, attempts_fail - 1)
                        safe_msg = (
                            exc.customer_message
                            if isinstance(exc, WorkoraError)
                            else "Stage execution failed unexpectedly."
                        )
                        diag_msg = (
                            json.dumps(exc.to_diagnostic_dict())
                            if isinstance(exc, WorkoraError)
                            else type(exc).__name__
                        )
                        if (
                            isinstance(exc, InfrastructureError)
                            and exc.code is ErrorCode.PROCESS_INTERRUPTED
                            and ctx.is_cancelled()
                        ):
                            ctx.stage_results[sid] = StageResult(
                                stage_id=sid,
                                stage_name=stage_def.name,
                                execution_id=resolved_exec.value,
                                status=StageStatus.CANCELLED,
                                started_at=stage_start_utc,
                                ended_at=stage_end_utc,
                                duration_ms=dur_ms,
                                input_refs=(),
                                output_refs=(),
                                config_version=self._config.config_version,
                                attempt_count=attempts_fail,
                                retry_history=retry_hist_fail,
                                error_code=err_code.value,
                                error_safe="Execution cancelled.",
                                error_diagnostic=diag_msg,
                            )
                            ctx.transition(JobStatus.CANCELLED, reason=f"Cancelled in {sid.value}.")
                            break

                        ctx.stage_results[sid] = StageResult(
                            stage_id=sid,
                            stage_name=stage_def.name,
                            execution_id=resolved_exec.value,
                            status=StageStatus.FAILED,
                            started_at=stage_start_utc,
                            ended_at=stage_end_utc,
                            duration_ms=dur_ms,
                            input_refs=(),
                            output_refs=(),
                            config_version=self._config.config_version,
                            attempt_count=attempts_fail,
                            retry_history=retry_hist_fail,
                            error_code=err_code.value,
                            error_safe=safe_msg,
                            error_diagnostic=diag_msg,
                        )
                        failed_stages.append(sid.value)
                        ctx.errors.append(
                            f"{sid.value} [{classification.value}:{err_code.value}]: {safe_msg}"
                        )
                        _logger.error(
                            "Stage failed",
                            extra=ctx.log_context(sid.value).to_extra(
                                classification=classification.value,
                                error_code=err_code.value,
                                attempts=attempts_fail,
                            ),
                        )
                        ctx.job_record = replace(
                            ctx.job_record,
                            completed_stages=tuple(completed_stages),
                            failed_stages=tuple(failed_stages),
                            retry_count=total_retries,
                            error_summary=safe_msg,
                        )
                        fail_target = (
                            JobStatus.INPUT_REJECTED
                            if ctx.job_record.status is JobStatus.VALIDATING_INPUT
                            and classification
                            in {
                                ErrorClassification.PERMANENT_VALIDATION,
                                ErrorClassification.SECURITY,
                            }
                            else JobStatus.FAILED
                        )
                        ctx.transition(
                            fail_target,
                            reason=f"Stage {sid.value} failed ({fail_target.value}).",
                        )
                        break

                    # Stage succeeded!
                    total_retries += max(0, attempts - 1)
                    stage_end_utc = utc_now()
                    dur_ms = int((time.monotonic() - stage_start_mono) * 1000)
                    ctx.stage_outputs[sid] = out.data
                    ctx.collected_artifacts.extend(out.artifacts)
                    ctx.lineage_context.update(out.lineage_update)
                    ctx.warnings.extend(out.warnings)
                    ctx.metrics[sid.value] = dict(out.metrics)

                    mem_peak = self._resources.check_memory(stage_name=sid.value)
                    if mem_peak is not None:
                        peak_mem = mem_peak

                    cp_ref: str | None = None
                    if stage_def.checkpointable and out.checkpoint_payload is not None:
                        cp_ref, _ = self._checkpoints.save_checkpoint(
                            job_id=resolved_job,
                            execution_id=resolved_exec,
                            stage_id=sid,
                            completed_boundary=out.completed_boundary,
                            input_fingerprint=input_fp,
                            config_fingerprint=cfg_fp,
                            pipeline_version=self._config.pipeline_version,
                            output_refs=out.output_refs,
                            lineage_metadata=out.lineage_update,
                            payload=out.checkpoint_payload,
                        )
                        ctx.checkpoint_refs.append(cp_ref)

                    stage_status = (
                        StageStatus.SUCCEEDED_WITH_WARNINGS
                        if out.warnings
                        else StageStatus.SUCCEEDED
                    )
                    ctx.stage_results[sid] = StageResult(
                        stage_id=sid,
                        stage_name=stage_def.name,
                        execution_id=resolved_exec.value,
                        status=stage_status,
                        started_at=stage_start_utc,
                        ended_at=stage_end_utc,
                        duration_ms=dur_ms,
                        input_refs=out.input_refs,
                        output_refs=out.output_refs,
                        config_version=self._config.config_version,
                        attempt_count=attempts,
                        retry_history=retry_hist,
                        metrics=dict(out.metrics),
                        checkpoint_ref=cp_ref,
                        warnings=out.warnings,
                    )
                    completed_stages.append(sid.value)

                # Determine final job status strictly (never COMPLETED on failed mandatory stage).
                total_dur_ms = int((time.monotonic() - start_mono) * 1000)
                end_utc = utc_now()
                if ctx.job_record.status not in TERMINAL_JOB_STATUSES:
                    if not entered_running:
                        ctx.transition(JobStatus.READY, reason="Inputs validated and accepted.")
                        ctx.transition(JobStatus.QUEUED, reason="Enqueued for local execution.")
                        ctx.transition(JobStatus.RUNNING, reason="Finalising execution.")
                        entered_running = True
                    q_status = ctx.job_record.quality_status or QualityStatus.PASS
                    final_status = (
                        JobStatus.COMPLETED_WITH_WARNINGS
                        if ctx.warnings or q_status is QualityStatus.PASS_WITH_WARNINGS
                        else JobStatus.COMPLETED
                    )
                    ctx.job_record = replace(
                        ctx.job_record,
                        completed_stages=tuple(completed_stages),
                        failed_stages=tuple(failed_stages),
                        retry_count=total_retries,
                        duration_ms=total_dur_ms,
                        resource_usage=(
                            ResourceUsage(peak_memory_bytes=peak_mem)
                            if peak_mem is not None
                            else None
                        ),
                        output_artifacts=tuple(ctx.collected_artifacts),
                        quality_status=q_status,
                    )
                    manifest = self._build_manifest(
                        ctx,
                        execution_status=final_status.value,
                        start_utc=start_utc,
                        end_utc=end_utc,
                        duration_ms=total_dur_ms,
                        source_hashes=source_hashes,
                        finalisation_status="FINALISED",
                    )
                    try:
                        manifest_key = self._publish_manifest(ctx, manifest, manifest_publisher)
                    except (WorkoraError, OSError) as pub_exc:
                        err_txt = (
                            pub_exc.customer_message
                            if isinstance(pub_exc, WorkoraError)
                            else "Manifest publication failed."
                        )
                        ctx.errors.append(f"MANIFEST_PUBLICATION [OUTPUT_DELIVERY]: {err_txt}")
                        ctx.job_record = replace(ctx.job_record, error_summary=err_txt)
                        manifest = replace(
                            manifest,
                            execution_status=JobStatus.FAILED.value,
                            error_summary=tuple(ctx.errors),
                            finalisation_status="PUBLICATION_FAILED",
                        )
                        ctx.transition(
                            JobStatus.FAILED, reason="Output manifest publication failed."
                        )
                    else:
                        ctx.transition(
                            final_status, reason="All mandatory pipeline stages completed."
                        )
                else:
                    ctx.job_record = replace(
                        ctx.job_record,
                        completed_stages=tuple(completed_stages),
                        failed_stages=tuple(failed_stages),
                        retry_count=total_retries,
                        duration_ms=total_dur_ms,
                        resource_usage=(
                            ResourceUsage(peak_memory_bytes=peak_mem)
                            if peak_mem is not None
                            else None
                        ),
                        output_artifacts=tuple(ctx.collected_artifacts),
                    )
                    self._metadata.save_job(ctx.job_record)
                    manifest = self._build_manifest(
                        ctx,
                        execution_status=ctx.job_record.status.value,
                        start_utc=start_utc,
                        end_utc=end_utc,
                        duration_ms=total_dur_ms,
                        source_hashes=source_hashes,
                        finalisation_status="NOT_FINALISED",
                    )
                    try:
                        manifest_key = self._publish_manifest(ctx, manifest, manifest_publisher)
                    except (WorkoraError, OSError):
                        manifest_key = None
            finally:
                if owns_trace:
                    _, final_peak = tracemalloc.get_traced_memory()
                    if peak_mem is None or final_peak > peak_mem:
                        peak_mem = final_peak
                    tracemalloc.stop()
                # Retention-aware temp cleanup: never delete recovery/audit evidence on failure.
                succeeded = ctx.job_record.status in {
                    JobStatus.COMPLETED,
                    JobStatus.COMPLETED_WITH_WARNINGS,
                }
                should_cleanup = (
                    succeeded and not self._config.retain_intermediate_on_success
                ) or (not succeeded and not self._config.retain_intermediate_on_failure)
                if should_cleanup:
                    _delete_temporary_preserving_active_exception(
                        self._storage, resolved_job, resolved_exec
                    )

            stage_tuple = tuple(
                ctx.stage_results[s.stage_id]
                for s in self._ordered_stages
                if s.stage_id in ctx.stage_results
            )
            summary = {
                "total_duration_ms": int((time.monotonic() - start_mono) * 1000),
                "total_stages": len(self._ordered_stages),
                "succeeded_stages": sum(
                    1
                    for r in stage_tuple
                    if r.status in {StageStatus.SUCCEEDED, StageStatus.SUCCEEDED_WITH_WARNINGS}
                ),
                "failed_stages": sum(1 for r in stage_tuple if r.status is StageStatus.FAILED),
                "skipped_stages": sum(1 for r in stage_tuple if r.status is StageStatus.SKIPPED),
                "retried_stages": sum(1 for r in stage_tuple if r.attempt_count > 1),
                "total_retries": total_retries,
                "outputs_produced": len(ctx.collected_artifacts),
                "peak_memory_bytes": peak_mem,
            }
            return PipelineExecutionResult(
                job_record=ctx.job_record,
                manifest=manifest,
                stage_results=stage_tuple,
                transitions=tuple(ctx.transitions),
                summary=summary,
                warnings=tuple(ctx.warnings),
                errors=tuple(ctx.errors),
                resumed_from_stage=ctx.resumed_from_stage,
                output_manifest_key=manifest_key,
                stage_artifacts=tuple(ctx.collected_artifacts),
            )

    def _record_cancelled_stage(
        self, ctx: ExecutionContext, stage_def: StageDefinition, reason: str
    ) -> None:
        ctx.stage_results[stage_def.stage_id] = StageResult(
            stage_id=stage_def.stage_id,
            stage_name=stage_def.name,
            execution_id=ctx.execution_id.value,
            status=StageStatus.CANCELLED,
            started_at=None,
            ended_at=utc_now(),
            duration_ms=0,
            input_refs=(),
            output_refs=(),
            config_version=self._config.config_version,
            attempt_count=0,
            error_code=ErrorCode.PROCESS_INTERRUPTED.value,
            error_safe=reason,
        )

    def _build_manifest(
        self,
        ctx: ExecutionContext,
        *,
        execution_status: str,
        start_utc: Any,
        end_utc: Any,
        duration_ms: int,
        source_hashes: tuple[str, ...],
        finalisation_status: str,
    ) -> PipelineExecutionManifest:
        out_files = tuple(
            {
                "artifact_id": a.artifact_id,
                "storage_key": a.storage_key,
                "format": a.format,
                "size_bytes": a.size_bytes,
                "sha256": a.sha256,
                "record_count": a.record_count,
            }
            for a in ctx.collected_artifacts
        )
        out_hashes: dict[str, str] = {}
        for art in ctx.collected_artifacts:
            key = (
                art.artifact_id
                if art.artifact_id not in out_hashes
                else f"{art.artifact_id}:{art.storage_key}"
            )
            out_hashes[key] = art.sha256
        q_summary = dict(ctx.metrics.get(StageId.DATA_QUALITY_ASSESSMENT.value, {}))
        exc_counts_raw = q_summary.get("issues_by_severity", {})
        exc_counts = (
            {str(k): int(v) for k, v in exc_counts_raw.items()}
            if isinstance(exc_counts_raw, dict)
            else {}
        )
        return PipelineExecutionManifest(
            manifest_version=PIPELINE_MANIFEST_VERSION,
            job_id=ctx.job_id.value,
            execution_id=ctx.execution_id.value,
            execution_status=execution_status,
            started_at=start_utc.isoformat(),
            ended_at=end_utc.isoformat(),
            duration_ms=duration_ms,
            input_files=tuple(
                {
                    "file_id": r.file_id.value,
                    "display_name": r.display_name,
                    "detected_format": r.detected_format,
                    "size_bytes": r.size_bytes,
                    "sha256": r.sha256,
                }
                for r in ctx.input_refs
            ),
            source_file_hashes=source_hashes,
            pipeline_version=self._config.pipeline_version,
            config_version=self._config.config_version,
            config_fingerprint=self._config.config_fingerprint(),
            idempotency_key=ctx.idempotency_key,
            stages=tuple(
                ctx.stage_results[s.stage_id].to_dict()
                for s in self._ordered_stages
                if s.stage_id in ctx.stage_results
            ),
            processing_stats=dict(ctx.metrics),
            quality_summary=q_summary,
            exception_counts=exc_counts,
            output_files=out_files,
            output_hashes=out_hashes,
            warning_summary=tuple(ctx.warnings),
            error_summary=tuple(ctx.errors),
            checkpoint_refs=tuple(ctx.checkpoint_refs),
            finalisation_status=finalisation_status,
            resumed_from_stage=ctx.resumed_from_stage,
            is_retry_of_execution_id=ctx.is_retry_of_execution_id,
        )

    def _publish_manifest(
        self,
        ctx: ExecutionContext,
        manifest: PipelineExecutionManifest,
        manifest_publisher: (
            Callable[[ExecutionContext, PipelineExecutionManifest], str] | None
        ),
    ) -> str:
        if manifest_publisher is not None:
            return manifest_publisher(ctx, manifest)
        encoded = json.dumps(
            manifest.to_dict(), sort_keys=True, indent=2, ensure_ascii=True
        ).encode("utf-8")
        return self._storage.publish_output(
            ctx.job_id, ctx.execution_id, "pipeline_manifest", encoded
        )
