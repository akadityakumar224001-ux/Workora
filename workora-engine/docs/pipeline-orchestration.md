# Pipeline Orchestration & Execution Management (Milestone E8)

`workora_engine.processing` provides the modular 8-stage pipeline orchestration, job lifecycle, bounded retry, integrity-verified checkpointing, idempotency, resource-quota, and execution-manifest layer coordinating E1–E7.

> **Status:** Implemented with zero external runtime dependencies (stdlib only).  
> **Not production-ready.** Durable SQLite/PostgreSQL metadata storage with migrations and backup/restore (E9), chunked disk-backed E6/E7 execution, malware scanning, and cloud orchestration remain pending.

## 1. Architecture & Separation of Concerns

| Module | Responsibility |
|---|---|
| `processing/models.py` | Immutable contracts: `StageId`, `StageStatus`, `ErrorClassification`, `ReexecutionPolicy`, `PipelineDefinition`, `PipelineConfig`, `ResourceLimits`, `StageOutput`, `StageResult`, `CheckpointRecord`, `PipelineExecutionManifest`, `PipelineExecutionResult` |
| `processing/pipeline.py` | Default 8-stage DAG builder, mandatory-stage guards, Kahn cycle detection, topological ordering |
| `processing/retry.py` | 8-category error classification, bounded exponential backoff with symmetric jitter (SHA-256 deterministic optional seed), selective retry executor |
| `processing/checkpoints.py` | Atomic, SHA-256-sealed checkpoint persistence and strict integrity/input/config/pipeline/output-existence verification via `StorageBackend` |
| `processing/resource_manager.py` | Thread-safe `BoundedSemaphore` concurrency gates (jobs & stages), file/total/temp/intermediate quotas, deadlines, optional `tracemalloc` cap |
| `processing/execution.py` | Isolated per-execution `ExecutionContext`, validated `JobStatus` transition recorder, and `expire_abandoned_job()` |
| `processing/orchestrator.py` | Provider-neutral `PipelineOrchestrator` coordinating lifecycle, idempotency, checkpoint resumption, retry, finalisation, manifest publication, and retention-aware cleanup |
| `processing/data_processing_pipeline.py` | Concrete E1–E7 stage adapters (`run_data_processing_pipeline`), strict JSON `load_pipeline_config()`, and atomic local manifest publication (`pipeline_manifest.json` + `execution_summary.json`) |
| `storage/metadata.py` | Thread-safe `LocalMetadataStore` (`MetadataStore` implementation: in-memory or atomic JSON persistence with `0700`/`0600` permissions) |

Note on `WORKORA-ENGINE-001` §25 alignment: the approved architecture roadmap originally split output/manifest (E8) and checkpoint/retry/recovery (E9); per the latest explicitly approved Milestone E8 specification, E8 implements the unified orchestration layer including bounded retry, safe checkpointing/recovery, idempotency, final validation, and manifest publication. Persistent SQLite/PostgreSQL metadata storage and operational maintenance remain queued for E9.

## 2. Canonical 8-Stage Execution Sequence

| # | `StageId` | Upstream Module | Optional? | Checkpointable? | Retryable? |
|---:|---|---|---|---|---|
| 1 | `JOB_INIT` | E1/E2 config + `ResourceManager` | No | No | No |
| 2 | `FILE_INGESTION` | E3 `ingest_files` | No | Yes | Yes |
| 3 | `SCHEMA_DISCOVERY` | E4 profiler, mapping, comparison, drift | No | Yes | No |
| 4 | `STANDARDISATION_CONSOLIDATION` | E5 `consolidate_datasets` | No | Yes | Yes |
| 5 | `DEDUPLICATION_RECONCILIATION` | E6 `deduplicate_records` / `reconcile_datasets` | Yes | Yes | Yes |
| 6 | `DATA_QUALITY_ASSESSMENT` | E7 `assess_data_quality` / `publish_quality_reports` | No | Yes | No |
| 7 | `FINAL_VALIDATION` | Live SHA-256 + count + lineage + quality gate | No | No | No |
| 8 | `DELIVERY_PREPARATION` | Atomic `pipeline_manifest.json` + `execution_summary.json` | No | No | Yes |

Mandatory security, ingestion, schema, quality, final-validation, and delivery stages cannot be disabled (`validate_pipeline_definition()` raises `CONFIGURATION_ERROR`). Disabled optional stages emit `StageStatus.SKIPPED` with an explicit `skip_reason`.

## 3. Job Lifecycle & State Transitions

Reuses all 14 `JobStatus` states from `core/status.py`:

