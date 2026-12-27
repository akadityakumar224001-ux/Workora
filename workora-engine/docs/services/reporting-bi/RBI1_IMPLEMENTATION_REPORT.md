# RBI-1 — Reporting Data Ingestion & Source Management Documentation & Report

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-1 (Implemented & Tested — **STOP before RBI-2**)  
**Runtime Baseline:** Python `3.14.2`, `dependencies = []` (pure stdlib)  
**Aligned With:** `WORKORA-ENGINE-001` v1.0, `WORKORA-RBI-ARCHITECTURE-001.md`, `RBI1_BASELINE_ASSESSMENT.md`

---

## 1. Architecture Summary

```text
Caller (SourceInputSpec[], business_context, dataset/version intent, idempotency_key)
         │
         ▼
ReportingIngestionService (`services/reporting/ingestion.py`)
  ├── Path/symlink/filename/size/quota guards (reuses `core.security`)
  ├── Streaming SHA-256 stage -> LocalStorageBackend `inputs/{job_id}/{file_id}.bin` (0o600)
  │     └── Bounded retry via `processing.retry` (`STORAGE_UNAVAILABLE` only)
  ├── Content-based format detection (`services/reporting/readers.py` + E3 `detector.py`)
  │     ├── CSV / XLSX / XLSM -> E3 `inspect_csv` / `inspect_excel`
  │     ├── JSON -> bounded strict RFC 8259 parser (`NaN`/`Infinity` rejected, iterative depth cap)
  │     ├── JSONL -> true line-by-line streaming validator
  │     └── Parquet (`PAR1`) -> cleanly rejected as `UNSUPPORTED_FORMAT` (deferred)
  ├── WorksheetSelectionPolicy (explicit sheets, regex, hidden/empty, formulas never executed)
  ├── Submission-kind & version classifier (`ReportingSourceRegistry`)
  ├── Immutable `SourceSnapshot` + `ReportingIngestionExecution`
  └── Persisted atomically -> `<workspace>/registry/reporting_sources/` (0o600 JSON;
        auto-backed up by E10 `operations/backup.py`)
```

---

## 2. Source Registry Specification (`services/reporting/registry.py`)

Thread-safe `ReportingSourceRegistry` persisting under `<persist_dir>/registry/reporting_sources/`:
- `sources/<source_id>.json` — `ReportingSourceRecord` (`rsrc_<32hex>`)
- `datasets/<dataset_id>.json` — `LogicalDatasetRecord` (`rds_<32hex>`)
- `snapshots/<snapshot_id>.json` — `SourceSnapshot` (`rsnap_<32hex>`)
- `executions/<execution_id>.json` — `ReportingIngestionExecution` (`exec_<32hex>`)

### Captured Source Metadata
`source_id`, `dataset_id`, `source_name`, `original_filename` (sanitised), `storage_key` (internal only — excluded from `to_public_dict()`), `quarantine_storage_key` (internal only), `detected_format`, `file_size_bytes`, `sha256`, `ingested_at`, `business_context` (`source_system`, `business_description`, `reporting_period`, `dataset_category`, `declared_currency`, `declared_date_field`, `declared_identifier_fields`, `tags`), `batch_id`, `job_id`, `execution_id`, `validation_status`, `processing_status`, `schema_discovery_status` (`NOT_STARTED`), `source_version`, `submission_kind`, `parent_source_id`, `replaces_source_id`, `duplicate_of_source_id`, `worksheet_refs`, `csv_metadata_summary`, `json_metadata`, `validation_issues`, `retention_until`, `has_macros`.

---

## 3. Dataset & Source Version Model

A `LogicalDatasetRecord` groups multiple physical sources (e.g., 20 monthly sales files, regional workbooks, corrected versions). Every submission is classified into one of:

