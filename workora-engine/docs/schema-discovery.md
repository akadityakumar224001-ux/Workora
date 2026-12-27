# Schema Discovery, Profiling & Drift (Milestone E4)

The `workora_engine.schema` package inspects accepted datasets produced by Milestone E3 without duplicating file readers or loading entire datasets into memory.

## Capabilities

- **Streaming discovery & profiling** (`profiler.py`): Reuses `iter_csv_chunks()` and `iter_excel_sheet_rows()` from `workora_engine.ingestion`. Supports three `ProfilingDepth` modes:
  - `SCHEMA_ONLY`: header row only (fast metadata inspection).
  - `SAMPLE` (default): streams up to `sample_row_limit` rows (default 10,000), marking `statistic_mode = "SAMPLED"` when truncated.
  - `FULL`: streams all rows with bounded distinct tracking (`max_distinct_tracked`, default 50,000), switching honestly to `APPROXIMATE` when distinct cardinality overflows.
- **Conservative data-type inference** (`type_inference.py`): Detects `TEXT`, `INTEGER`, `DECIMAL`, `BOOLEAN`, `DATE`, `DATETIME`, `TIME`, `CURRENCY`, `PERCENTAGE`, `IDENTIFIER`, `MIXED`, and `UNKNOWN`.
  - Preserves leading zeros (`00123`) and alphanumeric codes (`INV-2026-001`) as `IDENTIFIER` rather than numeric.
  - Flags ambiguous `DD/MM/YYYY` vs. `MM/DD/YYYY` date columns with `EvidenceLevel.WEAK` instead of guessing silently.
  - Records detected currency symbols/ISO codes alongside `CURRENCY`.
  - Uses heuristic `EvidenceLevel` (`STRONG`, `MODERATE`, `WEAK`, `NONE`) — **not** calibrated probabilities.
- **Exact vs. sampled vs. approximate stats**: Numeric summaries use exact `Decimal` for sum/min/max and online Welford mean/population stddev over the bounded sample buffer.
- **Privacy-safe defaults**: `expose_sample_values` defaults to `false`. Even when enabled, columns matching `sensitive_column_patterns` (e.g., `email`, `phone`, `account`, `ssn`, `salary`, `address`) suppress samples, common values, and `min_value`/`max_value`, and email/long-digit patterns are redacted to `[REDACTED]`.
- **Deterministic fingerprinting** (`fingerprint.py`): Produces order-sensitive (`fingerprint`) and order-insensitive (`order_insensitive_fingerprint`) SHA-256 digests over normalised schema metadata only — never raw customer records or filenames.
- **Schema drift detection** (`comparison.py`): Compares a discovered `DatasetSchema` against an immutable `ApprovedSchemaDefinition`, classifying drift as `INFORMATIONAL` (reordering), `WARNING` (added/renamed candidates, compatible type changes, null-rate spikes), or `BREAKING` (removed columns, incompatible type changes).

## Configuration Example

See [config/profiling.example.json](../config/profiling.example.json) and load strictly with `load_profiling_config()`.

## End-to-End Example

```python
from pathlib import Path
from workora_engine.core.config import load_limits_config
from workora_engine.ingestion import ingest_files
from workora_engine.schema import (
    build_approved_schema,
    compare_multiple_schemas,
    detect_schema_drift,
    discover_schemas_from_ingestion,
    load_mapping_policy,
    load_profiling_config,
    map_schema_columns,
)
from workora_engine.storage import LocalStorageBackend

limits = load_limits_config(Path("config/limits.json"))
storage = LocalStorageBackend(Path("./workspace/store"))
ing = ingest_files([Path("jan_sales.csv"), Path("feb_sales.xlsx")], limits=limits, storage=storage)

prof_cfg = load_profiling_config(Path("config/profiling.example.json"))
schemas = discover_schemas_from_ingestion(ing, storage=storage, limits=limits, profiling_config=prof_cfg)

policy = load_mapping_policy(Path("config/mapping_policy.example.json"))
reports = [map_schema_columns(schema, policy) for schema in schemas]
cross = compare_multiple_schemas(schemas, mapping_reports=reports)

baseline = build_approved_schema(schemas[0], approved_by="data.architect")
drift = detect_schema_drift(baseline, schemas[1])
print(cross.compatible_for_consolidation, drift.highest_severity)
```