- Pre-flight: `CREATED` → `VALIDATING_INPUT` → `INPUT_REJECTED` (permanent validation or security rejection during Stage 1/2) or `READY` → `QUEUED` → `RUNNING`.
- Completion: `RUNNING` → `COMPLETED`, `COMPLETED_WITH_WARNINGS`, `FAILED`, or `CANCELLED`.
- Abandonment: non-terminal `CREATED`, `READY`, `QUEUED`, `PAUSED`, `RETRY_PENDING` jobs older than `abandonment_ttl_seconds` transition cleanly via `expire_abandoned_job()` → `EXPIRED`.
- Stage statuses (`StageStatus`): `PENDING`, `READY`, `RUNNING`, `SUCCEEDED`, `SUCCEEDED_WITH_WARNINGS`, `FAILED`, `RETRY_PENDING`, `SKIPPED`, `CANCELLED`.
- A job is **never** marked `COMPLETED` when any mandatory stage fails, final validation fails, or manifest publication fails.

## 4. Retry, Classification & Recovery

`processing/retry.py` maps exceptions into 8 `ErrorClassification` classes:

| Classification | Retryable? | Examples |
|---|---|---|
| `TRANSIENT_INFRASTRUCTURE` | Yes (bounded) | `STORAGE_UNAVAILABLE`, `DATABASE_UNAVAILABLE`, `PROCESS_INTERRUPTED` |
| `PERMANENT_VALIDATION` | No | `EMPTY_FILE`, `CORRUPTED_FILE`, `INVALID_CSV_STRUCTURE`, `MAPPING_CONFLICT` |
| `SECURITY` | No | `PATH_TRAVERSAL_DETECTED`, `INVALID_FILE_SIGNATURE`, `ARCHIVE_BOMB_DETECTED` |
| `CONFIGURATION` | No | `CONFIGURATION_ERROR`, `INVALID_QUALITY_RULE`, `UNSAFE_CONFIGURATION` |
| `RESOURCE_LIMIT` | No | `RESOURCE_LIMIT_EXCEEDED`, `DISK_FULL`, `FILE_TOO_LARGE`, `FILE_LIMIT_EXCEEDED` |
| `DATA_QUALITY` | No | `QUALITY_THRESHOLD_EXCEEDED`, `CONFLICTING_RECORDS`, `CURRENCY_MISMATCH` |
| `OUTPUT_DELIVERY` | No | `OUTPUT_VALIDATION_ERROR`, `PERMISSION_DENIED` |
| `PROCESSING` | Only `TIMEOUT_ERROR` | `TRANSFORMATION_ERROR`, `UNEXPECTED_ERROR` |

Backoff formula: `min(base_delay * 2^(attempt-1), max_delay) * (1 + jitter)` with symmetric `±jitter_ratio`, bounded by `max_retries`, `max_retry_attempts`, `retry_window_seconds`, and job `deadline_monotonic`.

### Safe Checkpoint Design

Each checkpoint (`checkpoint_<stage>.json`) stores `checkpoint_version`, `execution_id`, `job_id`, `stage_id`, `completed_boundary`, `input_fingerprint`, `config_fingerprint`, `pipeline_version`, `output_refs`, `lineage_metadata`, `payload`, `payload_sha256`, and `created_at`.

Before resuming a stage from a prior execution, `CheckpointManager.load_and_verify()` requires ALL of:
1. Readable JSON object with matching `CHECKPOINT_FORMAT_VERSION` (`1.0.0`).
2. `canonical_sha256(payload) == payload_sha256`.
3. Exact match of `input_fingerprint`, `config_fingerprint`, and `pipeline_version`.
4. Every referenced intermediate `output_ref` still exists in `StorageBackend`.

Any failure marks the checkpoint invalid, appends an explicit warning, and safely re-runs the stage. **Limitation:** concrete E3/E4 handlers store lightweight metadata summaries in checkpoints (not full pickled `IngestionResult`/`DatasetSchema` graphs), so checkpoint resumption skips stages reliably in `PipelineOrchestrator` custom-stage workflows while concrete E1–E7 `run_data_processing_pipeline` re-runs from Stage 2 unless full object snapshots are added in E9.

## 5. Idempotency & Duplicate Protection

`PipelineConfig.to_canonical_dict()` fingerprints **processing semantics only** (`pipeline_name`, `pipeline_version`, `config_version`, `enabled_stages`, `reject_on_any_input_rejection`, `halt_on_mapping_review`, `halt_on_critical_quality`, `subconfig_fingerprint`). Submission/retention knobs (`reexecution_policy`, `retain_intermediate_*`, `abandonment_ttl_seconds`) are excluded so identical business jobs match across resubmission modes:

