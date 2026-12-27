# RBI-5 — Implementation Report

**Milestone:** RBI-5 — Business Calculations & Analytical Processing Engine  
**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Status:** `READY FOR RBI-6 INTEGRATION`  
**Date:** 2026-12-27  
**Python / Dependencies:** Python `3.14.2`, pure stdlib (`dependencies = []`, zero new runtime dependencies)

---

## 1. Architecture & Module Overview

`RBI-5` implements the deterministic, exact-`Decimal` analytical computation layer that executes approved `RBI-4` metric definitions over validated `RBI-3` analytical models and `RBI-1`/`RBI-2` datasets. It is strictly decoupled from report templates, dashboards, PDF generation, and UI.

| Module | Responsibility |
| --- | --- |
| [calc_models.py](file:///workspaces/Workora/workora-engine/src/workora_engine/services/reporting/calc_models.py) | Strong IDs (`rcalc_`, `rplan_`, `rres_`), enums (`CalculationResultStatus`, `ValueStatus`, `TimeBucketGranularity`), immutable request/plan/cell/comparison/lineage/result models with canonical fingerprinting. |
| [calc_planner.py](file:///workspaces/Workora/workora-engine/src/workora_engine/services/reporting/calc_planner.py) | `build_calculation_plan()` — enforces `APPROVED` status, exact version match, transitive approved dependency resolution, cycle detection, `AnalyticalModelVersion` integrity & unapproved/unsafe M:N join blocking, FX source checks, column projection, topological execution ordering, and deterministic `plan_fingerprint`. |
| [calc_evaluator.py](file:///workspaces/Workora/workora-engine/src/workora_engine/services/reporting/calc_evaluator.py) | Pure exact-`Decimal` AST evaluator (`eval`/`exec`/`compile`/SQL-free), declarative `MetricFilterGroup` predicate pushdown, `apply_currency_policy()` (refuses silent multi-currency blending, supports explicit `fx_rates`), and `round_for_presentation()`. |
| [time_and_analytics.py](file:///workspaces/Workora/workora-engine/src/workora_engine/services/reporting/time_and_analytics.py) | `bucket_date_key()`, timezone-aware `filter_rows_by_period()`, `compute_period_comparison()`, `compute_variance_against_target()`, `compute_running_total()`, `compute_moving_average()`, `compute_share_of_total()`, and `compute_ranking_top_n()`. |
| [calc_service.py](file:///workspaces/Workora/workora-engine/src/workora_engine/services/reporting/calc_service.py) | `ReportingCalculationService` (`execute()`, `execute_many()`) — cancellation check, planning, deterministic version-aware cache, currency/FX enforcement, period filtering, overall control total, bounded multi-dimensional grouping, independent exhaustive grouped-sum reconciliation, honest status assignment, atomic `0o600` JSON persistence, and optional E9 `ArtifactRegistry` registration. |
| [__init__.py](file:///workspaces/Workora/workora-engine/src/workora_engine/services/reporting/__init__.py) | Public exports for all `RBI-1` through `RBI-5` symbols. |

---

## 2. Calculation Planner & Pre-Execution Safety Gates

Before touching input data, `build_calculation_plan()` enforces:

1. **Approval & Version Lock:** Only `MetricStatus.APPROVED` definitions may execute; requested `metric_version` must match the registered version exactly (no silent substitution).
2. **Transitive Dependencies & Cycle Detection:** Walks all referenced `MetricDependencyRef` entries within tenant/global visibility, enforces `APPROVED` status on every dependency, checks for missing dependencies (`SOURCE_NOT_FOUND`), and runs `detect_metric_cycles()` (`METRIC_CYCLE_DETECTED`).
3. **Analytical Model Integrity (when provided):** Verifies `model_version`, requires `ModelStatus.APPROVED`, blocks models with unresolved blocking issues (`MODEL_VALIDATION_FAILED`), rejects active unapproved relationships (`UNRESOLVED_RELATIONSHIP`), and blocks unsafe `MANY_TO_MANY` joins unless `allow_many_to_many_bridge` is explicitly enabled (`JOIN_FANOUT_DETECTED`).
4. **Definition & FX Validation:** Runs `validate_metric_definition()` before execution; requires explicit `reporting_currency` and non-empty `fx_rates` when `mode == CONVERT_VIA_FX_SOURCE` (`FX_RATE_MISSING`).
5. **Column Projection & Topological Plan:** Collects referenced fields/datasets/date/currency columns, computes deterministic dependencies-first execution order, flags partial/incomplete periods, and emits a SHA-256 `plan_fingerprint`.

---

## 3. Supported Operations & Execution Semantics

### A. Pure Exact-Decimal AST Evaluator
Evaluates validated `RBI-4` `FormulaNode` ASTs inside `decimal.localcontext(prec=metric_def.precision.intermediate_precision)` with **zero** binary floating-point math, `eval()`, `exec()`, `compile()`, or customer SQL:
- **Aggregations:** `SUM`, `COUNT`, `COUNT_DISTINCT`, `MIN`, `MAX`, `AVG`
- **Operators:** Unary `-` / `NOT`; binary `+`, `-`, `*`, `/`, `%`, `==`, `!=`, `>`, `<`, `>=`, `<=`, `AND`, `OR`
- **Functions:** `IF`, `CASE`, `COALESCE`, `NULLIF`
- **Derived Metrics:** `MetricRefNode` resolved strictly from topologically pre-computed dependency values

### B. Null, Invalid Value & Zero-Denominator Rules
- **Null Handling (`NullHandlingPolicy`):** Enforced consistently inside numeric aggregations and binary ops (fixed during `RBI-5` verification so `raw is None` values no longer bypass policy checks or null counting):
  - `EXCLUDE`: skips missing/null-token values and increments `null_count`.
  - `TREAT_AS_ZERO`: substitutes `Decimal(0)` and increments `null_count`.
  - `PROPAGATE_NULL`: returns `None` (`ValueStatus.NULL_MISSING`) as soon as a missing/null-token value is encountered.
  - `ERROR`: raises `DataError(ErrorCode.MISSING_MANDATORY_FIELD)`.
- **Invalid Tokens:** Non-numeric strings increment `invalid_count` and return `None` (`ValueStatus.INVALID_VALUE` when invalid values occur without nulls).
- **Zero Denominator (`ZeroDenominatorPolicy`):** `PROPAGATE_NULL` (`ValueStatus.UNDEFINED_ZERO_DENOM`), `TREAT_AS_ZERO` (`Decimal(0)` with warning), `REVIEW_REQUIRED` (`None` with warning), or `ERROR` (`DataError(ErrorCode.METRIC_ZERO_DENOMINATOR)`).

### C. Currency, FX & Presentation Rounding
- `UNITLESS`: no currency attached.
- `SINGLE_CURRENCY_ASSERTED`: rejects rows with any unexpected or mixed currency (`CURRENCY_MISMATCH`).
- `SOURCE_CURRENCY` / `PER_CURRENCY_GROUP`: refuses to silently combine multiple currencies (`CURRENCY_MISMATCH`).
- `CONVERT_VIA_FX_SOURCE`: converts declared `MEASURE` fields via exact `Decimal` multiplication against explicitly supplied `fx_rates[(src, target)]`; missing pairs fail cleanly with `FX_RATE_MISSING`.
- **Rounding:** Presentation formatting happens strictly at output time via `round_for_presentation()` using `RoundingMode` (`HALF_UP`, `HALF_EVEN`, `DOWN`, `UP`, `NONE`).

### D. Time-Based Analysis, Comparisons & Analytics Helpers
- `bucket_date_key()`: `DAY`, `WEEK` (ISO), `MONTH`, `QUARTER`, `YEAR`, `FISCAL_YEAR` (configurable `fiscal_year_start_month`).
- `filter_rows_by_period()`: inclusive `[start_date, end_date]` filtering using `RBI-3`'s timezone-aware `resolve_reporting_date()`.
- `compute_period_comparison()` & `compute_variance_against_target()`: guards against missing current period (`NULL_MISSING`), missing baseline (`MISSING_PERIOD`), zero baseline (`UNDEFINED_ZERO_DENOM`), baseline sign flip (`SIGN_CHANGE_BASE`), and partial periods (`PARTIAL_PERIOD`).
- Helpers: `compute_running_total()`, `compute_moving_average()` (returns `None` until a full window is available), `compute_share_of_total()` (`None` if total is zero), `compute_ranking_top_n()`.

---

## 4. Result Schemas, Reconciliation, Caching & Lineage

- **Exhaustive Grouped Reconciliation:** When `dimensions` are requested and `aggregation_method` is `SUM` or `COUNT`, the service compares `sum(cell.raw_value)` against the independently evaluated ungrouped control total using `reconciliation_tolerance` (`Decimal("0.0001")` default). Any mismatch appends an exception and forces `CalculationResultStatus.REVIEW_REQUIRED`.
- **Bounded Execution:** Enforces `max_groups` (`50,000` default) and `max_output_cells` (`100,000` default) via `RESOURCE_LIMIT_EXCEEDED`, plus cooperative `timeout_seconds` (`TIMEOUT_ERROR`) and pre-execution `cancel_check` (`CANCELLED`).
- **Deterministic Version-Aware Cache:** Keyed by `canonical_sha256` over `source_versions`, `model_id`, `model_version`, `metric_id`, `metric_version`, `plan_fingerprint`, `config_fingerprint`, `dimensions`, `reporting_period`, `comparison_period`, `extra_filters`, and `rows_len`. Only activates when `source_versions` are explicitly provided, so changing a source version or SHA-256 invalidates the cache immediately.
- **Complete Lineage (`CalculationLineage`):** Captures `source_versions` (`source_id`, `version`, `sha256`), `model_id`, `model_version`, `metric_id`, `metric_version`, `formula_version`, `plan_fingerprint`, `config_fingerprint`, `timezone_name`, `reporting_currency`, and `engine_version` (`"rbi5-1.0.0"`).
- **Persistence & Shared Artifact Registry:** When `storage` is configured, writes immutable JSON atomically (`NamedTemporaryFile` + `fsync` + `0o600` + `os.replace`) under `calculations/<job_id>/<execution_id>/<result_id>.json`. When `artifact_registry` is configured, registers an `ArtifactRecord` (`ArtifactType.PROCESSED_DATA`, `source_stage="rbi_business_calculations"`, `PublicationStatus.STAGED`, SHA-256 checksum, lineage ref).

---

## 5. Error Codes

`RBI-5` introduces **zero new `ErrorCode` values**. All failures reuse the existing validated taxonomy:
- `DataError`: `METRIC_FORMULA_INVALID`, `METRIC_CYCLE_DETECTED`, `METRIC_ZERO_DENOMINATOR`, `SOURCE_NOT_FOUND`, `MODEL_VALIDATION_FAILED`, `UNRESOLVED_RELATIONSHIP`, `JOIN_FANOUT_DETECTED`, `FX_RATE_MISSING`, `CURRENCY_MISMATCH`, `MISSING_MANDATORY_FIELD`
- `ProcessingError`: `CONFIGURATION_ERROR`, `RESOURCE_LIMIT_EXCEEDED`, `TIMEOUT_ERROR`
- `InfrastructureError`: `STORAGE_UNAVAILABLE`, `DISK_FULL`

---

## 6. Verification Results

### Automated Tests & Static Analysis
| Check | Command | Result |
| --- | --- | --- |
| Full test suite | `PYTHONPATH=src pytest -q` | **`283 passed in 44.68s`** (0 failed; +4 new RBI-5 unit/integration tests over RBI-4 baseline of `279`) |
| Type checking | `mypy --config-file pyproject.toml` | **`Success: no issues found in 153 source files`** (`strict = true`) |
| Linting | `flake8 --max-line-length=100 src tests` | **Exit `0` (0 findings)** |
| Security scan | `bandit -r src -q -f csv` | **`0 HIGH` / `6 MEDIUM` (pre-existing E3 `B314`) / `14 LOW` (pre-existing)** |
| Suppression audit | `grep -rn "nosec" src/` | **`0 nosec`** |
| Original docs integrity | `sha256sum /workspaces/Workora/Workora/*` | **All 6 files unchanged** (exact prior SHA-256s preserved) |

### Defects Found & Fixed During RBI-5 Verification
1. **`calc_evaluator.py` (`_eval_agg`):** Rows evaluating to `None` previously bypassed `_to_decimal()`, causing `TREAT_AS_ZERO`, `PROPAGATE_NULL`, `ERROR`, and `null_count` tracking to be skipped during numeric aggregations. Fixed and covered by explicit unit assertions for all four policies.
2. **`calc_evaluator.py` & `time_and_analytics.py` (`mypy --strict`):** Removed 3 unreachable fallback return statements after exhaustive `StrEnum` checks.
3. **`test_rbi_calculation_service.py`:** Updated `ArtifactRegistry` count assertion from `1` to `2` to accurately reflect both the initial calculation and the cache-invalidated rerun under the same `job_id`.
4. **Formatting:** Wrapped `E501` lines and removed `E203` slice spacing in `time_and_analytics.py`, `calc_evaluator.py`, `test_rbi_calculations.py`, and `test_rbi_calculation_service.py`.

---

## 7. Real Performance Benchmarks

Measured via [bench_rbi5.py](file:///home/codespace/.gemini/antigravity/brain/181467dd-ef3a-4f48-aee2-db3448d342b2/scratch/bench_rbi5.py) executing `ReportingCalculationService.execute()` with exact `Decimal` `SUM(amt)` grouped across 4 regions (`North`, `South`, `East`, `West`) plus exhaustive grouped-sum reconciliation.

| Rows | Duration (s) | Throughput (rows/s) | Groups | Reconciled | Overall Value | Peak Python Heap (`tracemalloc`, MB) |
| ---: | ---: | ---: | ---: | :---: | ---: | ---: |
| 10,000 | `0.241` | `41,508` | 4 | `true` | `507500.00` | `3.07` |
| 100,000 | `2.765` | `36,161` | 4 | `true` | `5075000.00` | `30.52` |
| 500,000 | `12.076` | `41,405` | 4 | `true` | `25375000.00` | `152.91` |
| 1,000,000 | `66.172` | `15,112` | 4 | `true` | `50750000.00` | `306.03` |

> [!NOTE]
> `tracemalloc` measures Python heap allocated inside `svc.execute()` (excluding the pre-materialised input `rows` list and total OS RSS). Throughput remains ~36k–41k rows/s up to 500k rows and drops to ~15.1k rows/s at 1M rows because grouped execution currently materialises per-group row lists (`grouped: dict[tuple[str, ...], list[...]]`) in memory and invokes `_eval_node` per row.

---

## 8. Security Review

- Zero dynamic code execution (`eval`, `exec`, `compile`, `importlib`, subprocess, or raw SQL).
- Strict `resolve_safe_path()` confinement + `0o700` dir / `0o600` atomic file persistence.
- Tenant/global visibility enforced during metric & dependency resolution.
- Zero secrets or raw row values written to logs (structured `LogContext` logs counts/statuses/IDs only).
- Zero `#nosec` suppressions; zero new Bandit findings.

---

## 9. Known Limitations & Operational Envelope

1. **In-memory grouping materialisation:** Above ~500k rows, peak Python heap scales linearly (~306 MB at 1M rows inside `execute()`, plus caller row list). Chunked streaming aggregation or optional DuckDB/Polars execution backend should be evaluated before multi-million-row production workloads.
2. **In-process cache:** `ReportingCalculationService._cache` is process-local (not persisted across restarts) and currently checks `rows_len` rather than hashing raw in-memory rows when callers omit `source_versions`. Callers in production must always supply `source_versions` (SHA-256).
3. **Cross-dataset join orchestration:** `build_calculation_plan()` validates `AnalyticalModelVersion` approval, integrity, and join cardinality, but `ReportingCalculationService.execute()` currently expects pre-joined/aligned `rows` from the caller (`RBI-3`'s `execute_safe_join()` performs joins upstream).
4. **Pure-stdlib environment:** `pandas`, `polars`, `duckdb`, `pyarrow`, `openpyxl`, `pydantic`, and OCR binaries remain absent offline (`dependencies = []`).
5. **Anomaly carried forward from source docs:** `WORKORA-PRD-001` does not exist in `/workspaces/Workora/Workora/`; `Workora - Product Idea.txt` has identical SHA-256 (`1bbbe883...`) to `WORKORA-OPS-001`.

---

## 10. RBI-6 Integration Guide

`RBI-6 — Data Reconciliation, Quality Assurance & Analytical Verification` can consume `RBI-5` directly through:
- `ReportingCalculationService.execute()` / `execute_many()` → returns immutable `CalculationResult` containing:
  - `overall_value`, `overall_formatted`, `currency`, `precision_scale`
  - `cells: tuple[CalculatedValueCell, ...]` with per-group `source_row_count`, `excluded_row_count`, `invalid_value_count`, `null_value_count`, and `ValueStatus`
  - `reconciliation_passed` & `reconciliation_note` for automated control-total checks
  - `comparison: PeriodComparisonResult | None`
  - `warnings`, `exceptions`, and `status` (`COMPLETED`, `COMPLETED_WITH_WARNINGS`, `REVIEW_REQUIRED`, `CANCELLED`)
  - Full `CalculationLineage` (metric/model/source versions, plan & config fingerprints, FX/TZ context)
- Persisted JSON artifacts registered in E9 `ArtifactRegistry` under `source_stage="rbi_business_calculations"` (`PublicationStatus.STAGED`, SHA-256 verified) ready for `RBI-6` verification before publication.
