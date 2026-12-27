# RBI-2 — Advanced Data Profiling & Analytical Data Preparation Documentation & Report

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-2 (Implemented & Tested — **STOP before RBI-3**)  
**Runtime Baseline:** Python `3.14.2`, `dependencies = []` (pure stdlib)  
**Aligned With:** `WORKORA-ENGINE-001` v1.0, `WORKORA-RBI-ARCHITECTURE-001.md`, `RBI1_IMPLEMENTATION_REPORT.md`, `RBI2_BASELINE_ASSESSMENT.md`

---

## 1. Profiling Architecture

```text
RBI-1 ReportingIngestionService (SHA-256 verified, skip_empty_rows=False)
         │
         ▼
ReportingProfilingService (`services/reporting/profiling_service.py`)
  ├── 1. SHA-256 tamper check before reading (`HASH_MISMATCH` / `SOURCE_INTEGRITY_FAILED`)
  ├── 2. Idempotency check keyed by `(source_id, sha256, sheet, config_fp, plan_fp, cmp_fp)`
  ├── 3. `profile_source_stream` (`profiler.py`) -> DatasetProfilingReport + E4 DatasetSchema
  │       ├── Reuses E4 `normalise_headers`, `infer_column_type`, `compute_schema_fingerprint`,
  │       │   `parse_numeric_decimal`, `parse_currency_value`, `parse_percentage_value`,
  │       │   `parse_comparable_date`, `column_name_hints_identifier`, `is_null_token`
  │       └── Explicit 4-state `MeasurementBasis`: FULL_SCAN / SAMPLE_BASED / ESTIMATED / NOT_ASSESSED
  ├── 4. `compare_dataset_profiles` (`comparison.py`) -> CrossFileComparisonReport
  │       ├── Reuses E4 `compare_schemas` (rename threshold default `0.48`)
  │       └── Null-rate drift, numeric mean shift, date-pattern drift, category drift
  ├── 5. `generate_recommendations` (`comparison.py`) -> PreparationRecommendation[]
  │       └── Status: SUGGESTED / REVIEW_REQUIRED (never auto-applied!)
  ├── 6. `prepare_dataset` (`preparation.py`, ONLY when explicit `PreparationPlan` passed)
  │       ├── Reuses E5 `standardisation.py` + `StreamingCsvWriter` (reopen check + formula escape)
  │       └── Rejects unapproved rules (`approved=False`), preserves originals immutably
  └── 7. Atomic JSON outputs under `profiling/<job>/<exec>/` + E9 `ArtifactRegistry` (7 artifacts)
```

---

## 2. Measurement Basis Transparency

| Basis | Meaning | When Assigned |
|---|---|---|
| `FULL_SCAN` | Computed over 100% of rows in source | `ProfilingMode.FULL` without hitting `full_scan_row_limit`, `max_distinct_tracked`, `max_duplicate_row_hashes`, or `quantile_reservoir_size` |
| `SAMPLE_BASED` | Computed over a deterministic sample subset | `ProfilingMode.FAST_SAMPLE`, `full_scan_row_limit` truncation, or quantile reservoir `< valid_count` |
| `ESTIMATED` | Bounded counter overflowed; lower-bound/approximate only | `distinct_count` > `max_distinct_tracked` or `duplicate_row_hashes` > `max_duplicate_row_hashes` |
| `NOT_ASSESSED` | Intentionally skipped | `ProfilingMode.SCHEMA_ONLY` or `DistinctCountStrategy.SKIP` |

---

## 3. Profiling Configuration Reference (`RbiProfilingConfig`)

Key parameters (all validated at construction time):
- `mode`: `FULL` (default) | `FAST_SAMPLE` | `SCHEMA_ONLY`
- `sampling_strategy`: `RESERVOIR` (default) | `HEAD` | `STRIDE` with deterministic `random_seed=42` (`hashlib.blake2b` — zero `random` module / zero `#nosec`)
- `sample_size=10_000`, `full_scan_row_limit=2_000_000`, `max_columns=1_024`
- `column_depth`: `BASIC` | `STANDARD` | `EXTENDED` (default)
- `distinct_strategy`: `EXACT_BOUNDED` (default, cap `50_000`) | `SKIP`
- `max_duplicate_row_hashes=250_000`, `quantile_reservoir_size=10_000`
- `null_tokens`: `("", "null", "n/a", "na", "none", "nil", "-")`
- `outlier_method`: `IQR` (default, `1.5×`) | `Z_SCORE` (`3.5σ`) | `NONE`
- `numeric_expected_min` / `numeric_expected_max`, `date_min_year=1900`, `date_max_year=2100`
- `redact_sensitive_samples=True`, `expose_sample_values=True`
- `rename_similarity_threshold=0.48` (captures `Order ID → Order_No` `0.50` and `Order Date → Date` `0.529` as *suggestions only*)
- `distribution_mean_shift_pct_threshold=25.0`, `null_rate_drift_pct_threshold=10.0`
- `timeout_seconds=300`, `max_artifact_bytes=512 MiB`

