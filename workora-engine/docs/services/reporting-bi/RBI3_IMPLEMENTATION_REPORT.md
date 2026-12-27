# RBI-3 — Analytical Data Modelling & Relationship Management Documentation & Report

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-3 (Implemented & Tested — **STOP before RBI-4**)  
**Runtime Baseline:** Python `3.14.2`, `dependencies = []` (pure stdlib)  
**Aligned With:** `WORKORA-ENGINE-001` v1.0, `WORKORA-RBI-DATA-MODEL-001.md`, `RBI3_BASELINE_ASSESSMENT.md`

---

## 1. Architecture Summary

```text
RBI-1 Sources + RBI-2 ProfilingExecutionBundle
            │
            ▼
ReportingModellingService (`modelling_service.py`)
  ├── 1. Analytical Dataset Registry (`model_registry.py` -> `registry/reporting_models/`)
  │        Separates logical business datasets (`rads_*`) from physical files/versions
  ├── 2. Entity, Key & Grain Engine (`key_analysis.py`)
  │        Evidence-based entity suggestions (15 types), typed composite tuple keys
  │        preserving leading zeros, bounded combinatorial composite key discovery
  ├── 3. Relationship & Join-Safety Engine (`relationships.py`)
  │        Pre-indexed overlap discovery (never fake probability, never auto-approved),
  │        empirical cardinality (`1:1`/`1:N`/`N:1`/`M:N`), fan-out blocker, bridge weights
  ├── 4. Date Dimension, Hierarchy & SCD Validator (`date_and_hierarchies.py`)
  │        Gap-free calendar/fiscal `dim_date`, explicit TZ policy, cycle/conflict checks,
  │        SCD Type 2 overlap & multiple-`is_current` rejection
  ├── 5. Immutable Model Versioning & Approval Gate (`model_registry.py`)
  │        Blocks `APPROVED` on any ERROR/CRITICAL/blocking issue; approved models immutable
  └── 6. E9 `ArtifactRegistry` integration (`model_manifest.json`) & E10 backup coverage
```

---

## 2. Key, Grain & Entity Rules
- **15 configurable business entity types** (`DEFAULT_ENTITY_RULES`); always sets `manual_confirmation_required = True`.
- **Composite tuple keys:** Stored as typed tuples `("order_id", "line_no")` — prevents concatenation collisions (`"AB"+"1"` vs `"A"+"B1"`). Leading zeros preserved as strings.
- **Key classifications:** `VERIFIED_UNIQUE`, `CANDIDATE_UNIQUE`, `NON_UNIQUE`, `NULL_CONTAINING`, `INVALID`, `REVIEW_REQUIRED`.
- **Bounded composite discovery:** Evaluates only identifier/date/period/line/warehouse candidates up to `max_composite_arity=3`, `max_combinations_evaluated=30` (avoids O(2^C) blowup).

---

## 3. Relationship Discovery, Cardinality & Join Safety
- **Pre-indexed O(L + R) value overlap:** Never runs O(L × R) nested row scans.
- **Candidate classifications:** `EXACT_MATCH_CANDIDATE`, `HIGH_CONFIDENCE_CANDIDATE`, `POSSIBLE_RELATIONSHIP`, `INCOMPATIBLE`, `REVIEW_REQUIRED` (`MANY_TO_MANY`). Scoring explicitly tagged `measured_value_overlap_and_name_similarity_not_probability`.
- **Hard join-safety guards (`validate_join_safety` / `execute_safe_join`):**
  1. `MANY_TO_MANY` without `allow_many_to_many_bridge=True` → `BLOCKED_FANOUT` (`JOIN_FANOUT_DETECTED`).
  2. Projected output expansion > `max_row_expansion_ratio` (e.g., duplicate customer rows doubling sales revenue!) → `BLOCKED_FANOUT` (`JOIN_FANOUT_DETECTED`).
  3. Duplicate right key on declared `1:1`/`N:1`, or `1:1` violated → `BLOCKED_CARDINALITY` (`JOIN_CARDINALITY_VIOLATION`).
  4. Incompatible key types (reusing E4 `is_type_compatible`) → `BLOCKED_INCOMPATIBLE_TYPES` (`JOIN_CARDINALITY_VIOLATION`).
  5. Unapproved active relationships (`approval_status != APPROVED`) block model approval (`UNRESOLVED_RELATIONSHIP`).
  6. Bridge table allocation weights verified via exact `Decimal` sum `== 1.0000 ± 0.0001` (`validate_bridge_weights`).
  7. **Never** silently deduplicates inputs to force a join to succeed.

