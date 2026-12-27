# DEX-8 — Lifecycles, Recovery Architecture, Idempotency & Runbooks

---

## 1. Batch & Document State Machines

### `BatchStatus` (`ALLOWED_BATCH_TRANSITIONS`)
`CREATED` -> `VALIDATING` -> `READY` / `VALIDATION_FAILED` -> `QUEUED` -> `RUNNING` -> `COMPLETED` / `COMPLETED_WITH_WARNINGS` / `PARTIALLY_COMPLETED` / `FAILED` / `CANCELLING` -> `CANCELLED` / `RECOVERY_REQUIRED`.

### `DocumentExecStatus` (`ALLOWED_DOC_EXEC_TRANSITIONS`)
`ACCEPTED` -> `QUEUED` -> `RUNNING` -> `CLASSIFYING` -> `EXTRACTING` -> `VALIDATING` -> `REVIEW_REQUIRED` / `COMPLETED` / `COMPLETED_WITH_WARNINGS` / `FAILED` / `CANCELLED` / `RETRY_PENDING` / `EXPIRED`. `REJECTED` is terminal from ingestion.

### Exact Partial-Completion Rules
- **`COMPLETED`:** All accepted docs completed cleanly (`0` warnings, `0` failed, `0` cancelled, `0` review_required, `0` rejected).
- **`COMPLETED_WITH_WARNINGS`:** All accepted docs finished cleanly with non-blocking warnings only.
- **`PARTIALLY_COMPLETED`:** Mix of succeeded/review docs alongside failed, cancelled, rejected, or review-required docs — valid outputs retained.
- **`FAILED`:** Every accepted document failed (`failed_documents == accepted_documents`).
- **`CANCELLED`:** Cancelled before any document succeeded.
- **`VALIDATION_FAILED`:** Zero documents passed DEX-1 ingestion.

---

## 2. Concurrency, Retry & Backoff Policy

- **Document concurrency:** `max_concurrent_documents` (`1..16`, default `4`) via `ThreadPoolExecutor`.
- **OCR concurrency:** `max_concurrent_ocr` (`1..8`, default `2`) via dedicated `threading.Semaphore`.
- **Retry reuse:** Calls `workora_engine.processing.retry.classify_error` and `compute_backoff_delay` directly. Only retryable infrastructure/processing errors retry up to `retry_config.max_retries`; permanent `InputError` / `DataError` / `CONFIGURATION_ERROR` / `SecurityError` fail on attempt 1.
- **Idempotency:** Batch key derives from `sha256(customer_id:idempotency_key:config_fingerprint)`. Identical config returns the existing batch; new config intentionally creates a distinct batch unless `SKIP_DUPLICATE` is selected.

---

## 3. Checkpoint Integrity & Recovery Design (`DocumentCheckpointStore`)

- Stored via `LocalStorageBackend.save_intermediate` (`0o600` files in `0o700` dirs via atomic `os.replace`).
- Envelope stores `{meta, payload}` with `output_sha256 = canonical_sha256(payload)`.
- `load_and_verify` rejects any mismatch in `stage_version`, `input_fingerprint`, `config_fingerprint`, or `output_sha256`, as well as truncated/malformed JSON.
- `cleanup_temp_artifacts(..., dry_run=True)` defaults to dry-run so recovery checkpoints are never deleted prematurely.

---

## 4. Progress Methodology & Cancellation Behaviour

- `BatchProgressSnapshot` counts strictly from live `DocumentExecutionRecord`s; `percent_complete = terminal / total * 100`.
- `eta_seconds` is `None` until at least 2 accepted documents finish (`avg_document_duration_ms * remaining / 1000`).
- `request_cancellation()` sets the per-batch `threading.Event` and transitions `RUNNING -> CANCELLING` (or `READY/QUEUED -> CANCELLED`). Running stages abort at safe stage boundaries before writing incomplete outputs; completed results remain published.

---

## 5. Failure Recovery Runbooks

1. **Transient storage blip (`PARTIALLY_COMPLETED` with retry exhaustion):** Fix underlying disk/storage availability, then call `run_batch(batch_id, customer_id=..., resume=True)`. Completed docs are skipped; failed docs retry cleanly.
2. **Corrupted checkpoint (`Checkpoint payload SHA-256 integrity mismatch`):** Do not bypass verification. Re-run the affected batch/document with `resume=True` so the invalid checkpoint is ignored and safely regenerated.
3. **Configuration drift (`stage_version` / `config_fingerprint` mismatch):** Expected invalidation — submit an intentional reprocess batch with the new config so prior artifacts stay preserved.
4. **Accidental cancellation:** Call `run_batch(batch_id, customer_id=..., resume=True)` to clear the cancellation event and finish pending documents without duplicating already-completed ones.
