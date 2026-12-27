# RBI-2 — Baseline Implementation Assessment

**Milestone:** RBI-2 — Advanced Data Profiling & Analytical Data Preparation  
**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Date:** 2026-12-27  
**Baseline Test Result:** `252 passed in 18.58s` (`PYTHONPATH=src pytest -q`, exit 0, zero failures, zero warnings); `mypy --strict` clean on 132 source files; `flake8` clean; `bandit` 0 High / 6 pre-existing Medium (E3 `B314`) / 14 pre-existing Low / 0 `#nosec`.

---

## 1. Verified Reusable Modules & Exact Reuse Strategy

| Capability | Existing Module | RBI-2 Strategy |
|---|---|---|
| Verified source ingestion, SHA-256 check, streaming chunks | `services/reporting/{ingestion,registry,models}.py` (`RBI-1`) | **Reuse directly** via `open_source_records()`, `get_source()`, `get_dataset()`, `get_snapshot()`, `verify_source_integrity()` |
| Column normalisation | `schema/normalisation.py` (`normalise_column_name`, `normalise_headers`) | **Reuse directly** |
| Evidence-based type inference (all 12 types) | `schema/type_inference.py` (`infer_column_type`, `is_null_token`, `parse_numeric_decimal`, `parse_currency_value`, `parse_percentage_value`, `parse_comparable_date`) | **Reuse directly** + extend column profiling stats (string lengths, empty vs. whitespace vs. null tokens, decimal precision, percentiles, outliers, rare categories) |
| Schema fingerprinting | `schema/fingerprint.py` (`compute_schema_fingerprint`) | **Reuse directly** |
| Cross-file comparison & rename candidates | `schema/comparison.py` (`compare_schemas`), `schema/mapping.py` (`is_type_compatible`, `token_similarity_score`) | **Reuse directly** + add distribution shift & date/numeric/category drift comparison |
| Safe controlled value standardisation | `services/data_processing/standardisation.py` (`standardise_text`, `standardise_identifier`, `standardise_date`, `standardise_decimal`, `standardise_integer`, `standardise_currency`, `standardise_percentage`, `standardise_boolean`, `standardise_field_value`) | **Reuse directly** — zero duplicate date/Decimal/text parsing logic! |
| Safe CSV export with formula escaping | `services/data_processing/writers.py` (`StreamingCsvWriter`, `sanitize_spreadsheet_cell`) | **Reuse directly** for prepared datasets & CSV summaries |
| Artifact registry & metadata backup | `delivery/registry.py` (`ArtifactRegistry`, `ArtifactRecord`, `ArtifactType`), `storage/local.py` (`LocalStorageBackend`) | **Integrate directly** — register profiling & preparation outputs in `ArtifactRegistry` (`QUALITY_REPORT`, `EXCEPTION_REPORT`, `PROCESSED_DATA`, `AUDIT_REPORT`, `MANIFEST`, `EXECUTION_SUMMARY`) |
| Structured logging & redaction | `core/logging.py` (`LogContext`, `get_logger`, `redact_sensitive_data`) | **Reuse directly** |
| Error taxonomy & retry | `core/exceptions.py`, `processing/retry.py` | **Reuse directly** (check if any new error codes needed; reuse `HASH_MISMATCH`, `SOURCE_NOT_FOUND`, `CONFIGURATION_ERROR`, `RESOURCE_LIMIT_EXCEEDED`, `TIMEOUT_ERROR`, `UNEXPECTED_ERROR`, `STORAGE_UNAVAILABLE`) |
| E7 quality framework | `validation/`, `exceptions/` | **Do NOT duplicate** — RBI-2 emits *profiling observations* (distinct from E7 formal business-rule failures) |

## 2. Gaps Filled by RBI-2
1. **Rich column-level profiling** beyond E4's basic `profiler.py`: distinct actual-empty (`""`) vs. whitespace-only (`"   "`) vs. configured null tokens (`"NULL"`, `"N/A"`, `"None"`), string min/max/avg length, decimal precision distribution, IQR/z-score candidate outliers, percentiles (bounded reservoir or full-scan exact depending on config), rare categories, zero/negative counts, boolean distribution, date range consistency & ambiguous format alerts.
2. **Explicit 4-state measurement tagging**: `FULL_SCAN`, `SAMPLE_BASED`, `ESTIMATED`, `NOT_ASSESSED` (mapping cleanly against E4's 3-state `StatisticMode`).
3. **Deterministic reproducible sampling** (`random.Random(seed)` reservoir sampling or stride/first-N) distinct from full-scan mode.
4. **Distribution & period drift comparison** across multiple sources in the same `LogicalDatasetRecord`.
5. **Actionable, approval-gated recommendation engine** (`SUGGESTED` / `APPROVED` / `REJECTED` / `APPLIED` / `REVIEW_REQUIRED`) — never modifies data automatically.
6. **Controlled analytical data preparation** with immutable original inputs, full transformation history, before/after row counts, checksums, and optional `ArtifactRegistry` publication.
7. **Profiling snapshot versioning & idempotency** keyed by `(source_id, source_sha256, config_fingerprint)`.

## 3. Dependency & Scope Confirmation
- `dependencies = []` remains **pure Python stdlib** (`ADR-RBI-001`). No new runtime dependencies added.
- Original `/workspaces/Workora/Workora/*` docs and E1–E11 / DEX-1–DEX-11 / RBI-1 public interfaces remain unmodified.
- **Strictly excluded (RBI-3+):** fact/dimension modelling, relationship inference, star/snowflake schemas, KPIs, financial calculations, reconciliation engine, templates, report generation, dashboards, UI, live connectors, AI profiling.
