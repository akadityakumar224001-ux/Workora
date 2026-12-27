# Deduplication & Reconciliation Engine (Milestone E6)

Milestone E6 adds deterministic, explainable, auditable duplicate detection and cross-dataset reconciliation inside `workora_engine.services.data_processing` with **zero external runtime dependencies**.

## Duplicate Detection Methodology (`deduplication.py`)

1. **Exact duplicates (`EXACT_DUPLICATE`):** O(N) SHA-256 bucketing across full row (excluding E5 lineage metadata columns) or selected columns, with type-aware normalisation (`Decimal` for numeric fields, ISO `date` for date fields, preserved leading zeros for identifiers, configurable case/whitespace/null policy).
2. **Business-key duplicates (`BUSINESS_KEY_DUPLICATE`, `CONFLICTING_DUPLICATE`, `LEGITIMATE_REPEAT`, `AMBIGUOUS`):** O(N) composite-key indexing across files and worksheets.
   - Missing/null keys are flagged `AMBIGUOUS` (`REVIEW`) rather than merged silently.
   - Repeated keys differing on `legitimate_repeat_fields` (e.g., `line_no`) with no conflict are classified `LEGITIMATE_REPEAT` (`RETAIN`).
   - Repeated keys differing on `conflict_check_fields` (e.g., `amount`, `invoice_date`) are classified `CONFLICTING_DUPLICATE` (`REVIEW`).
3. **Probable duplicates (`PROBABLE_DUPLICATE`):** Blocked candidate filtering (`blocking_fields` or prefix-length blocking) with `max_candidate_group_size` protection against quadratic blowup, Union-Find clustering, and token-Jaccard + `SequenceMatcher` scoring. Strictly flagged `REVIEW_REQUIRED` (`REVIEW` disposition) — **never** auto-deleted or auto-merged. Scores are explicitly documented as heuristic, **not** calibrated probabilities.

## Record Disposition & Survivorship

- Supported actions: `RETAIN` (default), `EXCLUDE`, `MERGE`, `REVIEW`.
- Original source records are never modified or deleted.
- `EXCLUDE` and `MERGE` apply only to `EXACT_DUPLICATE` groups when explicitly authorised (`allow_auto_exclude_exact` / `allow_auto_merge_exact`) **and** an explicit `SurvivorshipRule` (`SOURCE_PRIORITY`, `LATEST_TIMESTAMP`, `COMPLETENESS`, `DATA_QUALITY`, `EXPLICIT_BUSINESS_PRIORITY`) selects a unique winner. Ties with `require_review_on_tie=True` (default) force `REVIEW`.
- `MERGE` creates a separate `DerivedMergedRecord` linking `contributing_record_ids`.

## Reconciliation Methodology (`reconciliation.py`)

- O(N + M) hash-indexed matching across Source A and Source B supporting `EXACT_SINGLE_FIELD`, `COMPOSITE_KEY`, `NORMALISED_KEY`, `MULTI_FIELD` (with blocked residual partial-field matching), and `TOLERANCE_MATCH`.
- **Match statuses:** `EXACT_MATCH`, `MATCHED_WITH_VARIANCE`, `PARTIAL_MATCH`, `UNMATCHED_SOURCE_A`, `UNMATCHED_SOURCE_B`, `AMBIGUOUS_MATCH`, `CONFLICT`, `REVIEW_REQUIRED`.
- **Cardinality:** `ONE_TO_ONE` (multi-candidate groups become `AMBIGUOUS_MATCH`, never forced), `ONE_TO_MANY`, `MANY_TO_ONE`, and explicit-only `MANY_TO_MANY` (`allow_many_to_many=True`).
- **Financial safeguards:** Strict `Decimal` arithmetic (zero binary floats), exact currency checks, no implicit FX conversion (currency mismatch without an approved `FxRatePolicy` produces `CONFLICT` / `CURRENCY_MISMATCH`), explicit `ABSOLUTE` or `PERCENT` tolerances, and strict ISO `date_tolerance_days`.

## Outputs (`e6_delivery.py`)

Published atomically via staging → fsync → reopen row/CRC verify → `os.replace()` (zero partial outputs on failure):
- **Deduplication:** `deduplication_summary.json`, `duplicate_groups.json`, `exact_duplicates.csv`, `probable_duplicates_review.csv`, `conflicting_records.csv`, `retained_records.csv` (+ optional `retained_records.xlsx`), conditional `excluded_records.csv` / `merged_records.csv`, `exceptions.csv`, `lineage_audit.json`, `manifest.json`.
- **Reconciliation:** `reconciliation_summary.json`, `reconciliation_results.csv` (+ optional `.xlsx`), `unmatched_source_a.csv`, `unmatched_source_b.csv`, `ambiguous_matches.csv`, `exceptions.csv`, `lineage_audit.json`, `manifest.json`.
- **Parquet:** Not enabled in this zero-dependency build (`pyarrow` / `polars` required).

## CLI Examples

```bash
# Deduplicate
PYTHONPATH=src python3 -m workora_engine deduplicate \
  --config config/deduplication.example.json \
  --workspace ./workspace/e6 \
  invoices.csv

# Reconcile
PYTHONPATH=src python3 -m workora_engine reconcile \
  --config config/reconciliation.example.json \
  --workspace ./workspace/e6 \
  ledger.csv bank.csv
```

Configuration examples: [config/deduplication.example.json](../config/deduplication.example.json), [config/reconciliation.example.json](../config/reconciliation.example.json).

## Known Limitations

- In-memory hash/group indexes (bounded by `max_candidate_group_size` / `max_group_size` and dataset RAM; spill-to-SQLite/Parquet not yet implemented).
- No standalone CLI invoice-to-PO commercial product workflow or UI.
- Fuzzy matching uses heuristic ASCII/Unicode token + `SequenceMatcher` similarity, not phonetic/ML embeddings.
- Persistent cross-process idempotency store awaits Milestone E9 (SQLite metadata store).
- Parquet output requires approving `pyarrow` or `polars`.
