# DEX-10 — Operational Runbooks (13 Failure Scenarios)

Every runbook follows the 6-part structure: **(1) Identify**, **(2) Diagnose**, **(3) Retry safety**, **(4) Recover**, **(5) Do NOT change manually**, **(6) Verify**.

---

## 1. Failed Batch Investigation
1. **Identify:** `batch.batch_status in {FAILED, PARTIALLY_COMPLETED}` or elevated `DexMetricsCollector.snapshot()["failed_documents"]`.
2. **Diagnose:** Call `inspect_dex_batch_diagnostics(batch, storage=..., registry=..., package_id=...)`; review `why_stopped` and `failed_documents_summary`.
3. **Retry safety:** Safe only if failure class is `TRANSIENT` or root cause was resolved.
4. **Recover:** Fix underlying cause, then `orch.run_batch(batch_id, customer_id=..., resume=True)`.
5. **Do NOT:** Overwrite published DEX-9 packages or clear completed document checkpoints.
6. **Verify:** Confirm `batch_status` advances and `package_integrity_passed is True`.

## 2. Failed Document Investigation
1. **Identify:** `doc.processing_status == FAILED` inside `failed_documents_report.json`.
2. **Diagnose:** Check `doc.current_stage`, `doc.last_error_code`, `doc.last_error_category`, and `doc.retry_count`.
3. **Retry safety:** `classify_dex_failure(exc).retryable` — never retry `INPUT`/`PERMANENT`/`CONFIGURATION`.
4. **Recover:** Fix input or config; resubmit intentionally with a new `config_fingerprint` or `resume=True` after transient clear.
5. **Do NOT:** Manually edit extracted JSON to suppress validation errors.
6. **Verify:** Document reaches `COMPLETED`, `COMPLETED_WITH_WARNINGS`, or `REVIEW_REQUIRED` with DEX-6 output.

## 3. OCR Failures
1. **Identify:** `OCR_ENGINE_UNAVAILABLE`, `OCR_RENDERER_UNAVAILABLE`, `OCR_EXECUTION_ERROR`, or `TIMEOUT_ERROR`.
2. **Diagnose:** Run E10 `run_health_diagnostics()` and confirm local `tesseract`/`tessdata`/`pypdfium2`/`Pillow` availability.
3. **Retry safety:** Retry only transient `TIMEOUT_ERROR`; do not retry missing binaries/languages.
4. **Recover:** Install approved host packages/tessdata or increase `timeout_seconds`, then `resume=True`.
5. **Do NOT:** Silently fall back to empty text and mark the page `COMPLETED`.
6. **Verify:** Confirm OCR stage emits page text and valid checkpoint envelope.

## 4. Resource-Limit Failures
1. **Identify:** `RESOURCE_LIMIT_EXCEEDED`, `FILE_TOO_LARGE`, `PDF_PAGE_LIMIT_EXCEEDED`, `IMAGE_LIMIT_EXCEEDED`.
2. **Diagnose:** Inspect `DexMetricsCollector.snapshot()["resource_limit_failures"]` and configured caps.
3. **Retry safety:** Not retryable under the same limits.
4. **Recover:** Split oversized batch/PDF or explicitly raise approved config caps (`Dex8BatchConfig` / `Dex9ExportConfig`).
5. **Do NOT:** Disable resource caps globally.
6. **Verify:** Re-run completes cleanly within new configured bounds.

## 5. Interrupted Execution
1. **Identify:** Non-terminal `RUNNING`/`CANCELLING` batch after restart/termination.
2. **Diagnose:** Run `inspect_dex_batch_diagnostics()` to list `checkpoint_findings` and `orphan_staging_dirs`.
3. **Retry safety:** Safe — completed stages with verified SHA-256 checkpoints are skipped.
4. **Recover:** Clean orphan staging dirs (`scan_and_clean_orphan_staging(storage, dry_run=False)`), then `run_batch(..., resume=True)`.
5. **Do NOT:** Reuse partial files inside `.dex9_stage_*` or `.docstage_*`.
6. **Verify:** Zero orphan dirs remain and all documents reach terminal status.

## 6. Checkpoint Recovery
1. **Identify:** `checkpoint_findings` shows `CORRUPTED` or `MISSING`.
2. **Diagnose:** Check SHA-256 mismatch or `stage_version`/`config_fingerprint` drift.
3. **Retry safety:** Safe — orchestrator automatically ignores invalid checkpoints and regenerates them.
4. **Recover:** Execute `run_batch(batch_id, customer_id=..., resume=True)`.
5. **Do NOT:** Patch `output_sha256` inside a checkpoint file manually.
6. **Verify:** Re-run `inspect_dex_batch_diagnostics()` confirms all checkpoints show `VERIFIED`.