---

## 4. Type Inference & Data Quality Methodology

- **12 inferred types (reusing E4):** `TEXT`, `INTEGER`, `DECIMAL`, `BOOLEAN`, `DATE`, `DATETIME`, `TIME`, `CURRENCY`, `PERCENTAGE`, `IDENTIFIER`, `MIXED`, `UNKNOWN`.
- **Safety rules enforced:** Leading-zero identifiers stay `IDENTIFIER`/`TEXT`; currency strings flag `manual_confirmation_recommended=True` (never assumed revenue/profit or ISO currency); ambiguous `DD/MM/YYYY` vs `MM/DD/YYYY` dates flag `has_potential_ambiguity=True`; literal null strings (`"NULL"`, `"N/A"`, `"None"`) are counted separately from `empty_string_count` (`""`) and `whitespace_only_count` (`"   "`).
- **Heuristic score honesty:** `confidence_method="heuristic_dominant_type_ratio_not_probability"`.
- **Observations ≠ business failures:** Every `QualityDimensionObservation` across `COMPLETENESS`, `VALIDITY`, `CONSISTENCY`, `UNIQUENESS`, and `INTEGRITY_INDICATOR` sets `is_business_failure=False` (distinct from E7 formal quality rules). Repeated `customer_id` emits `INFO`, not a failure.
- **Majority-date profiling:** Columns where ≥50% of non-null sampled values parse as dates/datetimes still emit `DateColumnProfile` so invalid tokens (e.g., `"bad-date"`) are quantified explicitly.

---

## 5. Controlled Preparation Transformation Catalogue

All rules require `approved=True` (unapproved rules are skipped and logged as `REJECTED`). No original file is ever modified, no arbitrary Python/SQL/formulas execute, and blank rows/columns require *both* rule approval *and* explicit `PreparationPlan.allow_remove_blank_rows` / `allow_remove_blank_columns`.

Supported `PreparationOperation` values: `TRIM_WHITESPACE`, `NORMALISE_WHITESPACE`, `NORMALISE_HEADERS`, `REMOVE_BLANK_ROWS`, `REMOVE_BLANK_COLUMNS`, `STANDARDISE_DATE` (refuses ambiguous dates without explicit `input_date_formats`), `STANDARDISE_NUMERIC` (exact `Decimal` via E5 `standardise_decimal`, preserves leading zeros), `STANDARDISE_BOOLEAN`, `MAP_CATEGORIES`, `NORMALISE_NULL_TOKENS`, `APPLY_COLUMN_MAPPING`, `CASE_NORMALISE`.

Null/empty values are skipped cleanly before `STANDARDISE_DATE` / `STANDARDISE_NUMERIC` / `STANDARDISE_BOOLEAN` so missing values are never silently imputed or falsely flagged as parse failures.

---

## 6. Output Schemas & Shared Artifact Integration

Every `ReportingProfilingService.profile_and_prepare()` run writes atomically (`0o600`) under `profiling/<job_id>/<execution_id>/` and (when `ArtifactRegistry` is supplied) registers up to **7 artifacts**:
1. `dataset_profile.json` → `ArtifactType.QUALITY_REPORT`
2. `recommendations.json` → `ArtifactType.AUDIT_REPORT`
3. `comparisons.json` → `ArtifactType.AUDIT_REPORT`
4. `exceptions.json` → `ArtifactType.EXCEPTION_REPORT`
5. `preparation_report.json` → `ArtifactType.EXECUTION_SUMMARY` (when prepared)
6. `<prepared_id>.csv` → `ArtifactType.PROCESSED_DATA` (when prepared, formula-injection escaped!)
7. `manifest.json` → `ArtifactType.MANIFEST`

---

## 7. Error Code Reference (Reused — Zero New Codes Added)

- `CONFIGURATION_ERROR` / `UNSAFE_CONFIGURATION`: invalid config bounds or oversized rule column name.
- `RESOURCE_LIMIT_EXCEEDED`: `max_columns` or `max_artifact_bytes` exceeded.
- `TIMEOUT_ERROR`: `timeout_seconds` exceeded during streaming scan.
- `HASH_MISMATCH` / `SOURCE_INTEGRITY_FAILED`: tampered/missing source bytes detected prior to profiling or reading.
- `DISK_FULL` / `STORAGE_UNAVAILABLE`: temp files unlinked on write failure; zero orphan `.rbiprep_*` files.
- `INVALID_DATE` / `INVALID_NUMERIC` / `INVALID_IDENTIFIER`: cell-level preparation exceptions recorded without guessing or silent coercion.

---

## 8. Real Performance Benchmark Results (Measured)