| `SourceSubmissionKind` | Trigger | Behaviour |
|---|---|---|
| `INITIAL` | First accepted file in dataset (or standalone) | `source_version = 1` |
| `DUPLICATE_SUBMISSION` | Identical SHA-256 already registered | No duplicate bytes stored; points `duplicate_of_source_id` to canonical source (or rejects if `fail_on_duplicate_in_dataset=True`) |
| `REPLACEMENT` | `replaces_source_id` or `VersionIntent.REPLACE` | Increments version; prior source marked `SUPERSEDED`, **original bytes preserved** |
| `CORRECTION` | `parent_source_id` or `VersionIntent.CORRECT` | Increments version; linked via `parent_source_id` |
| `NEW_PERIOD` | Distinct `reporting_period.label` in dataset | Increments version; appended to dataset |
| `ADDITIONAL_FILE` | Distinct SHA-256 in same dataset & period | Increments version; appended to dataset |
| `UNRELATED_SAME_FILENAME` | Same filename, different SHA-256, no dataset link | Accepted with warning as a separate source (never assumed identical!) |

Conflicting intents (missing target ID, cross-dataset link, `REPLACE`/`CORRECT` without target) fail cleanly with `CONFLICTING_SOURCE_VERSION`.

---

## 4. Supported File Formats & Explicit Deferrals

| Format | Status | Details |
|---|---|---|
| **CSV** | **Supported** | UTF-8, UTF-8-BOM, `cp1252`, `latin-1`, configurable delimiters, quoted/multiline fields, CRLF/LF; streaming via E3 `csv_reader.py` |
| **XLSX** | **Supported** | Multiple workbooks & sheets, empty sheets, hidden sheets (configurable), formula detection (never executed), XML bomb guards via E3 `excel_reader.py` |
| **XLSM** | **Supported (no macro exec)** | `xl/vbaProject.bin` never read or executed; `has_macros=True` recorded |
| **JSON** | **Supported** | `array_of_objects`, `object_with_records` (`json_records_key`), single `object`, nested structures within `json_max_depth`; RFC 8259 strict (`NaN`/`Infinity` rejected) |
| **JSONL / NDJSON** | **Supported** | True line-by-line streaming validation & chunked reading; blank lines skipped; malformed lines rejected or warned per config |
| **Database file extracts** | **Supported** | CSV/XLSX/JSON/JSONL tagged with `SourceBusinessContext(source_system=...)` |
| **Parquet** | **NOT implemented (deferred)** | Detected via `PAR1` magic bytes and rejected with `UNSUPPORTED_FORMAT` (`pyarrow`/DuckDB absent per ADR-RBI-001/003) |
| **Live DB connectors** | **NOT implemented (deferred)** | Out of scope per RBI-0 §6.2 |

---

## 5. Configuration & Resource Limits (`RbiIngestionConfig`)

| Setting | Default | Purpose |
|---|---|---|
| `allowed_formats` | `("csv","xlsx","xlsm","json","jsonl")` | Rejects `parquet` at config time |
| `limits.max_file_size_bytes` | `256 MiB` | Per-file cap |
| `limits.max_total_input_bytes` | `1 GiB` | Per-batch byte cap |
| `limits.max_file_count` | `100` | Max files per batch |
| `csv_max_rows` / `csv_max_columns` | `2,000,000` / `1,024` | Structural CSV caps |
| `excel_max_worksheets` / `rows` / `cols` | `100` / `1,048,576` / `16,384` | Workbook bounds |
| `json_max_file_bytes` / `depth` / `records` / `cols` | `64 MiB` / `16` (hard max `64`) / `1,000,000` / `1,024` | JSON memory/DoS bounds |
| `jsonl_max_rows` / `jsonl_max_line_bytes` | `2,000,000` / `4 MiB` | Streaming JSONL bounds |
| `allow_partial_batch` | `True` | Good sources proceed as `PARTIALLY_COMPLETED` |
| `quarantine_security_failures` | `True` | Suspicious files copied to `quarantine/` (`0o600`) |
| `retention_days` | `None` | Optional expiry date for `cleanup_expired_sources()` |
| `chunk_size_rows` | `10,000` | Downstream streaming chunk size |

`WorksheetSelectionPolicy`: `include_hidden_sheets=False`, `skip_empty_sheets=True`, optional `include_name_pattern`/`exclude_name_pattern` (128-char regex cap), `fail_on_missing_requested_sheet=True`, `fail_on_empty_requested_sheet=False`.