1. `REJECT_DUPLICATE`: raises `ProcessingError(DUPLICATE_EXECUTION)`.
2. `RETURN_EXISTING`: returns completed `JobRecord` with `skipped_duplicate=True`.
3. `ALLOW_NEW_EXECUTION`: runs a fresh `ExecutionId` linked via `parent_job_id`.
4. Changed inputs or changed processing config: produces a new fingerprint and never reuses stale outputs.

## 6. Resource Configuration (`config/pipeline.example.json`)

Key controls in `ResourceLimits`: `max_file_size_bytes`, `max_total_input_bytes`, `max_file_count`, `max_execution_duration_seconds`, `max_memory_bytes` (optional), `max_concurrent_jobs`, `max_concurrent_stages`, `max_temp_storage_bytes`, `max_intermediate_bytes`, `max_retry_attempts`.

Temporary files are deleted on success (`retain_intermediate_on_success=false`) and retained on failure (`retain_intermediate_on_failure=true`) to preserve recovery and audit evidence.

## 7. Execution Manifest Schema

Written atomically to `outputs/<job_id>/<exec_id>/pipeline/pipeline_manifest.json` (plus `execution_summary.json`) and re-parsed after `os.replace()` to confirm integrity:

`manifest_version`, `job_id`, `execution_id`, `execution_status`, `started_at`, `ended_at`, `duration_ms`, `input_files`, `source_file_hashes`, `pipeline_version`, `config_version`, `config_fingerprint`, `idempotency_key`, `stages`, `processing_stats`, `quality_summary`, `exception_counts`, `output_files`, `output_hashes`, `warning_summary`, `error_summary`, `checkpoint_refs`, `finalisation_status` (`FINALISED` / `NOT_FINALISED` / `PUBLICATION_FAILED`), `resumed_from_stage`, `is_retry_of_execution_id`.

## 8. CLI & Python API Usage

```bash
cd workora-engine
PYTHONPATH=src python3 -m workora_engine run-pipeline \
  --engine config/engine.json \
  --limits config/limits.json \
  --pipeline config/pipeline.example.json \
  --mapping config/mapping_policy.example.json \
  --consolidation config/consolidation.example.json \
  --quality config/quality_rules.example.json \
  --deduplication config/deduplication.example.json \
  --workspace /tmp/workora_pipeline_ws \
  path/to/sales.csv
```

Exit code is `0` for `COMPLETED` / `COMPLETED_WITH_WARNINGS` and `1` for `INPUT_REJECTED`, `FAILED`, `CANCELLED`, or `WorkoraError`.

## 9. Synthetic Benchmarks

Measured on CPython `3.14.2`, Linux, `tracemalloc` active, full 8-stage pipeline with E6 deduplication enabled (`business_key_fields=(customer_id, invoice_date)`):

| Records | Total (ms) | Recs / s | Peak MiB | Input KiB | Output KiB | S2 Ingest | S3 Schema | S4 E5 | S5 E6 | S6 E7 | S7 Verify | S8 Deliver |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 100 | 530.3 | 189 | 1.26 | 3.7 | 54.9 | 21 | 58 | 137 | 78 | 69 | 43 | 4 |
| 1,000 | 2,140.2 | 467 | 1.75 | 37.9 | 363.2 | 37 | 278 | 1,208 | 190 | 296 | 34 | 3 |
| 5,000 | 7,751.0 | 645 | 6.99 | 193.4 | 1,754.9 | 132 | 1,146 | 4,194 | 1,100 | 1,048 | 23 | 3 |

- **Retry + 8 checkpoints micro-benchmark** (1 transient retry, zero sleep): `21.75 ms`.
- **Concurrent `2 × 1,000` rows** (`max_concurrent_jobs=2`): `2,417.2 ms` (`['COMPLETED', 'COMPLETED']`, `errors=[]`, +12.9% vs single 1,000-row run).

## 10. Known Limitations

- `LocalMetadataStore` uses atomic JSON files under `<workspace>/metadata/` (no SQLite/PostgreSQL ACID transactions, migrations, or backup/restore yet — planned for E9).
- Concrete E3–E7 adapters rely on `LocalStorageBackend` (`resolve_internal_path`, atomic `os.replace`) while `PipelineOrchestrator` and `CheckpointManager` depend only on `StorageBackend`.
- Resuming concrete E1–E7 runs directly from mid-pipeline checkpoints requires serialisable full object snapshots (currently `PipelineOrchestrator` verifies and resumes full custom-stage payloads cleanly, while `_stage_schema` refuses stub payloads explicitly with `CHECKPOINT_ERROR`).
- No distributed workers, Redis, Kubernetes, or background daemon scheduler exist yet (intentionally out of scope).