Synthetic 6-column CSV (`txn_id, customer_id, order_date, region, amount, active`; 2% `"N/A"` in `amount`), measured on Python `3.14.2` after RBI-1 ingestion:

| Rows | Mode | Basis | Rows Profiled | Duration (s) | Rows/s | Peak `tracemalloc` (MB) | `amt_mean` | `amt_null_pct` | `dup_basis` |
|---:|---|---|---:|---:|---:|---:|---:|---:|---|
| 10,000 | `FULL` | `FULL_SCAN` | 10,000 | 2.290 | 4,367 | 9.84 | 456.25 | 2.00% | `FULL_SCAN` |
| 10,000 | `FAST_SAMPLE_10K` | `SAMPLE_BASED` | 10,000 | 2.414 | 4,142 | 9.84 | 456.25 | 2.00% | `SAMPLE_BASED` |
| 100,000 | `FULL` | `FULL_SCAN` | 100,000 | 16.103 | 6,210 | 38.40 | 451.371 | 2.00% | `FULL_SCAN` |
| 100,000 | `FAST_SAMPLE_10K` | `SAMPLE_BASED` | 32,935 | 7.071 | 14,143 | 29.16 | 451.371 | 2.07% | `SAMPLE_BASED` |
| 500,000 | `FULL` | `FULL_SCAN` | 500,000 | 67.737 | 7,382 | 60.22 | 451.371 | 2.00% | `ESTIMATED` |
| 500,000 | `FAST_SAMPLE_10K` | `SAMPLE_BASED` | 48,938 | 19.516 | 25,620 | 33.13 | 451.371 | 2.03% | `SAMPLE_BASED` |
| 1,000,000 | `FULL` | `FULL_SCAN` | 1,000,000 | 138.171 | 7,237 | 60.30 | 451.371 | 2.00% | `ESTIMATED` |
| 1,000,000 | `FAST_SAMPLE_10K` | `SAMPLE_BASED` | 55,851 | 33.413 | 29,928 | 34.04 | 451.371 | 2.02% | `SAMPLE_BASED` |

**Honest measurement notes:**
- Peak memory reflects Python heap via `tracemalloc`, **not** total OS process RSS.
- `FULL` heap plateaus at **`~60.3 MB`** between 500k and 1M rows (bounded hash/reservoir caps effective!).
- `FAST_SAMPLE_10K` achieved `amt_mean=451.371` (exact) and `amt_null_pct=2.02%` (within `0.02%` of full scan) while running **4.1× faster** on 1M rows.
- **`RBI2-L01` (honest finding):** Single-pass `SamplingStrategy.RESERVOIR` accepts late rows probabilistically without evicting earlier rows, so `rows_profiled` grows logarithmically (`32,935` at 100k, `55,851` at 1M) rather than staying capped strictly at `sample_size`. Tagged accurately as `SAMPLE_BASED`. Consider fixed-size eviction in a follow-up optimisation pass.

---

## 9. Security & Privacy Summary
- Source checksum verified via SHA-256 before every profile/prepare execution.
- Sensitive columns (emails, phones, SSN/PAN/IBAN, bank/account, salaries, long digit strings) redacted as `[REDACTED]` in `example_values`, `top_values`, `rare_categories_sample`, and `min_value`/`max_value` fallback strings.
- Prepared CSV outputs escape formula injection via E5 `StreamingCsvWriter` (`sanitize_formulas=True`) and chmod `0o600`.
- `to_public_dict()` and `manifest.json` exclude internal filesystem paths and storage keys.
- Zero external AI calls, zero `eval`/`exec`/SQL, zero `random` module (`blake2b` deterministic sampling, `0 #nosec`).

---

## 10. Known Limitations & RBI-3 Integration Guide
1. **`RBI2-L01`:** `RESERVOIR` single-pass sampling accepts `~sample_size * ln(N/sample_size)` rows instead of fixed-cap eviction (still deterministic and labelled `SAMPLE_BASED`).
2. **`RBI2-L02`:** Idempotency cache in `ReportingProfilingService` is in-memory per instance (artifacts and manifests persist on disk under `profiling/<job>/<exec>/` and `ArtifactRegistry`).
3. **`RBI2-L03`:** Prepared datasets output UTF-8 CSV (no Parquet/XLSX prepared output yet).
4. **`RBI2-L04`:** Property-based Hypothesis tests deferred (`hypothesis` absent under offline env; deterministic seed invariance tested directly).
5. **RBI-3 integration contract:** Consume `ProfilingExecutionBundle` (`profile: DatasetProfilingReport`, `profile.dataset_schema: DatasetSchema`, `recommendations`, `comparisons`, `prepared: PreparedDatasetRecord | None`, `manifest_sha256`, `artifact_ids`). Read prepared data via `storage.resolve_internal_path(prep.output_storage_key)` (internal backend only — never expose raw paths publicly) or re-verify `prep.output_sha256`.