---

## 6. Validation Statuses & Additive Error Codes

Six distinct `SourceValidationStatus` outcomes: `ACCEPTED`, `ACCEPTED_WITH_WARNINGS`, `REJECTED`, `QUARANTINED`, `DUPLICATE_SUBMISSION`, `PROCESSING_FAILED`.

Additive `ErrorCode` entries added to `core/exceptions.py`:
- `INPUT`: `JSON_PARSE_ERROR`, `JSONL_PARSE_ERROR`, `MISSING_WORKSHEET`, `EMPTY_WORKSHEET`
- `DATA`: `CONFLICTING_SOURCE_VERSION`, `SOURCE_NOT_FOUND`
- `SECURITY`: `SOURCE_INTEGRITY_FAILED`

All existing error codes (`EMPTY_FILE`, `UNSUPPORTED_FORMAT`, `CORRUPTED_FILE`, `INVALID_ENCODING`, `INVALID_FILE_SIGNATURE`, `PATH_TRAVERSAL_DETECTED`, `HASH_MISMATCH`, `DUPLICATE_FILE`, `RESOURCE_LIMIT_EXCEEDED`, `TIMEOUT_ERROR`, `STORAGE_UNAVAILABLE`, `DISK_FULL`, `PERMISSION_DENIED`) are reused directly.

---

## 7. Snapshots, Integrity & Storage Integration

- Every non-cancelled batch with accepted sources emits an immutable `SourceSnapshot` (`manifest_sha256` over sorted public member entries).
- `verify_source_integrity(source_id)` and `verify_snapshot_integrity(snapshot_id)` re-hash stored bytes against recorded SHA-256.
- `open_source_records(source_id, ...)` verifies SHA-256 by default before streaming `SourceRecordChunk` (raises `HASH_MISMATCH` on tampering).
- Storage layout inside `LocalStorageBackend` (`0o700` dirs, `0o600` files, atomic `os.replace`):
  - `inputs/<job_id>/<file_id>.bin`
  - `quarantine/<job_id>/<file_id>.bin`
  - `registry/reporting_sources/{datasets,sources,snapshots,executions}/*.json` (automatically included in E10 `create_metadata_backup()`!)

---

## 8. Security & Privacy Controls
- Path traversal (`..`, NUL bytes, control chars, reserved OS names) and symlinks rejected.
- Internal generated storage filenames only; `to_public_dict()` and `SourceRecordChunk` never expose filesystem paths or internal keys.
- Macros (`xl/vbaProject.bin`), scripts, and Excel formulas are never executed.
- Content-based magic-byte checks catch spoofed extensions (e.g., CSV renamed `.parquet` -> quarantined).
- Business context tags/descriptions are control-char sanitised, length-bounded, and passed through `redact_sensitive_data()` before logging.
- Zero customer data sent to external AI services.
- Retention cleanup (`cleanup_expired_sources()`) deletes expired stored and quarantined bytes while preserving audit records (`SourceProcessingStatus.EXPIRED`).

---

## 9. Real Performance Benchmark Results (Measured)

Executed locally on Python `3.14.2` (synthetic 5-column dataset: `txn_id, period, customer_id, region, amount`, full ingestion + SHA-256 staging + structural validation + registry JSON persistence).

| Format | Rows | File Size (MB) | Duration (s) | Throughput (rows/s) | Peak `tracemalloc` (MB) | Staged (MB) | Status |
|---|---:|---:|---:|---:|---:|---:|---|
| CSV | 10,000 | 0.37 | 0.206 | 48,530 | 0.38 | 0.37 | COMPLETED |
| CSV | 100,000 | 3.71 | 1.692 | 59,112 | 0.38 | 3.71 | COMPLETED |
| CSV | 500,000 | 18.54 | 6.734 | 74,253 | 0.38 | 18.54 | COMPLETED |
| CSV | 1,000,000 | 37.09 | 15.814 | 63,235 | 0.38 | 37.09 | COMPLETED |
| JSONL | 10,000 | 0.96 | 0.259 | 38,636 | 0.38 | 0.96 | COMPLETED |
| JSONL | 100,000 | 9.62 | 2.772 | 36,071 | 0.38 | 9.62 | COMPLETED |
| JSONL | 500,000 | 48.11 | 13.339 | 37,483 | 0.38 | 48.11 | COMPLETED |
| XLSX | 10,000 | 0.24 | 1.253 | 7,980 | 1.29 | 0.24 | COMPLETED |
| XLSX | 100,000 | 2.36 | 12.642 | 7,910 | 8.10 | 2.36 | COMPLETED |

