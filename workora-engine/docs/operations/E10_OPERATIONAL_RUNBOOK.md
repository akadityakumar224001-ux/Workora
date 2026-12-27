# Workora Core Engine — E10 Operational Runbook

All commands below assume working directory `/workspaces/Workora/workora-engine` and `PYTHONPATH=src`. Every command corresponds directly to implemented CLI subcommands in `src/workora_engine/cli/main.py` or Python APIs in `workora_engine`.

---

## 1. Starting an Engine Execution

```bash
PYTHONPATH=src python3 -m workora_engine run-pipeline \
  --engine config/engine.json \
  --limits config/limits.json \
  --pipeline config/pipeline.example.json \
  --mapping config/mapping_policy.example.json \
  --consolidation config/consolidation.example.json \
  --quality config/quality_rules.example.json \
  --deduplication config/deduplication.example.json \
  --dataset-id <dataset_id> \
  --workspace <workspace_dir> \
  <input_file_1> [<input_file_2> ...]
```

Exit codes: `0` for `COMPLETED` / `COMPLETED_WITH_WARNINGS`; `1` for `INPUT_REJECTED`, `FAILED`, `CANCELLED`, or `WorkoraError`.

## 2. Inspecting Job Status & Execution History

Run read-only diagnostics or inspect persisted JSON under `<workspace>/metadata/jobs/<job_id>/<exec_id>.json` and `<workspace>/metadata/transitions/<job_id>/<exec_id>.json`, or via Python:

```python
from pathlib import Path
from workora_engine.storage import LocalMetadataStore

store = LocalMetadataStore(Path("<workspace_dir>/metadata"))
for job in store.list_jobs():
    print(job.job_id.value, job.execution_id.value, job.status.value, job.current_stage)
```

## 3. Reviewing Stage Failures

Inspect `<workspace>/outputs/<job_id>/<exec_id>/pipeline/pipeline_manifest.json` (`stages[]`, `error_summary[]`, `warning_summary[]`). Each failed stage records `status`, `error_code`, `error_safe`, `attempt_count`, and `retry_history[]`.

## 4. Diagnosing Errors & System Health

```bash
PYTHONPATH=src python3 -m workora_engine diagnose \
  --workspace <workspace_dir> \
  --engine config/engine.json \
  --limits config/limits.json
```

Exit `0` for `HEALTHY`/`WARNING`; `1` for `DEGRADED`/`UNAVAILABLE`. Classify any Python exception programmatically with `workora_engine.operations.diagnose_error(exc)`.

## 5. Retrying Eligible Failures

- **Automatic bounded retry:** transient failures (`STORAGE_UNAVAILABLE`, `DATABASE_UNAVAILABLE`, `PROCESS_INTERRUPTED`, `TIMEOUT_ERROR`) retry automatically per `retry` config in `pipeline.example.json`.
- **Permanent failures** (`EMPTY_FILE`, `CORRUPTED_FILE`, `CONFIGURATION_ERROR`, `MAPPING_CONFLICT`, `QUALITY_THRESHOLD_EXCEEDED`, security errors) are never retried automatically. Fix the root cause first, then resubmit.

## 6. Resuming Recoverable Executions

1. Scan read-only for interrupted executions and checkpoint validity:
   ```bash
   PYTHONPATH=src python3 -m workora_engine recover-scan \
     --workspace <workspace_dir> \
     --stale-hours 24
   ```
2. For custom `PipelineOrchestrator` executions where `recoverable=true`, call `orchestrator.run(..., job_id=..., resume_from_execution_id=..., retry_of_execution_id=...)` with identical inputs/config.
3. For concrete E1–E7 `run_data_processing_pipeline` jobs whose checkpoints store lightweight summaries only, do **not** force mid-pipeline resume; mark the interrupted run `FAILED` and restart cleanly from Stage 1 (`ALLOW_NEW_EXECUTION` if needed).

## 7. Marking Unrecoverable Interrupted Jobs

```python
from pathlib import Path
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.operations import mark_interrupted_execution_failed
from workora_engine.storage import LocalMetadataStore

store = LocalMetadataStore(Path("<workspace_dir>/metadata"))
mark_interrupted_execution_failed(
    JobId("job_<32hex>"),
    ExecutionId("exec_<32hex>"),
    metadata_store=store,
    reason="Confirmed unrecoverable after process crash; restarting.",
)
```

