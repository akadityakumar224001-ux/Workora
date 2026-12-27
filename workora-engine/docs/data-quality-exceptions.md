# Data Quality Assessment & Exception Reporting (Milestone E7)

`workora_engine.validation` and `workora_engine.exceptions` provide the shared, non-destructive Data Quality Assessment and Exception Reporting Engine for Workora.

> **Status:** Implemented with zero external runtime dependencies (stdlib only).  
> **Not production-ready.** Checkpointing/SQLite/retry orchestration (E9), Parquet/Polars output, streaming multi-million-row assessment, and malware scanning remain pending.

## 1. Architecture & Cross-Module Integration

E7 keeps runtime Python errors (`workora_engine.core.exceptions.*Error`) separate from record-level business exceptions (`workora_engine.exceptions`). To preserve acyclic imports:

- `exceptions/models.py`, `exceptions/manager.py` depend only on `core/*`.
- `validation/*` consumes `exceptions/{models,manager}.py`, `ingestion/models.py`, `schema/models.py`, and `services/data_processing/{models,dedup_models}.py`.
- `exceptions/reports.py` handles atomic publication separately from `exceptions/__init__.py`.

E7 reuses upstream outputs without duplicating their logic:

| Upstream Module | Consumed Input | E7 Mapping |
|---|---|---|
| E3 Ingestion | `IngestionResult.validation_results` | `VALIDITY` / `FORMAT_ERROR` (or `INTEGRITY` pass for `INFO`) |
| E4 Schema & Mapping | `MappingReport`, `SchemaDriftReport` | `CONSISTENCY` / `SCHEMA_MISMATCH` (`BREAKING` drift → `CRITICAL`) |
| E5 Consolidation | `ConsolidationResult` | `INTEGRITY` (`reconciliation_ok` mismatch → `CRITICAL` `OUTPUT_VALIDATION_FAILURE`) |
| E6 Deduplication | `DeduplicationResult` | `UNIQUENESS` (`LEGITIMATE_REPEAT` passes; `CONFLICTING_DUPLICATE` → `ERROR` `CONFLICTING_RECORDS`; other dupes → `WARNING` `DUPLICATE_FILE`) |
| E6 Reconciliation | `ReconciliationResult` | `ACCURACY_INDICATOR` (`EXACT_MATCH` / `MATCHED_WITH_VARIANCE` pass; unmatched/partial/conflict → `RECONCILIATION_FAILURE`, currency evidence → `CURRENCY_MISMATCH`) |

Note: `valid_records + invalid_records + review_required_records == total_records_assessed` is enforced over the records supplied in `assess_data_quality(records, ...)`.

## 2. Quality Dimensions

1. `COMPLETENESS` (default weight `0.25`) — missing/null/empty mandatory and conditionally required fields.
2. `VALIDITY` (default weight `0.25`) — data types, ISO dates, numeric bounds, formats, E3 file validations.
3. `CONSISTENCY` (default weight `0.15`) — allowed values, cross-field rules, E4 mapping/drift issues.
4. `UNIQUENESS` (default weight `0.15`) — `UNIQUE` rule checks and E6 duplicate classifications.
5. `ACCURACY_INDICATOR` (default weight `0.10`) — custom business checks and E6 reconciliation outcomes (format/rule checks alone never claim real-world accuracy).
6. `INTEGRITY` (default weight `0.10`) — referential integrity rules and E5/E6 record-count reconciliation.

## 3. Scoring Methodology

Implemented in `workora_engine.validation.scoring.compute_quality_scorecard`:

- **Dimension score:** `score_d = (passed_checks / assessed_checks) * 100.0` when `assessed_checks >= min_coverage_checks`; otherwise `score_d = None` (excluded from overall score, never treated as `100%`).
- **Overall score:** re-normalised weighted average strictly over dimensions with sufficient coverage and `weight > 0`:
  `overall_score = sum(score_d * weight_d) / sum(weight_d)`
- **Status guards (evaluated in order):**
  1. Any `CRITICAL` exception → `FAIL` (even if `overall_score > 95%`).
  2. `overall_score is None` (zero sufficiently covered checks) → `REVIEW_REQUIRED`.
  3. Any `ERROR` exception or `overall_score < warning_score_threshold` → `REVIEW_REQUIRED`.
  4. Any `WARNING` exception, `overall_score < pass_score_threshold`, or any insufficient-coverage dimension → `PASS_WITH_WARNINGS`.
  5. Otherwise → `PASS`.

### Worked Example