## 7. Corrupted Artifact Investigation
1. **Identify:** `artifact_findings` reports `CHECKSUM_MISMATCH` or `MISSING`, or `retrieve_verified_artifact` raises `OUTPUT_VALIDATION_ERROR`.
2. **Diagnose:** Record `artifact_id`, `package_id`, expected vs actual SHA-256.
3. **Retry safety:** Safe to regenerate a **new** immutable package version.
4. **Recover:** Re-run `package_and_publish_dex9(...)` producing `vN+1` while keeping `vN` preserved for audit.
5. **Do NOT:** Overwrite or delete corrupted published files in place.
6. **Verify:** New package version passes `inspect_dex_batch_diagnostics()` (`package_integrity_passed=True`).

## 8. Package Integrity Failures
1. **Identify:** `Package integrity verification failed` during DEX-9 staging (e.g., FK mismatch, duplicate invoice, `testzip()` failure).
2. **Diagnose:** Inspect failed `Dex9VerificationCheck` names; confirm zero partial package registered in `ArtifactRegistry`.
3. **Retry safety:** Fix root consolidation defect before retrying; never force publication.
4. **Recover:** Resolve data/schema issue and rerun `package_and_publish_dex9(...)`.
5. **Do NOT:** Publish staged files manually from `.dex9_stage_*`.
6. **Verify:** All `Dex9VerificationCheck` entries pass and `registry.get_package()` lists the new version.

## 9. Retry Exhaustion
1. **Identify:** `doc.retry_count == retry_config.max_retries` and `doc.processing_status == FAILED`.
2. **Diagnose:** Review `doc.retry_history` error codes and backoff delays.
3. **Retry safety:** Only after resolving the persistent transient outage.
4. **Recover:** Restore dependency/storage health, then `run_batch(..., resume=True)`.
5. **Do NOT:** Configure unbounded retries.
6. **Verify:** Subsequent attempt succeeds without exceeding retry caps.

## 10. Storage Failures (`DISK_FULL`, `PERMISSION_DENIED`, `STORAGE_UNAVAILABLE`)
1. **Identify:** `InfrastructureError` and `DexMetricsCollector.snapshot()["storage_failures"] > 0`.
2. **Diagnose:** Check disk free space (`df -h`), directory modes (`0o700`), and file ownership.
3. **Retry safety:** Safe after disk space/permissions are restored.
4. **Recover:** Free space or restore permissions, verify `.dex9_stage_*` auto-cleaned, retry batch/export.
5. **Do NOT:** Set world-writable `0o777` permissions on storage directories.
6. **Verify:** Atomic writes succeed and files retain `0o600` permissions.

## 11. Safe Cleanup
1. **Identify:** `inspect_dex_batch_diagnostics().orphan_staging_dirs` is non-empty.
2. **Diagnose:** Confirm no active process is writing inside `.dex9_stage_*` / `.docstage_*` / `.tmp_*`.
3. **Retry safety:** Always run `dry_run=True` first.
4. **Recover:** Run `scan_and_clean_orphan_staging(storage, dry_run=False)`.
5. **Do NOT:** Delete `outputs/`, `registry/`, or active `dex8cp_*` recovery checkpoints.
6. **Verify:** `orphan_staging_dirs == ()` and published package checksums remain `OK`.

## 12. Backup and Restore
1. **Identify:** Scheduled maintenance or pre-migration metadata protection.
2. **Diagnose:** Call `verify_backup(backup_dir)` and inspect `BACKUP_MANIFEST.json`.
3. **Retry safety:** Restore fails closed if checksum or manifest check fails.
4. **Recover:** `create_metadata_backup(workspace_dir, backup_root)` -> `verify_backup(...)` -> `restore_metadata_backup(backup_dir, target_workspace_dir)`.
5. **Do NOT:** Assume raw `inputs/` or large CSV/XLSX outputs are inside metadata-only backups (explicitly documented in E10 `backup.py`).
6. **Verify:** `restore_result.restored_files > 0` and `restore_result.rolled_back is False`, and restored registry JSON loads cleanly.

## 13. Graceful Shutdown
1. **Identify:** `SIGTERM`/`SIGINT` or planned maintenance window.
2. **Diagnose:** Call `DexShutdownGuard.trigger_graceful_shutdown(reason)`.
3. **Retry safety:** Cancelled batches resume cleanly via `resume=True`.
4. **Recover:** Wait for active workers to exit at safe stage boundary; verify completed docs persisted and unprocessed docs marked `CANCELLED`.
5. **Do NOT:** Issue `SIGKILL` unless the process is unresponsive after graceful wait.
6. **Verify:** New submissions are rejected while shutting down (`PROCESS_INTERRUPTED`), and `resume=True` finishes pending work on restart.