## 8. Cancelling Executions & Graceful Shutdown

Pass a `threading.Event` obtained from `ShutdownCoordinator.register_execution(exec_id)` into `run_data_processing_pipeline(..., cancellation_event=evt)`. Call `coordinator.request_shutdown("maintenance")` (or install SIGTERM/SIGINT via `coordinator.install_signal_handlers()`) to stop starting new stages and transition cleanly to `CANCELLED`.

## 9. Verifying Output & Package Integrity

```bash
PYTHONPATH=src python3 -m workora_engine verify-package \
  <workspace_dir>/deliveries/<job_id>/<pkg_id>/v1/WORKORA_DELIVERY_<pkg_id>.zip
```

Exit `0` if valid; `1` if any missing file, unexpected file, unsafe archive entry, or checksum/manifest mismatch is detected.

## 10. Identifying Orphaned Resources & Running Safe Cleanup

Always dry-run first:

```bash
PYTHONPATH=src python3 -m workora_engine cleanup-orphans \
  --workspace <workspace_dir> \
  --retention-hours 24
```

Only after reviewing the dry-run JSON output and ensuring no matching execution is active, apply deletion:

```bash
PYTHONPATH=src python3 -m workora_engine cleanup-orphans \
  --workspace <workspace_dir> \
  --retention-hours 24 \
  --apply
```

## 11. Creating & Restoring Metadata Backups

```bash
# Create + auto-verify versioned metadata backup (metadata, registry, manifests, checkpoints)
PYTHONPATH=src python3 -m workora_engine backup-metadata \
  --workspace <workspace_dir> \
  --backup-dir <backup_root_dir> \
  --label pre-change

# Verify + restore safely (refuses overwriting newer live files by default)
PYTHONPATH=src python3 -m workora_engine restore-metadata \
  --backup <backup_root_dir>/<backup_id> \
  --workspace <target_workspace_dir>
```

Pass `--allow-overwrite-newer` only after confirming intentional rollback of newer metadata. Note: backups exclude raw customer `inputs/` and delivered data blobs (`deliveries/`).

## 12. Investigating Corrupted Checkpoints

1. Run `diagnose --workspace <workspace_dir>` and check `checkpoints.corrupt_checkpoints`.
2. Run `recover-scan --workspace <workspace_dir>` to list `corrupt_checkpoint_keys`.
3. Never edit checksums or resume from corrupted checkpoints. Mark the job `FAILED` and restart from verified original inputs.

## 13. Handling Incomplete Publication

- Staging directories under `<workspace>/tmp/<job_id>/<exec_id>/delivery_staging/` are removed automatically on rollback.
- If a hard crash left a staging dir behind, confirm `verify-package` fails on any destination path, run `cleanup-orphans --dry-run` / `--apply`, and re-run `package-delivery`.

## 14. Handling Insufficient Disk Space & Permission Errors

- **Disk space (`DISK_FULL` / `diagnose` `disk_space=DEGRADED`):** run `cleanup-orphans --dry-run`, confirm retention windows, reclaim stale temp directories or expand volume capacity, then retry.
- **Permission denied (`PERMISSION_DENIED`):** verify workspace ownership and `0700` dir / `0600` file permissions; never run with elevated world-writable (`0777`) permissions.

## 15. Escalating Unrecoverable Failures

When a failure is classified `INTERNAL`, `INTEGRITY` (tampering/corruption), or `SECURITY` (`PATH_TRAVERSAL_DETECTED`, `INVALID_FILE_SIGNATURE`, `ARCHIVE_BOMB_DETECTED`):
1. Halt automatic retries and do not deliver outputs.
2. Preserve `pipeline_manifest.json`, `metadata/`, `registry/audit/delivery_audit.json`, and retained `tmp/` artifacts.
3. Capture `diagnose` JSON output and escalate with `job_id`, `execution_id`, `error_code`, and SHA-256 of the affected input/artifact (never copy raw sensitive customer payloads into tickets).