- `COMPLETENESS`: `9/10` passed (`90.0`), configured weight `0.4`.
- `VALIDITY`: `10/10` passed (`100.0`), configured weight `0.6`.
- `CONSISTENCY`: `0` checks assessed, configured weight `0.5` → excluded (`score=None`, listed in `unassessed_dimensions`).
- Active weights re-normalise to `0.4 / 1.0 = 0.4` and `0.6 / 1.0 = 0.6`.
- `overall_score = 90.0 * 0.4 + 100.0 * 0.6 = 96.0`.
- If a `WARNING` exception occurred, `quality_status = PASS_WITH_WARNINGS`; if a `CRITICAL` exception occurred (even at `99.95`), `quality_status = FAIL`.

## 4. Rule Configuration Reference

All rules are declarative JSON/dataclass definitions validated pre-run via `validate_quality_rules()`. Zero `eval`/`exec` of customer configuration is permitted.

| `RuleType` | Key `params` / `condition` | Behaviour |
|---|---|---|
| `NOT_NULL` | — | Fails on `""`, `"null"`, `"n/a"`, `"na"`, `"none"`, `"nil"` (case-insensitive) |
| `NOT_EMPTY` | — | Fails on blank/whitespace-only strings |
| `UNIQUE` | — | Tracks normalised tuple keys across records (skips all-empty keys) |
| `REGEX` | `pattern` (`<= 256` chars) | `fullmatch` against trimmed value |
| `DATA_TYPE` | `expected_type` (`INTEGER`, `DECIMAL`, `DATE`, `BOOLEAN`, `CURRENCY`, `PERCENTAGE`, `IDENTIFIER`, `TEXT`) | Exact `Decimal` / ISO date / token validation |
| `DATE_RANGE` | `min` and/or `max` (ISO `YYYY-MM-DD`) | Bounds check; rejects non-ISO dates |
| `NUMERIC_RANGE` | `min` and/or `max` (`Decimal`) | Exact decimal bounds check |
| `ALLOWED_VALUES` | `values` (non-empty list), optional `case_sensitive` | Suggests exact case-only fix when matched case-insensitively |
| `CROSS_FIELD_VALIDATION` | 2 `target_columns`, `op` (`eq`/`ne`/`lt`/`le`/`gt`/`ge`), optional `compare_as` (`AUTO`/`DECIMAL`/`DATE`/`STRING`) | Typed comparison without `type: ignore` or float rounding |
| `CONDITIONAL_REQUIRED` | `condition`: `{"field": "...", "equals"|"in"|"not_null": ...}` | Requires non-null target when condition matches |
| `REFERENTIAL_INTEGRITY` | `reference_dataset`, `reference_column` | Checks trimmed case-insensitive existence in supplied reference dataset |
| `CUSTOM_BUSINESS_RULE` | `validator_name` | Looks up an internally registered Python callable in `CustomValidatorRegistry` |

Strict JSON loader (`load_quality_config`) rejects unknown keys, non-boolean flags, invalid bounds/regexes, duplicate `rule_id`s, and `PARQUET` (until `pyarrow`/`polars` is installed). See `config/quality_rules.example.json`.

## 5. Exception Schema, Lifecycle & Prioritisation

Each `DataQualityException` captures:
`exception_id` (deterministic SHA-256 prefix `exc_<16hex>`), `execution_id`, `dataset_id`, `source_record_ref`, `source_file`, `source_worksheet`, `original_row_id`, `column`, `rule_id`, `dimension`, `category`, `severity`, `error_code`, `message`, `expected_condition`, `actual_value_safe` (`None` when `expose_actual_values=False`), `suggested_action`, `status`, `priority_score`, `priority_reasons`, `related_group_id`, `correction_suggestion`, `audit_history`, and `timestamp`.

- **11 Categories (`ExceptionCategory`):** `MISSING_DATA`, `INVALID_DATA`, `FORMAT_ERROR`, `SCHEMA_MISMATCH`, `DUPLICATE_RECORD`, `CONFLICTING_RECORD`, `RECONCILIATION_FAILURE`, `BUSINESS_RULE_FAILURE`, `REFERENTIAL_INTEGRITY_FAILURE`, `TRANSFORMATION_FAILURE`, `OUTPUT_VALIDATION_FAILURE`.
- **6 Statuses (`ExceptionStatus`):** `OPEN`, `REVIEW_REQUIRED`, `ACKNOWLEDGED`, `RESOLVED`, `WAIVED`, `REJECTED`. `RESOLVED`, `WAIVED`, and `REJECTED` are terminal (cannot reopen). Every `transition_exception_status()` call requires non-empty `actor` and `reason` and appends an immutable `ExceptionAuditNote`.
- **Safe Correction Suggestions (`CorrectionSuggestion`):** `applied` is always `False`; `requires_human_review=True` by default; original and proposed values are stored separately. Missing business data is never fabricated.
- **Explainable Prioritisation (`PrioritisationConfig`):**
  `severity_weight` (`INFO=10`, `WARNING=30`, `ERROR=70`, `CRITICAL=100`) + operator `business_impact_by_column` + operator `business_impact_by_category` (`LOW=5`, `MEDIUM=15`, `HIGH=30`, `CRITICAL=50`) + `mandatory_field_bonus` (default `20`) + `downstream_dependency_bonus` (default `15`) + capped affected-record bonus (`+5` per 10 matching `(rule_id, column)` issues, max `25`). Every term is emitted in `priority_reasons`.