**Honest measurement notes:**
- Memory figures report Python heap peak via `tracemalloc`, **not** total OS process RSS.
- JSONL 1,000,000 rows and XLSX >100,000 rows were not benchmarked in this run.
- CSV and JSONL exhibit constant `0.38 MB` heap across 10k→1M rows (true streaming).
- XLSX peak heap grew linearly (`1.29 MB` → `8.10 MB` from 10k→100k rows) — likely residual parent references inside E3 `ET.iterparse` XML scanning (tracked as a MEDIUM optimisation note for future large-workbook work).

---

## 10. Synthetic Usage Example & Testing Instructions

```python
from datetime import date
from pathlib import Path
from workora_engine.services.reporting import (
    ReportingIngestionService,
    ReportingPeriod,
    SourceBusinessContext,
    SourceInputSpec,
)
from workora_engine.storage.local import LocalStorageBackend

storage = LocalStorageBackend(Path("/tmp/workora_ws"))
svc = ReportingIngestionService(storage)
res = svc.ingest_sources([
    SourceInputSpec(
        path=Path("sales_jan.csv"),
        dataset_name="Monthly Sales",
        business_context=SourceBusinessContext(
            source_system="ERP_EXPORT",
            reporting_period=ReportingPeriod("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
            declared_currency="INR",
        ),
    )
])
for chunk in svc.open_source_records(res.sources[0].source_id, chunk_size=1000):
    ...  # Consume chunk.columns, chunk.row_numbers, chunk.rows in RBI-2
```

Run tests:
```bash
cd /workspaces/Workora/workora-engine
PYTHONPATH=src pytest tests/unit/test_rbi_ingestion.py tests/integration/test_rbi_registry_and_recovery.py -v
PYTHONPATH=src pytest -q
```

---

## 11. Downstream Integration Contracts (`RBI-2`..`RBI-8`)

Downstream stages consume strictly through `ReportingIngestionService` / `ReportingSourceRegistry` using opaque IDs (`SourceId`, `DatasetId`, `SnapshotId`):
- `get_source(source_id)` → `ReportingSourceRecord` (`to_public_dict()` hides storage paths)
- `get_dataset(dataset_id)` → `LogicalDatasetRecord`
- `get_snapshot(snapshot_id)` → `SourceSnapshot`
- `get_version_history(source_id)` → ordered `tuple[ReportingSourceRecord, ...]`
- `verify_source_integrity(source_id)` / `verify_snapshot_integrity(snapshot_id)`
- `open_source_records(source_id, sheet_name=..., chunk_size=..., verify_checksum=True)` → streaming `Iterator[SourceRecordChunk]`

---

## 12. Known Limitations
1. **Parquet not supported** (`pyarrow` / DuckDB absent under `dependencies = []`).
2. **No live database connectors** (file exports only).
3. **No CLI subcommand** yet for RBI-1 (Python API only; CLI planned for later RBI orchestration milestone).
4. **JSON full-document parse** is bounded to `json_max_file_bytes` (`64 MiB`); use JSONL for large datasets.
5. **XLSX heap grows ~80 bytes/row** during E3 XML inspection (`8.10 MB` at 100k rows); very large workbooks should be exported as CSV/JSONL where practical.
6. **File-backed JSON registry** (not SQLite/PostgreSQL yet) — single-process thread-safe (`RLock`), not multi-node concurrent.
7. **Inherited upstream note:** `WORKORA-PRD-001` missing in `/workspaces/Workora/Workora/` (`RBI-R14`); E3 retains 6 pre-existing `bandit` Medium `B314` findings.
