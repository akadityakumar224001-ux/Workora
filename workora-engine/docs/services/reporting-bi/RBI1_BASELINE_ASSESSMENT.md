# RBI-1 — Baseline Implementation Assessment

**Milestone:** RBI-1 — Reporting Data Ingestion & Source Management  
**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Date:** 2026-12-27  
**Baseline Test Result:** `243 passed in 13.58s` (`PYTHONPATH=src pytest -q`, exit 0, zero failures)

---

## 1. Existing Shared-Engine Capabilities Verified on Disk

| Capability | Status | Verified Module | RBI-1 Reuse Strategy |
|---|---|---|---|
| File ingestion (CSV, XLSX, XLSM) | Implemented | `ingestion/service.py` (`ingest_files`) | **Reuse directly** for CSV/XLSX/XLSM |
| Content-based format detection | Implemented (CSV/XLSX/XLSM + PDF/images) | `ingestion/detector.py` (`detect_file_format`) | **Reuse** for CSV/XLSX/XLSM; add dedicated JSON/JSONL content inspection in `services/reporting/readers.py` without altering E3 behavior |
| File validation & header analysis | Implemented | `ingestion/validators.py` (`make_validation`, `analyze_headers`) | **Reuse directly** |
| Streaming SHA-256 hashing | Implemented | `ingestion/hashing.py` (`compute_sha256_file`, `compute_sha256_bytes`) | **Reuse directly** |
| Safe isolated local storage | Implemented | `storage/local.py` (`LocalStorageBackend`, `0o700`/`0o600`, atomic `os.replace`, `stage_input_stream`) | **Reuse directly** (+ quarantine key prefix) |
| Metadata persistence pattern | Implemented | `storage/metadata.py` (`LocalMetadataStore`, atomic JSON) | **Reuse** optional execution metadata; mirror atomic JSON pattern for `ReportingSourceRegistry` under `registry/reporting_sources/` (auto-covered by E10 `operations/backup.py`) |
| CSV encoding/delimiter/chunk reading | Implemented | `ingestion/readers/csv_reader.py` (`inspect_csv`, `iter_csv_chunks`) | **Reuse directly** |
| Multi-sheet Excel inspection & streaming | Implemented | `ingestion/readers/excel_reader.py` (`inspect_excel`, `iter_excel_sheet_rows`) | **Reuse directly** (macros never executed; XML bomb guards enforced) |
| Security helpers | Implemented | `core/security.py` (`sanitize_filename`, `validate_identifier`, `resolve_safe_path`) | **Reuse directly** |
| Structured logging & redaction | Implemented | `core/logging.py` (`LogContext`, `get_logger`, `redact_sensitive_data`) | **Reuse directly** |
| Error taxonomy & retry classifier | Implemented | `core/exceptions.py`, `processing/retry.py` (`classify_error`, `compute_backoff_delay`) | **Extend additively** with 7 RBI-1 `ErrorCode`s; reuse retry logic |
| Job/Execution IDs & statuses | Implemented | `core/models.py`, `core/status.py` (`ServiceCode.REPORTING_BI`) | **Reuse directly** |
| Schema discovery (E4) | Implemented | `schema/` | **Not invoked deeply in RBI-1** (status tracked as `NOT_STARTED` for RBI-2) |
| Artifact registry (E9) | Implemented | `delivery/registry.py` (`ArtifactRegistry`) | Existing E9 design targets delivery artifacts; RBI source registry stays dedicated under `registry/reporting_sources/` while remaining backup-compatible |
| JSON / JSONL ingestion | **Missing** | — | **Build in `services/reporting/readers.py`** |
| Parquet support | **Absent** | — | **Deferred** (`pyarrow` absent under `dependencies = []` per RBI-0 `ADR-RBI-001` & `ADR-RBI-003`) |
| Logical dataset, version chain & snapshot registry | **Missing** | — | **Build in `services/reporting/registry.py`** |

## 2. RBI-0 Alignment & Scope Deviation Notes

1. **Milestone numbering note:** `WORKORA-RBI-ROADMAP-001.md` originally numbered Foundation as `RBI-1` and Source Adapters as `RBI-2`. The approved `RBI-1` prompt combines Foundation contracts + Reporting Data Ingestion & Source Management into `RBI-1` (pushing profiling/prep to `RBI-2`, modelling to `RBI-3`, etc.). This implementation follows the prompt's `RBI-1` scope while strictly preserving every architectural invariant from `WORKORA-RBI-ARCHITECTURE-001.md`, `WORKORA-RBI-TECH-DECISIONS-001.md`, and `WORKORA-RBI-RISK-REGISTER-001.md`.
2. **Zero new runtime dependencies (`ADR-RBI-001`):** Pure Python stdlib (`dependencies = []`) is preserved. Consequently:
   - **Parquet** is cleanly rejected as `UNSUPPORTED_FORMAT` with an explicit diagnostic referencing `pyarrow` / DuckDB deferral (`DEF-007` / `ADR-RBI-003`).
   - **Contracts** use the project's existing frozen-dataclass + explicit validation pattern (not Pydantic, which is absent).
   - **Live database connectors** are excluded per RBI-0 §6.2; database *file exports* (CSV/XLSX/JSON/JSONL) are supported with `source_system` metadata.
3. **E3 non-regression rule:** `ingestion/detector.py` and `ingestion/service.py` are **not modified** so E1–E11 and DEX-1–DEX-11 contracts remain untouched. JSON/JSONL content detection and validation live inside `services/reporting/readers.py`, while CSV/XLSX/XLSM delegate directly to E3.
4. **Backup compatibility without touching `operations/backup.py`:** Persisting `ReportingSourceRegistry` JSON files inside `<workspace>/registry/reporting_sources/` makes them automatically picked up by E10's existing `_collect_metadata_files()`.
5. **Known upstream note:** `WORKORA-PRD-001` remains missing in `/workspaces/Workora/Workora/` as logged in RBI-0 (`RBI-R14`).