## 6. Output Artifacts (Atomic Publication)

`publish_quality_reports()` writes all 12 reports to `tmp/<job_id>/<exec_id>/quality_staging/`, verifies checksums/row counts, atomically moves them to `outputs/<job_id>/<exec_id>/quality/` (`0700` dirs, `0600` files), and deletes staging + incomplete output directories on failure:

1. `overall_quality_summary.json`
2. `quality_scorecard.json`
3. `dimension_quality_report.csv`
4. `column_quality_report.csv`
5. `rule_execution_report.csv`
6. `exception_register.csv` (+ `exception_register.xlsx` when `XLSX` requested)
7. `critical_exceptions.csv`
8. `rejected_records.csv`
9. `records_requiring_review.csv`
10. `suggested_corrections.csv`
11. `source_to_output_integrity.json`
12. `manifest.json`

CSV/XLSX outputs apply spreadsheet formula-injection sanitisation (`sanitize_formula_injection=True` by default).

## 7. CLI & Python API Usage

```bash
cd workora-engine
PYTHONPATH=src python3 -m workora_engine assess-quality \
  --config config/quality_rules.example.json \
  --workspace /tmp/workora_demo \
  --dataset-id sales_2026 \
  path/to/sales.csv
```

Exit codes: `0` when completed with no `CRITICAL` errors; `1` when `CRITICAL` errors occurred (all 12 reports are still published for inspection) or when a `WorkoraError` halted execution.

```python
from pathlib import Path
from workora_engine.exceptions.reports import publish_quality_reports
from workora_engine.services.data_processing import load_source_records_from_csv
from workora_engine.storage import LocalStorageBackend
from workora_engine.validation import assess_data_quality, load_quality_config

cfg = load_quality_config(Path("config/quality_rules.example.json"))
records = load_source_records_from_csv(Path("sales.csv"), source_dataset_id="sales")
report = assess_data_quality(records, cfg, dataset_id="sales")
published = publish_quality_reports(report, cfg, storage=LocalStorageBackend(Path("/tmp/ws")))
```

## 8. Synthetic Benchmarks

Measured on CPython `3.14.2`, Linux, `tracemalloc` active, 5 rules (`NOT_NULL`, `DATE_RANGE`, `NUMERIC_RANGE`, `ALLOWED_VALUES`, `UNIQUE`), `expose_actual_values=False`, CSV output (12 artifacts):

| Records | Assess Time (ms) | Recs / sec | Assess Peak MiB | Exceptions | Report Write (ms) | Write Peak MiB |
|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 225.8 | 4,430 | 0.25 | 43 | 33.1 | 0.74 |
| 10,000 | 2,205.3 | 4,535 | 2.59 | 430 | 106.1 | 0.79 |
| 50,000 | 10,222.2 | 4,891 | 12.02 | 2,150 | 415.6 | 0.83 |

Throughput scales near-linearly (~4.4k–4.9k recs/sec) and report writing stays under `0.9 MiB` peak traced memory because CSV writers stream directly to disk.

## 9. Error Codes & Known Limitations

- New `ErrorCode`s: `REFERENTIAL_INTEGRITY_FAILURE` (`DATA`) and `INVALID_QUALITY_RULE` (`PROCESSING`). See [error-handling.md](error-handling.md).
- Non-conflicting E6 duplicates currently emit `ErrorCode.DUPLICATE_FILE` rather than a separate record-level error code.
- `assess_data_quality()` currently accepts an in-memory `Sequence[SourceRecord]` and sorts by `record_id` for determinism; chunked disk-backed assessment for multi-million-row inputs awaits E9/Parquet.
- `UNIQUE` tracks seen keys in memory; very high-cardinality columns consume O(N) memory.
- Parquet output is explicitly disabled until `pyarrow` or `polars` is approved and installed.
- `assess-quality` CLI loads a single CSV directly; passing full E3–E6 upstream objects uses the Python API (`assess_data_quality(...)`).
- No persistent exception database, SLA alerting, or web review UI exists yet (planned for E9 / platform milestones).
