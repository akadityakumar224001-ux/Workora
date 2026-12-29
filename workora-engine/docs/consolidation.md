# Data Standardisation & Consolidation Engine (Milestone E5)

The `workora_engine.services.data_processing` package consumes validated E3 inputs (`FileMetadata`) and approved E4 schemas/mappings (`DatasetSchema`, `MappingReport`) to produce standardised, reconciled, traceable consolidated deliverables with **zero external runtime dependencies**.

## Architecture & Guarantees

- **Pre-flight approval gates:** Refuses consolidation if any source has unresolved `MAPPING_CONFLICT`, `REVIEW_REQUIRED`, or `REQUIRED_FIELD_UNMAPPED` mappings, or if an approved canonical field is omitted from `canonical_column_order`.
- **Source integrity verification:** Re-hashes each staged input file against its ingested SHA-256 before reading (`verify_source_hashes=True`).
- **Deterministic execution:** Sources are sorted by `(priority, sha256, worksheet_name, original_filename)` — independent of generated `FileId`. Config fingerprints hash canonical JSON. Idempotency fingerprints prevent accidental duplicate executions when `completed_fingerprints` is supplied.
- **Standardisation (`standardisation.py`):**
  - Exact `Decimal` arithmetic for decimals, currencies, and percentages (never binary floats, never silent rounding when `rounding_mode=NONE`).
  - Explicit date/datetime formats required for slash/dash dates (`03/04/2026` is rejected as `TYPE_INFERENCE_AMBIGUOUS` unless `input_date_formats` is explicitly configured).
  - Preserves leading-zero identifiers (`00101`).
  - Unicode normalisation, trim/whitespace collapse, optional case mode (`NONE` by default), max-length checks (never silent truncation).
  - Currency code preservation without unapproved FX conversion.
- **Unmapped columns:** Configurable policy (`RETAIN_SEPARATE` default writes `unmapped_columns.csv`, `INCLUDE_WITH_PREFIX`, `REVIEW_REQUIRED`, `REJECT`). Never silently discards columns.
- **Three record outcomes:** `ACCEPTED`, `ACCEPTED_WITH_WARNINGS`, `REJECTED`. Enforces `input == accepted + warning + rejected` and `output == accepted + warning`.
- **Privacy & security:** `expose_original_values_in_reports` defaults to `False`. `include_source_filename_in_output` defaults to `False`. Non-numeric spreadsheet cells beginning with `=`, `+`, `-`, `@`, `\t`, or `\r` are prefixed with `'` (`sanitize_formula_injection=True`).
- **Atomic staged publication:** All artifacts (`consolidated.csv`, `consolidated.xlsx`, `rejected_records.csv`, `warning_records.csv`, `unmapped_columns.csv`, `transformation_summary.json`, `lineage.json`, `quality_summary.json`, `manifest.json`) are written under `tmp/<job_id>/<execution_id>/staging/`, closed, fsynced, reopened & row-count/CRC verified, checked against `max_rejection_rate_percent`, and moved atomically into `outputs/<job_id>/<execution_id>/`. Any failure deletes staging and leaves zero partial outputs.

## Output Formats & Large-Dataset Guidance

- **CSV (`StreamingCsvWriter`):** True O(1) streaming with chunked reads, quota enforcement, and reopen row-count verification.
- **XLSX (`StreamingXlsxWriter`):** Disk-spooled inline-string/numeric OOXML writer (no full DOM in RAM), strictly enforcing Excel's `1,048,576`-row sheet limit and `ZipFile.testzip()` CRC verification.
- **Parquet:** Not enabled in this zero-dependency build (`pyarrow` / `polars` are not installed). Requesting `OutputFormat.PARQUET` fails explicitly with a clear dependency error rather than writing fake output.

## Configuration Examples

- [config/consolidation.example.json](../config/consolidation.example.json)
- [config/mapping_policy.example.json](../config/mapping_policy.example.json)

## CLI Example

```bash
PYTHONPATH=src python3 -m workora_engine consolidate \
  --engine config/engine.json \
  --limits config/limits.json \
  --mapping config/mapping_policy.example.json \
  --consolidation config/consolidation.example.json \
  --workspace ./workspace/store \
  jan.csv feb.xlsx
```

## Python API Example

```python
from pathlib import Path
from workora_engine.core.config import load_limits_config
from workora_engine.ingestion import ingest_files
from workora_engine.schema import discover_schemas_from_ingestion, load_mapping_policy, map_schema_columns
from workora_engine.services.data_processing import (
    ConsolidationSource,
    consolidate_datasets,
    load_consolidation_config,
)
from workora_engine.storage import LocalStorageBackend

limits = load_limits_config(Path("config/limits.json"))
storage = LocalStorageBackend(Path("./workspace/store"))
ing = ingest_files([Path("jan.csv"), Path("feb.xlsx")], limits=limits, storage=storage)
schemas = discover_schemas_from_ingestion(ing, storage=storage, limits=limits)
policy = load_mapping_policy(Path("config/mapping_policy.example.json"))
meta_by_id = {m.file_id.value: m for m in ing.accepted_files}
sources = [
    ConsolidationSource(
        file_metadata=meta_by_id[s.source_file_id.value],
        schema=s,
        mapping_report=map_schema_columns(s, policy),
        worksheet_name=s.worksheet_name,
    )
    for s in schemas
    if s.source_file_id is not None
]
cfg = load_consolidation_config(Path("config/consolidation.example.json"))
result = consolidate_datasets(sources, cfg, limits=limits, storage=storage)
print(result.to_summary_dict())
```

## Explicit Scope Boundaries

### Integration with Intelligent Schema Mapping & Approval (ISM)
Use `IntelligentSchemaMappingService.prepare_e5_consolidation_source()` in `workora_engine.schema.ism` to convert an approved ISM `MappingRequest` into a validated E5 `ConsolidationSource`. Only `AUTO_APPROVED`, `CUSTOMER_APPROVED`, and `OPERATOR_APPROVED` mappings are permitted into E5 consolidation; unresolved reviews, incompatible types, conflicts, and missing required fields fail fast before execution. See [WORKORA-ISM-001](ism/WORKORA-ISM-001.md).

- **Deduplication** and **cross-source record reconciliation** are deferred to Milestone E6.
- **No Pandas/Polars dependency added yet:** Stdlib streaming CSV handles 100k–1M rows in bounded memory; benchmark evaluation of Polars/PyArrow is recommended before introducing Parquet or complex joins/aggregations.
