"""Local thread-safe DEX-8 batch orchestration & recovery engine (`dex8.v1`).

Coordinates DEX-1..DEX-7 with:
- Partial batch acceptance via DEX-1 ingestion (never rejects whole batch for 1 bad file).
- Bounded document concurrency + dedicated OCR semaphore (zero Redis/Celery/K8s).
- Independent document failure isolation & selective bounded retries via shared E8 `retry.py`.
- Integrity-verified checkpoints via `StorageBackend` for safe resumption.
- Idempotent batch creation, cancellation at safe stage boundaries, and atomic outputs.
- Strict tenant isolation and zero sensitive data in routine logs.
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.privacy.models import EffectivePrivacyPolicy, ProcessingMode
from workora_engine.processing.retry import classify_error, compute_backoff_delay
from workora_engine.services.document_extraction.dex4_pipeline import analyze_document_dex4
from workora_engine.services.document_extraction.dex5_pipeline import extract_documents_dex5
from workora_engine.services.document_extraction.dex6_models import (
    Dex6BatchValidationResult,
    ValidationOverallStatus,
)
from workora_engine.services.document_extraction.dex6_pipeline import validate_documents_dex6
from workora_engine.services.document_extraction.dex7_models import AuthenticatedReviewer
from workora_engine.services.document_extraction.dex7_service import HumanReviewService
from workora_engine.services.document_extraction.dex8_checkpoints import (
    DocumentCheckpointStore,
    cleanup_temp_artifacts,
)
from workora_engine.services.document_extraction.dex8_models import (
    ALLOWED_BATCH_TRANSITIONS,
    ALLOWED_DOC_EXEC_TRANSITIONS,
    TERMINAL_DOC_STATUSES,
    BatchDocumentInput,
    BatchProgressSnapshot,
    BatchQualitySummary,
    BatchStatus,
    Dex8BatchConfig,
    Dex8BatchRecord,
    Dex8DuplicatePolicy,
    Dex8Stage,
    DocumentExecStatus,
    DocumentExecutionRecord,
    RetryEventRecord,
    StageExecutionRecord,
)
from workora_engine.services.document_extraction.ingestion import ingest_document_stream
from workora_engine.services.document_extraction.metadata_store import DocumentMetadataStore
from workora_engine.services.document_extraction.models import (
    DocumentIngestionConfig,
    DocumentValidationResult,
    DocumentValidationStatus,
)
from workora_engine.services.document_extraction.ocr_interfaces import OcrEngine, PdfPageRenderer
from workora_engine.services.document_extraction.ocr_pipeline import process_document_hybrid
from workora_engine.services.document_extraction.pdf_native import extract_pdf_document
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    require_verified_tenant_context,
)
from workora_engine.storage.tenant_local import (
    TenantScopedStorageBackend,
    require_isolated_local_storage,
)

_logger = get_logger("services.document_extraction.dex8_orchestrator")


def resolve_dex_processing_mode(policy: EffectivePrivacyPolicy | None = None) -> ProcessingMode:
    """Resolve effective mode metadata for DEX (defaults to PRIVATE_NO_EXTERNAL_AI).

    NOTE (P14-005): Passive mode helper only — DEX currently performs strictly local/
    deterministic execution. Any future AI-capable DEX step MUST route through the
    central `AiDataGateway` rather than relying on this helper alone.
    """
    if policy is None:
        return ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    return policy.processing_mode


def _det_batch_id(customer_id: str, idem_key: str, cfg_fp: str) -> str:
    seed = f"{customer_id}:{idem_key}:{cfg_fp}"
    return f"bat_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]}"


def _compute_progress(docs: Sequence[DocumentExecutionRecord]) -> BatchProgressSnapshot:
    total = len(docs)
    accepted = sum(1 for d in docs if d.processing_status is not DocumentExecStatus.REJECTED)
    rejected = sum(1 for d in docs if d.processing_status is DocumentExecStatus.REJECTED)
    pending = sum(1 for d in docs if d.processing_status is DocumentExecStatus.ACCEPTED)
    queued = sum(1 for d in docs if d.processing_status is DocumentExecStatus.QUEUED)
    running = sum(
        1
        for d in docs
        if d.processing_status
        in {
            DocumentExecStatus.RUNNING,
            DocumentExecStatus.RETRY_PENDING,
            DocumentExecStatus.CLASSIFYING,
            DocumentExecStatus.EXTRACTING,
            DocumentExecStatus.VALIDATING,
        }
    )
    completed = sum(1 for d in docs if d.processing_status is DocumentExecStatus.COMPLETED)
    warnings = sum(
        1 for d in docs if d.processing_status is DocumentExecStatus.COMPLETED_WITH_WARNINGS
    )
    failed = sum(1 for d in docs if d.processing_status is DocumentExecStatus.FAILED)
    cancelled = sum(1 for d in docs if d.processing_status is DocumentExecStatus.CANCELLED)
    review_req = sum(1 for d in docs if d.processing_status is DocumentExecStatus.REVIEW_REQUIRED)
    terminal = sum(1 for d in docs if d.processing_status in TERMINAL_DOC_STATUSES)
    pct = (terminal / total * 100.0) if total > 0 else 0.0

    finished_durations = [
        d.duration_ms
        for d in docs
        if d.processing_status
        in {
            DocumentExecStatus.COMPLETED,
            DocumentExecStatus.COMPLETED_WITH_WARNINGS,
            DocumentExecStatus.REVIEW_REQUIRED,
        }
        and d.duration_ms >= 0
    ]
    avg_ms = (
        (sum(finished_durations) / len(finished_durations))
        if len(finished_durations) >= 1
        else None
    )
    remaining = max(0, total - terminal)
    eta_s = (
        ((avg_ms * remaining) / 1000.0)
        if avg_ms is not None and len(finished_durations) >= 2 and remaining > 0
        else (0.0 if remaining == 0 and total > 0 else None)
    )
    return BatchProgressSnapshot(
        total_documents=total,
        accepted_documents=accepted,
        rejected_documents=rejected,
        pending_documents=pending,
        queued_documents=queued,
        running_documents=running,
        completed_documents=completed,
        warning_documents=warnings,
        failed_documents=failed,
        cancelled_documents=cancelled,
        review_required_documents=review_req,
        percent_complete=pct,
        avg_document_duration_ms=avg_ms,
        eta_seconds=eta_s,
    )


def _compute_quality_summary(docs: Sequence[DocumentExecutionRecord]) -> BatchQualitySummary:
    counts_by_status: dict[str, int] = {}
    val_outcomes: dict[str, int] = {}
    fail_cats: dict[str, int] = {}
    buckets: dict[str, int] = {
        "90_to_100": 0,
        "70_to_89": 0,
        "below_70": 0,
        "unassessed": 0,
    }
    crit_total = 0
    warn_docs = 0
    failed_docs = 0
    review_docs = 0
    tot_dur = 0
    outputs_pub = 0

    for d in docs:
        st = d.processing_status.value
        counts_by_status[st] = counts_by_status.get(st, 0) + 1
        if d.quality_status:
            val_outcomes[d.quality_status] = val_outcomes.get(d.quality_status, 0) + 1
        if d.processing_status is DocumentExecStatus.COMPLETED_WITH_WARNINGS or d.warnings:
            warn_docs += 1
        if d.processing_status is DocumentExecStatus.FAILED:
            failed_docs += 1
            cat = d.last_error_category or "UNKNOWN"
            fail_cats[cat] = fail_cats.get(cat, 0) + 1
        elif d.processing_status is DocumentExecStatus.REJECTED:
            fail_cats["INPUT_REJECTED"] = fail_cats.get("INPUT_REJECTED", 0) + 1
        if d.processing_status is DocumentExecStatus.REVIEW_REQUIRED:
            review_docs += 1
        crit_total += d.critical_exception_count
        tot_dur += d.duration_ms
        if d.output_reference:
            outputs_pub += 1
        if d.quality_score is None:
            buckets["unassessed"] += 1
        elif d.quality_score >= 90.0:
            buckets["90_to_100"] += 1
        elif d.quality_score >= 70.0:
            buckets["70_to_89"] += 1
        else:
            buckets["below_70"] += 1

    return BatchQualitySummary(
        counts_by_status=counts_by_status,
        validation_outcomes=val_outcomes,
        review_required_count=review_docs,
        critical_exception_count=crit_total,
        warning_document_count=warn_docs,
        failed_document_count=failed_docs,
        common_failure_categories=fail_cats,
        quality_score_buckets=buckets,
        total_duration_ms=tot_dur,
        outputs_published=outputs_pub,
    )


def _apply_progress_to_batch(batch: Dex8BatchRecord) -> Dex8BatchRecord:
    snap = _compute_progress(batch.documents)
    return replace(
        batch,
        total_documents=snap.total_documents,
        accepted_documents=snap.accepted_documents,
        rejected_documents=snap.rejected_documents,
        pending_documents=snap.pending_documents,
        queued_documents=snap.queued_documents,
        running_documents=snap.running_documents,
        completed_documents=snap.completed_documents,
        warning_documents=snap.warning_documents,
        failed_documents=snap.failed_documents,
        cancelled_documents=snap.cancelled_documents,
        review_required_documents=snap.review_required_documents,
        quality_summary=_compute_quality_summary(batch.documents),
        updated_at=utc_now(),
    )


def _check_batch_transition(current: BatchStatus, target: BatchStatus) -> None:
    if target not in ALLOWED_BATCH_TRANSITIONS[current]:
        raise ProcessingError(
            f"Illegal batch transition: {current.value} -> {target.value}",
            code=ErrorCode.INVALID_STATE_TRANSITION,
        )


def _check_doc_transition(current: DocumentExecStatus, target: DocumentExecStatus) -> None:
    if current is target:
        return
    if target not in ALLOWED_DOC_EXEC_TRANSITIONS[current]:
        raise ProcessingError(
            f"Illegal document execution transition: {current.value} -> {target.value}",
            code=ErrorCode.INVALID_STATE_TRANSITION,
        )


class Dex8BatchOrchestrator:
    """Thread-safe local orchestrator coordinating DEX-1..DEX-7 with recovery & isolation."""

    def __init__(
        self,
        storage: LocalStorageBackend,
        *,
        config: Dex8BatchConfig | None = None,
        ocr_engine: OcrEngine | None = None,
        pdf_renderer: PdfPageRenderer | None = None,
        review_service: HumanReviewService | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        stage_hook: Callable[[Dex8Stage, str], None] | None = None,
        tenant_context: TenantExecutionContext | None = None,
    ) -> None:
        require_isolated_local_storage(storage, label="Dex8BatchOrchestrator")
        self._storage = storage
        self._tenant_context = (
            storage.context
            if isinstance(storage, TenantScopedStorageBackend)
            else tenant_context
        )
        self._config = config if config is not None else Dex8BatchConfig()
        self._checkpoints = DocumentCheckpointStore(storage)
        self._ocr_engine = ocr_engine
        self._pdf_renderer = pdf_renderer
        self._review_service = review_service
        self._sleep_fn = sleep_fn
        self._stage_hook = stage_hook
        self._ocr_semaphore = threading.Semaphore(self._config.max_concurrent_ocr)
        self._lock = threading.RLock()
        self._batches: dict[str, Dex8BatchRecord] = {}
        self._job_ids: dict[str, JobId] = {}
        self._exec_ids: dict[str, ExecutionId] = {}
        self._ingested_results: dict[str, dict[str, DocumentValidationResult]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._idem_batches: dict[tuple[str, str], str] = {}
        self._seen_file_hashes: dict[tuple[str, str, str], str] = {}
        self._validation_outputs: dict[str, dict[str, Dex6BatchValidationResult]] = {}

    @property
    def checkpoint_store(self) -> DocumentCheckpointStore:
        return self._checkpoints

    def _assert_customer(self, batch: Dex8BatchRecord, customer_id: str) -> None:
        if batch.customer_id != customer_id:
            raise SecurityError(
                "Cross-customer access to batch denied.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="You do not have access to this batch.",
            )

    def get_batch(self, batch_id: str, *, customer_id: str) -> Dex8BatchRecord:
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch is None:
                raise ProcessingError(
                    f"Batch '{batch_id}' not found.", code=ErrorCode.FILE_NOT_FOUND
                )
            self._assert_customer(batch, customer_id)
            return batch

    def get_progress(self, batch_id: str, *, customer_id: str) -> BatchProgressSnapshot:
        batch = self.get_batch(batch_id, customer_id=customer_id)
        return _compute_progress(batch.documents)

    def get_validation_output(
        self, batch_id: str, document_id: str, *, customer_id: str
    ) -> Dex6BatchValidationResult | None:
        self.get_batch(batch_id, customer_id=customer_id)
        with self._lock:
            return self._validation_outputs.get(batch_id, {}).get(document_id)

    def create_batch(
        self,
        inputs: Sequence[BatchDocumentInput],
        *,
        customer_id: str,
        batch_reference: str,
        idempotency_key: str,
        config: Dex8BatchConfig | None = None,
    ) -> Dex8BatchRecord:
        """Validate all inputs independently via DEX-1 with partial batch acceptance."""
        if not customer_id.strip() or not idempotency_key.strip():
            raise ProcessingError(
                "customer_id and idempotency_key must be non-empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        active_cfg = config if config is not None else self._config
        if len(inputs) == 0:
            raise ProcessingError(
                "Batch must contain at least one document.", code=ErrorCode.CONFIGURATION_ERROR
            )
        if len(inputs) > active_cfg.max_batch_documents:
            raise ProcessingError(
                f"Batch size {len(inputs)} exceeds max_batch_documents "
                f"({active_cfg.max_batch_documents}).",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            )
        total_bytes = sum(len(item.content) for item in inputs)
        if total_bytes > active_cfg.max_temp_storage_bytes:
            raise ProcessingError(
                "Total submitted batch bytes exceed max_temp_storage_bytes.",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            )

        cfg_fp = canonical_sha256(active_cfg.to_canonical_dict())
        batch_id = _det_batch_id(customer_id, idempotency_key, cfg_fp)
        with self._lock:
            idem_pair = (customer_id, idempotency_key)
            prev_bid = self._idem_batches.get(idem_pair)
            if prev_bid is not None and prev_bid in self._batches:
                prev_b = self._batches[prev_bid]
                if (
                    prev_b.config_fingerprint == cfg_fp
                    or active_cfg.duplicate_policy is Dex8DuplicatePolicy.SKIP_DUPLICATE
                ):
                    return prev_b
                # Intentional reprocess with new config creates a distinct batch_id!

        job_id = JobId.generate()
        exec_id = ExecutionId.generate()
        ing_cfg = active_cfg.ingestion_config or DocumentIngestionConfig()
        meta_store = DocumentMetadataStore(
            context=require_verified_tenant_context(self._tenant_context)
        )
        doc_records: list[DocumentExecutionRecord] = []
        ing_map: dict[str, DocumentValidationResult] = {}
        batch_warnings: list[str] = []

        for idx, item in enumerate(inputs):
            file_sha = hashlib.sha256(item.content).hexdigest()
            seen_key = (customer_id, file_sha, cfg_fp)
            if (
                active_cfg.duplicate_policy is Dex8DuplicatePolicy.SKIP_DUPLICATE
                and seen_key in self._seen_file_hashes
            ):
                doc_records.append(
                    DocumentExecutionRecord(
                        batch_id=batch_id,
                        document_id=f"dup_{file_sha[:20]}_{idx}",
                        source_file_id=f"dupfile_{idx}",
                        execution_id=exec_id.value,
                        original_filename=item.original_filename,
                        source_sha256=file_sha,
                        processing_status=DocumentExecStatus.REJECTED,
                        current_stage=Dex8Stage.INGESTION,
                        stage_status="SKIPPED_DUPLICATE",
                        rejection_reason="Duplicate source file skipped under SKIP_DUPLICATE policy.",  # noqa: E501
                    )
                )
                continue

            ing_res = ingest_document_stream(
                io.BytesIO(item.content),
                original_filename=item.original_filename,
                job_id=job_id,
                execution_id=exec_id,
                storage=self._storage,
                metadata_store=meta_store,
                config=ing_cfg,
            )
            doc_id = ing_res.metadata.document_id
            accepted = ing_res.status in {
                DocumentValidationStatus.ACCEPTED,
                DocumentValidationStatus.ACCEPTED_WITH_WARNINGS,
            }
            if accepted:
                ing_map[doc_id] = ing_res
                self._seen_file_hashes[seen_key] = doc_id
                doc_records.append(
                    DocumentExecutionRecord(
                        batch_id=batch_id,
                        document_id=doc_id,
                        source_file_id=ing_res.metadata.document_id,
                        execution_id=exec_id.value,
                        original_filename=ing_res.metadata.original_filename or item.original_filename,  # noqa: E501
                        source_sha256=ing_res.metadata.sha256 or file_sha,
                        processing_status=DocumentExecStatus.QUEUED,
                        current_stage=Dex8Stage.INGESTION,
                        stage_status="COMPLETED",
                        stage_records=(
                            StageExecutionRecord(
                                stage=Dex8Stage.INGESTION,
                                status="COMPLETED",
                                attempt_count=1,
                                duration_ms=0,
                            ),
                        ),
                        warnings=ing_res.warnings,
                    )
                )
            else:
                reason = "; ".join(c.message for c in ing_res.checks if not c.passed)
                err_code = next(
                    (
                        c.error_code.value
                        for c in ing_res.checks
                        if not c.passed and c.error_code is not None
                    ),
                    "INPUT_REJECTED",
                )
                doc_records.append(
                    DocumentExecutionRecord(
                        batch_id=batch_id,
                        document_id=doc_id,
                        source_file_id=ing_res.metadata.document_id,
                        execution_id=exec_id.value,
                        original_filename=ing_res.metadata.original_filename or item.original_filename,  # noqa: E501
                        source_sha256=ing_res.metadata.sha256 or file_sha,
                        processing_status=DocumentExecStatus.REJECTED,
                        current_stage=Dex8Stage.INGESTION,
                        stage_status="FAILED",
                        last_error_code=err_code,
                        last_error_category="INPUT",
                        rejection_reason=reason or "File rejected by DEX-1 security validation.",
                    )
                )

        accepted_cnt = sum(
            1 for d in doc_records if d.processing_status is DocumentExecStatus.QUEUED
        )
        if accepted_cnt == 0:
            b_status = BatchStatus.VALIDATION_FAILED
            batch_warnings.append("Zero documents passed DEX-1 ingestion validation.")
        else:
            b_status = BatchStatus.READY
            if accepted_cnt < len(doc_records):
                batch_warnings.append(
                    f"Partial batch acceptance: {accepted_cnt}/{len(doc_records)} accepted."
                )

        batch = Dex8BatchRecord(
            batch_id=batch_id,
            customer_id=customer_id,
            job_id=job_id.value,
            execution_id=exec_id.value,
            batch_reference=batch_reference,
            batch_status=b_status,
            processing_profile=active_cfg.processing_profile,
            configuration_version=active_cfg.config_version,
            config_fingerprint=cfg_fp,
            idempotency_key=idempotency_key,
            total_documents=len(doc_records),
            accepted_documents=accepted_cnt,
            rejected_documents=len(doc_records) - accepted_cnt,
            pending_documents=0,
            queued_documents=accepted_cnt,
            running_documents=0,
            completed_documents=0,
            warning_documents=0,
            failed_documents=0,
            cancelled_documents=0,
            review_required_documents=0,
            documents=tuple(doc_records),
            warnings=tuple(batch_warnings),
        )
        batch = _apply_progress_to_batch(batch)
        with self._lock:
            self._batches[batch_id] = batch
            self._job_ids[batch_id] = job_id
            self._exec_ids[batch_id] = exec_id
            self._ingested_results[batch_id] = ing_map
            self._cancel_events[batch_id] = threading.Event()
            self._idem_batches[(customer_id, idempotency_key)] = batch_id
            self._validation_outputs.setdefault(batch_id, {})

        _logger.info(
            "DEX-8 batch created.",
            extra=LogContext(
                component="document_extraction.dex8_orchestrator",
                job_id=job_id.value,
                execution_id=exec_id.value,
                event_name="dex8_batch_created",
            ).to_extra(
                batch_id=batch_id,
                total_documents=len(doc_records),
                accepted_documents=accepted_cnt,
                rejected_documents=len(doc_records) - accepted_cnt,
            ),
        )
        return batch

    def request_cancellation(self, batch_id: str, *, customer_id: str) -> Dex8BatchRecord:
        """Stop scheduling new work cleanly; active documents halt at safe stage boundary."""
        with self._lock:
            batch = self.get_batch(batch_id, customer_id=customer_id)
            self._cancel_events[batch_id].set()
            now = utc_now()
            if batch.batch_status in {BatchStatus.READY, BatchStatus.QUEUED, BatchStatus.RUNNING}:
                target = (
                    BatchStatus.CANCELLING
                    if batch.batch_status is BatchStatus.RUNNING
                    else BatchStatus.CANCELLED
                )
                _check_batch_transition(batch.batch_status, target)
                updated = replace(
                    batch,
                    batch_status=target,
                    cancellation_requested_at=now,
                    batch_version=batch.batch_version + 1,
                    updated_at=now,
                )
                self._batches[batch_id] = updated
                return updated
            return batch

    def _run_stage_with_retry(
        self,
        stage: Dex8Stage,
        doc_id: str,
        fn: Callable[[], Any],
        *,
        cfg: Dex8BatchConfig,
        cancel_ev: threading.Event,
        retry_hist: list[RetryEventRecord],
    ) -> tuple[Any, int, int]:
        attempts = 0
        t0 = time.monotonic()
        while True:
            if cancel_ev.is_set():
                raise InfrastructureError(
                    "Cancelled at safe stage boundary.", code=ErrorCode.PROCESS_INTERRUPTED
                )
            attempts += 1
            try:
                if self._stage_hook is not None:
                    self._stage_hook(stage, doc_id)
                out = fn()
                return out, attempts, int((time.monotonic() - t0) * 1000)
            except Exception as exc:
                _cls, err_code, retryable = classify_error(exc)
                if not retryable or attempts > cfg.retry_config.max_retries:
                    raise
                delay = compute_backoff_delay(
                    attempts, cfg.retry_config, rng_seed=hash(f"{doc_id}:{stage.value}:{attempts}")
                )
                retry_hist.append(
                    RetryEventRecord(
                        stage=stage.value,
                        attempt_number=attempts,
                        error_code=err_code.value,
                        backoff_seconds=delay,
                        reason=f"Transient {err_code.value}; retrying.",
                    )
                )
                if delay > 0.0:
                    self._sleep_fn(delay)

    def _process_single_doc(
        self,
        batch: Dex8BatchRecord,
        doc_rec: DocumentExecutionRecord,
        *,
        cfg: Dex8BatchConfig,
        review_actor: AuthenticatedReviewer | None,
    ) -> DocumentExecutionRecord:
        batch_id = batch.batch_id
        job_id = self._job_ids[batch_id]
        exec_id = self._exec_ids[batch_id]
        cancel_ev = self._cancel_events[batch_id]
        ing_res = self._ingested_results[batch_id][doc_rec.document_id]

        if cancel_ev.is_set():
            _check_doc_transition(doc_rec.processing_status, DocumentExecStatus.CANCELLED)
            return replace(
                doc_rec,
                processing_status=DocumentExecStatus.CANCELLED,
                stage_status="CANCELLED",
                completed_at=utc_now(),
                execution_version=doc_rec.execution_version + 1,
            )

        started = time.monotonic()
        stage_recs: list[StageExecutionRecord] = list(doc_rec.stage_records)
        retry_hist: list[RetryEventRecord] = list(doc_rec.retry_history)
        warnings: list[str] = list(doc_rec.warnings)
        cur_status = doc_rec.processing_status
        _check_doc_transition(cur_status, DocumentExecStatus.RUNNING)
        cur_status = DocumentExecStatus.RUNNING
        last_cp_ref: str | None = doc_rec.checkpoint_reference
        current_stage = Dex8Stage.PDF_PREPARATION

        try:
            # Stage: PDF/OCR preparation (reuses DEX-2 / optional DEX-3 bounded by semaphore).
            cp_val = self._checkpoints.load_and_verify(
                job_id=job_id,
                execution_id=exec_id,
                document_id=doc_rec.document_id,
                stage_name=Dex8Stage.VALIDATION.value,
                expected_stage_version=cfg.stage_version,
                expected_input_fingerprint=doc_rec.source_sha256,
                expected_config_fingerprint=batch.config_fingerprint,
            )
            if cp_val.valid and cp_val.checkpoint is not None and cp_val.payload is not None:
                # Safe verified checkpoint reuse: never re-run completed work or duplicate outputs!
                val_status = str(cp_val.payload.get("quality_status", "NOT_ASSESSED"))
                q_score_raw = cp_val.payload.get("quality_score")
                q_score = float(q_score_raw) if isinstance(q_score_raw, (int, float)) else None
                crit_cnt = int(cp_val.payload.get("critical_exception_count", 0))
                inv_cnt = int(cp_val.payload.get("invoice_count", 0))
                out_key = str(cp_val.payload.get("output_reference", "")) or None
                final_st = (
                    DocumentExecStatus.REVIEW_REQUIRED
                    if crit_cnt > 0 or val_status in {"FAILED", "REVIEW_REQUIRED"}
                    else (
                        DocumentExecStatus.COMPLETED_WITH_WARNINGS
                        if val_status == "PASS_WITH_WARNINGS" or warnings
                        else DocumentExecStatus.COMPLETED
                    )
                )
                return replace(
                    doc_rec,
                    processing_status=final_st,
                    current_stage=Dex8Stage.OUTPUT_PREPARATION,
                    stage_status="RESUMED_FROM_CHECKPOINT",
                    checkpoint_reference=cp_val.checkpoint.checkpoint_id,
                    output_reference=out_key,
                    completed_at=utc_now(),
                    quality_status=val_status,
                    quality_score=q_score,
                    critical_exception_count=crit_cnt,
                    invoice_count=inv_cnt,
                    execution_version=doc_rec.execution_version + 1,
                    warnings=tuple(dict.fromkeys([*warnings, "Resumed from verified checkpoint."])),
                )

            def _do_pdf() -> Any:
                if (
                    cfg.enable_ocr_when_needed
                    and self._ocr_engine is not None
                    and self._pdf_renderer is not None
                ):
                    with self._ocr_semaphore:
                        return process_document_hybrid(
                            ing_res,
                            storage=self._storage,
                            config=cfg.ocr_config,
                            ocr_engine=self._ocr_engine,
                            pdf_renderer=self._pdf_renderer,
                        )
                return extract_pdf_document(ing_res, storage=self._storage)

            prep_out, att, dur = self._run_stage_with_retry(
                Dex8Stage.PDF_PREPARATION,
                doc_rec.document_id,
                _do_pdf,
                cfg=cfg,
                cancel_ev=cancel_ev,
                retry_hist=retry_hist,
            )
            stage_recs.append(
                StageExecutionRecord(Dex8Stage.PDF_PREPARATION, "COMPLETED", att, dur)
            )

            # Stage: Classification & Layout (DEX-4)
            current_stage = Dex8Stage.CLASSIFICATION_LAYOUT
            _check_doc_transition(cur_status, DocumentExecStatus.CLASSIFYING)
            cur_status = DocumentExecStatus.CLASSIFYING
            dex4_out, att, dur = self._run_stage_with_retry(
                Dex8Stage.CLASSIFICATION_LAYOUT,
                doc_rec.document_id,
                lambda: analyze_document_dex4(prep_out),
                cfg=cfg,
                cancel_ev=cancel_ev,
                retry_hist=retry_hist,
            )
            stage_recs.append(
                StageExecutionRecord(Dex8Stage.CLASSIFICATION_LAYOUT, "COMPLETED", att, dur)
            )

            # Stage: Invoice Extraction (DEX-5)
            current_stage = Dex8Stage.INVOICE_EXTRACTION
            _check_doc_transition(cur_status, DocumentExecStatus.EXTRACTING)
            cur_status = DocumentExecStatus.EXTRACTING
            dex5_out, att, dur = self._run_stage_with_retry(
                Dex8Stage.INVOICE_EXTRACTION,
                doc_rec.document_id,
                lambda: extract_documents_dex5(dex4_out, config=cfg.dex5_config),
                cfg=cfg,
                cancel_ev=cancel_ev,
                retry_hist=retry_hist,
            )
            stage_recs.append(
                StageExecutionRecord(Dex8Stage.INVOICE_EXTRACTION, "COMPLETED", att, dur)
            )

            # Stage: Financial & Field Validation (DEX-6 — mandatory!)
            current_stage = Dex8Stage.VALIDATION
            _check_doc_transition(cur_status, DocumentExecStatus.VALIDATING)
            cur_status = DocumentExecStatus.VALIDATING
            dex6_out, att, dur = self._run_stage_with_retry(
                Dex8Stage.VALIDATION,
                doc_rec.document_id,
                lambda: validate_documents_dex6(dex5_out, config=cfg.dex6_config),
                cfg=cfg,
                cancel_ev=cancel_ev,
                retry_hist=retry_hist,
            )
            stage_recs.append(
                StageExecutionRecord(Dex8Stage.VALIDATION, "COMPLETED", att, dur)
            )

            # Stage: Optional DEX-7 review case creation
            review_ref: str | None = None
            crit_cnt = sum(r.quality_assessment.critical_exception_count for r in dex6_out.reports)
            needs_review = any(
                r.final_status in {ValidationOverallStatus.FAILED, ValidationOverallStatus.REVIEW_REQUIRED}  # noqa: E501
                for r in dex6_out.reports
            )
            has_warnings = any(
                r.final_status is ValidationOverallStatus.PASS_WITH_WARNINGS
                for r in dex6_out.reports
            )
            if (
                cfg.enable_review_cases
                and needs_review
                and self._review_service is not None
                and review_actor is not None
            ):
                current_stage = Dex8Stage.REVIEW_CREATION
                created_refs: list[str] = []
                for orig_rec, val_rep in zip(dex5_out.records, dex6_out.reports, strict=False):
                    if val_rep.final_status in {
                        ValidationOverallStatus.FAILED,
                        ValidationOverallStatus.REVIEW_REQUIRED,
                    }:
                        case = self._review_service.create_case_from_validation(
                            orig_rec,
                            val_rep,
                            actor=review_actor,
                            job_id=job_id.value,
                            execution_id=exec_id.value,
                        )
                        created_refs.append(case.review_case_id)
                review_ref = ",".join(created_refs) if created_refs else None

            # Stage: Atomic per-document output + integrity-verified checkpoint
            current_stage = Dex8Stage.OUTPUT_PREPARATION
            doc_out_payload = json.dumps(
                {
                    "batch_id": batch_id,
                    "document_id": doc_rec.document_id,
                    "extraction": dex5_out.to_public_dict(),
                    "validation": dex6_out.to_public_dict(),
                    "review_case_reference": review_ref,
                },
                sort_keys=True,
                ensure_ascii=True,
            ).encode("utf-8")
            out_key = self._storage.publish_output(
                job_id,
                exec_id,
                f"doc_{doc_rec.document_id}.json",
                doc_out_payload,
            )

            first_q_status = (
                dex6_out.reports[0].final_status.value
                if dex6_out.reports
                else ValidationOverallStatus.NOT_ASSESSED.value
            )
            first_q_score = (
                dex6_out.reports[0].quality_assessment.overall_score
                if dex6_out.reports
                else None
            )
            if crit_cnt > 0 or any(
                r.final_status is ValidationOverallStatus.FAILED for r in dex6_out.reports
            ):
                q_status_agg = ValidationOverallStatus.FAILED.value
            elif needs_review:
                q_status_agg = ValidationOverallStatus.REVIEW_REQUIRED.value
            elif has_warnings:
                q_status_agg = ValidationOverallStatus.PASS_WITH_WARNINGS.value
            else:
                q_status_agg = first_q_status

            _cp_key, cp_rec = self._checkpoints.save(
                job_id=job_id,
                execution_id=exec_id,
                batch_id=batch_id,
                document_id=doc_rec.document_id,
                stage_name=Dex8Stage.VALIDATION.value,
                stage_version=cfg.stage_version,
                input_fingerprint=doc_rec.source_sha256,
                config_fingerprint=batch.config_fingerprint,
                output_ref=out_key,
                payload={
                    "quality_status": q_status_agg,
                    "quality_score": first_q_score,
                    "critical_exception_count": crit_cnt,
                    "invoice_count": len(dex5_out.records),
                    "output_reference": out_key,
                },
            )
            last_cp_ref = cp_rec.checkpoint_id
            stage_recs.append(
                StageExecutionRecord(
                    Dex8Stage.OUTPUT_PREPARATION,
                    "COMPLETED",
                    1,
                    0,
                    checkpoint_id=last_cp_ref,
                )
            )

            with self._lock:
                self._validation_outputs.setdefault(batch_id, {})[doc_rec.document_id] = dex6_out

            if needs_review:
                final_status = DocumentExecStatus.REVIEW_REQUIRED
            elif has_warnings or warnings:
                final_status = DocumentExecStatus.COMPLETED_WITH_WARNINGS
            else:
                final_status = DocumentExecStatus.COMPLETED

            _check_doc_transition(cur_status, final_status)
            total_att = sum(s.attempt_count for s in stage_recs)
            return replace(
                doc_rec,
                processing_status=final_status,
                current_stage=Dex8Stage.OUTPUT_PREPARATION,
                stage_status="COMPLETED",
                attempt_count=total_att,
                retry_count=len(retry_hist),
                completed_at=utc_now(),
                duration_ms=int((time.monotonic() - started) * 1000),
                checkpoint_reference=last_cp_ref,
                output_reference=out_key,
                review_case_reference=review_ref,
                execution_version=doc_rec.execution_version + 1,
                stage_records=tuple(stage_recs),
                retry_history=tuple(retry_hist),
                warnings=tuple(dict.fromkeys(warnings)),
                quality_status=q_status_agg,
                quality_score=first_q_score,
                critical_exception_count=crit_cnt,
                invoice_count=len(dex5_out.records),
            )
        except Exception as exc:
            cls, err_code, _retryable = classify_error(exc)
            is_cancel = cancel_ev.is_set() and err_code is ErrorCode.PROCESS_INTERRUPTED
            target_st = (
                DocumentExecStatus.CANCELLED if is_cancel else DocumentExecStatus.FAILED
            )
            stage_recs.append(
                StageExecutionRecord(
                    current_stage,
                    "CANCELLED" if is_cancel else "FAILED",
                    max(1, len(retry_hist) + 1),
                    int((time.monotonic() - started) * 1000),
                    error_code=err_code.value,
                    error_category=cls.value,
                    diagnostics=type(exc).__name__,
                )
            )
            return replace(
                doc_rec,
                processing_status=target_st,
                current_stage=current_stage,
                stage_status="CANCELLED" if is_cancel else "FAILED",
                attempt_count=doc_rec.attempt_count + max(1, len(retry_hist) + 1),
                retry_count=doc_rec.retry_count + len(retry_hist),
                last_error_code=err_code.value,
                last_error_category=cls.value,
                completed_at=utc_now(),
                duration_ms=int((time.monotonic() - started) * 1000),
                checkpoint_reference=last_cp_ref,
                execution_version=doc_rec.execution_version + 1,
                stage_records=tuple(stage_recs),
                retry_history=tuple(retry_hist),
                warnings=tuple(dict.fromkeys(warnings)),
            )

    def _finalize_batch_locked(
        self, batch: Dex8BatchRecord, docs: Sequence[DocumentExecutionRecord]
    ) -> Dex8BatchRecord:
        job_id = self._job_ids[batch.batch_id]
        exec_id = self._exec_ids[batch.batch_id]
        cancel_ev = self._cancel_events[batch.batch_id]
        updated = _apply_progress_to_batch(replace(batch, documents=tuple(docs)))

        accepted = updated.accepted_documents
        if cancel_ev.is_set() and (
            updated.cancelled_documents > 0 or updated.batch_status is BatchStatus.CANCELLING
        ):
            final_b = (
                BatchStatus.PARTIALLY_COMPLETED
                if (
                    updated.completed_documents
                    + updated.warning_documents
                    + updated.review_required_documents
                )
                > 0
                else BatchStatus.CANCELLED
            )
        elif accepted == 0:
            final_b = BatchStatus.VALIDATION_FAILED
        elif updated.failed_documents == accepted:
            final_b = BatchStatus.FAILED
        elif (
            updated.failed_documents > 0
            or updated.cancelled_documents > 0
            or updated.review_required_documents > 0
            or updated.rejected_documents > 0
        ):
            final_b = BatchStatus.PARTIALLY_COMPLETED
        elif updated.warning_documents > 0:
            final_b = BatchStatus.COMPLETED_WITH_WARNINGS
        else:
            final_b = BatchStatus.COMPLETED

        # Publish atomic batch summary, failed-doc report & manifest (never mark failed as ok!).
        summary_dict = updated.quality_summary.to_dict() if updated.quality_summary else {}
        summary_key = self._storage.publish_output(
            job_id,
            exec_id,
            "batch_summary.json",
            json.dumps(summary_dict, sort_keys=True, ensure_ascii=True).encode("utf-8"),
        )
        failed_docs = [
            d.to_dict()
            for d in updated.documents
            if d.processing_status in {DocumentExecStatus.FAILED, DocumentExecStatus.REJECTED}
        ]
        failed_key = self._storage.publish_output(
            job_id,
            exec_id,
            "failed_documents_report.json",
            json.dumps({"failed_or_rejected": failed_docs}, sort_keys=True, ensure_ascii=True).encode("utf-8"),  # noqa: E501
        )
        updated = replace(
            updated,
            batch_status=final_b,
            completed_at=utc_now(),
            batch_version=updated.batch_version + 1,
            summary_output_key=summary_key,
            failed_report_key=failed_key,
        )
        manifest_key = self._storage.publish_output(
            job_id,
            exec_id,
            "batch_manifest.json",
            json.dumps(updated.to_dict(), sort_keys=True, ensure_ascii=True).encode("utf-8"),
        )
        updated = replace(updated, manifest_output_key=manifest_key)
        self._batches[batch.batch_id] = updated
        return updated

    def run_batch(
        self,
        batch_id: str,
        *,
        customer_id: str,
        config: Dex8BatchConfig | None = None,
        review_actor: AuthenticatedReviewer | None = None,
        resume: bool = False,
    ) -> Dex8BatchRecord:
        """Execute (or resume from verified checkpoints) all runnable documents in a batch."""
        active_cfg = config if config is not None else self._config
        with self._lock:
            batch = self.get_batch(batch_id, customer_id=customer_id)
            if batch.batch_status in {
                BatchStatus.COMPLETED,
                BatchStatus.COMPLETED_WITH_WARNINGS,
                BatchStatus.VALIDATION_FAILED,
            }:
                return batch
            _check_batch_transition(batch.batch_status, BatchStatus.RUNNING)
            batch = replace(
                batch,
                batch_status=BatchStatus.RUNNING,
                started_at=batch.started_at or utc_now(),
                batch_version=batch.batch_version + 1,
                updated_at=utc_now(),
            )
            self._batches[batch_id] = batch
            if resume:
                self._cancel_events[batch_id].clear()
            docs = list(batch.documents)

        runnable_idx = [
            i
            for i, d in enumerate(docs)
            if d.processing_status
            in {
                DocumentExecStatus.QUEUED,
                DocumentExecStatus.ACCEPTED,
                DocumentExecStatus.FAILED,
                DocumentExecStatus.CANCELLED,
            }
            and d.document_id in self._ingested_results[batch_id]
        ]

        if active_cfg.max_concurrent_documents <= 1 or len(runnable_idx) <= 1:
            for i in runnable_idx:
                docs[i] = self._process_single_doc(
                    batch, docs[i], cfg=active_cfg, review_actor=review_actor
                )
        else:
            with ThreadPoolExecutor(max_workers=active_cfg.max_concurrent_documents) as pool:
                futs = [
                    (
                        i,
                        pool.submit(
                            self._process_single_doc,
                            batch,
                            docs[i],
                            cfg=active_cfg,
                            review_actor=review_actor,
                        ),
                    )
                    for i in runnable_idx
                ]
                for i, fut in futs:
                    docs[i] = fut.result()

        with self._lock:
            final_batch = self._finalize_batch_locked(batch, docs)

        _logger.info(
            "DEX-8 batch execution finished.",
            extra=LogContext(
                component="document_extraction.dex8_orchestrator",
                job_id=final_batch.job_id,
                execution_id=final_batch.execution_id,
                event_name="dex8_batch_finished",
            ).to_extra(
                batch_id=final_batch.batch_id,
                batch_status=final_batch.batch_status.value,
                completed=final_batch.completed_documents,
                warnings=final_batch.warning_documents,
                review_required=final_batch.review_required_documents,
                failed=final_batch.failed_documents,
                cancelled=final_batch.cancelled_documents,
            ),
        )
        return final_batch

    def cleanup_temporary(
        self, batch_id: str, *, customer_id: str, dry_run: bool = True
    ) -> dict[str, Any]:
        self.get_batch(batch_id, customer_id=customer_id)
        with self._lock:
            return cleanup_temp_artifacts(
                self._storage, self._job_ids[batch_id], self._exec_ids[batch_id], dry_run=dry_run
            )