---

## 4. Date Dimension, Hierarchies & SCD History
- **`generate_date_dimension()`:** Gap-free rows with calendar & configurable `fiscal_year_start_month` (`1..12`), week/month/quarter/year start & end, weekend flag, and `is_partial_month` based on `as_of_date`.
- **`resolve_reporting_date()`:** Requires timezone-aware datetimes + explicit `policy_timezone` (rejects naive datetimes to prevent implicit host-locale drift).
- **`validate_hierarchy()`:** Detects missing parents, conflicting parents, duplicate leaf paths, and circular references (DFS cycle check).
- **`validate_scd_history()`:** Supports `TYPE_0`–`TYPE_3`; for `TYPE_2`, validates non-null business keys, `[valid_from, valid_to)` non-inverted & non-overlapping intervals, and at most one `is_current=True` per business key.

---

## 5. Model Topologies, Versioning & Additive Error Codes
- Supported `ModelTopology`: `FLAT`, `STAR`, `SNOWFLAKE`, `MULTI_FACT` (never forces flat data into a star schema).
- Model statuses: `DRAFT`, `VALIDATING`, `REVIEW_REQUIRED`, `APPROVED`, `REJECTED`, `INVALIDATED`, `DEPRECATED`.
- Approved models are **immutable** (`save_model` raises `MODEL_VALIDATION_FAILED` on overwrite attempts).
- `detect_schema_impact()` identifies affected relationships, facts, dimensions, and missing key columns on upstream schema change.
- `diff_models()` compares two versions structurally.
- **5 additive `ErrorCode`s added to `core/exceptions.py`:** `MODEL_GRAIN_VIOLATION`, `JOIN_CARDINALITY_VIOLATION`, `JOIN_FANOUT_DETECTED`, `UNRESOLVED_RELATIONSHIP`, `MODEL_VALIDATION_FAILED`.

---

## 6. Real Performance Benchmark Results (Measured)

Synthetic star schema (`order_id` PK on fact, `customer_id` N:1 → `dim_customer` at 10% cardinality), Python `3.14.2`:

| Fact Rows | Dim Rows | PK Check (s) | Join-Safety Validation (s) | Join Outcome | Peak `tracemalloc` (MB) |
|---:|---:|---:|---:|---|---:|
| 10,000 | 1,000 | 0.075 | 0.062 | `SAFE` | 1.03 |
| 100,000 | 10,000 | 1.288 | 0.530 | `SAFE` | 10.09 |
| 500,000 | 50,000 | 2.721 | 1.707 | `SAFE` | 42.60 |
| 1,000,000 | 100,000 | 4.639 | 3.184 | `SAFE` | 85.30 |

*(Reports Python heap via `tracemalloc`, not total OS process RSS. Key/join evaluation operates on in-memory row sequences — streaming disk-backed join spills / DuckDB escalation remain deferred per `ADR-RBI-003`.)*

---

## 7. Known Limitations & RBI-4 Integration Guide
1. **In-memory row sequences** passed into `evaluate_key_columns` / `validate_join_safety` / `execute_safe_join` (85.3 MB heap at 1M facts + 100k dims; datasets larger than RAM require future DuckDB/Polars disk-spilling engine).
2. **Single-column candidate discovery** (`discover_relationships`); composite relationships are validated explicitly via `RelationshipDefinition` + `validate_join_safety`.
3. **Observed `1:1` vs declared `N:1`:** Flagged strictly as `REVIEW_REQUIRED` (conservative safety default — confirm on small test samples!).
4. **File-backed JSON registry** (`registry/reporting_models/`), thread-safe single-process (same pattern as `RBI-1` / `ArtifactRegistry`).
5. **RBI-4 integration contract:** Read approved `AnalyticalModelVersion` via `AnalyticalModelRegistry.get_model(model_id)` — check `model.status is ModelStatus.APPROVED`, consume `facts[*].grain`, `facts[*].measures[*].additivity`, `dimensions`, `relationships`, `date_dim_config`, and `source_versions` (SHA-256 lineage).
