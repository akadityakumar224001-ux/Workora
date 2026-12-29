# WORKORA-ISM-006 — Integration & AI Readiness Audit

**Date:** 2026-12-28  
**Scope:** Architecture, real pipeline integration, AI readiness, tricky mapping accuracy, and customer workbook round-trip validation for `workora_engine.schema.ism`.  
**Important Statement:** **No real external AI provider is implemented or tested.** No external AI SDK was added, and no customer data was sent externally.

---

## 1. Part 1 — Actual E3 / E4 / E5 / ISM Pipeline Integration Audit

### Ground-Truth Finding (`grep` across `src/` and `tests/`)
**`workora_engine.schema.ism` is NOT currently invoked by the real Data Processing execution pipeline or CLI.** All references to `schema.ism` exist solely inside `src/workora_engine/schema/ism/*` and ISM's own test files.

| Step | Real Pipeline Location | Actually Uses ISM? | Evidence |
| --- | --- | --- | --- |
| 1. Multi-file customer submission | `cli/main.py` / `processing/data_processing_pipeline.py` | No | Standard file paths passed |
| 2. E3 validates & ingests | `ingestion/service.py::ingest_files()` | Reused (works) | `data_processing_pipeline.py:390+` |
| 3. E4 discovers schemas | `schema/profiler.py::discover_schemas_from_ingestion()` | Reused (works) | `data_processing_pipeline.py:431`, `cli/main.py:332` |
| 4. ISM identifies equivalent columns | `schema/ism/matching.py` | **NOT WIRED** | Pipeline calls E4 `map_schema_columns()` directly at `data_processing_pipeline.py:437` and `cli/main.py:343` |
| 5. ISM creates mapping recommendations | `schema/ism/service.py::build_mapping_request()` | **NOT WIRED** | Direct Python API only |
| 6. Ambiguous mappings flagged | `schema/ism/matching.py` | **NOT WIRED** | Pipeline only inspects E4 `MappingReport.review_required` |
| 7. Mapping workbook generated | `schema/ism/workbook.py::export_mapping_workbook()` | **NOT WIRED** | No CLI subcommand or pipeline pause/export hook |
| 8. Approved decisions imported | `schema/ism/workbook.py::import_mapping_workbook()` | **NOT WIRED** | No CLI subcommand or pipeline resume hook |
| 9. Approved profile persisted | `schema/ism/profiles.py::MappingProfileStore` | **NOT WIRED** | Works standalone with disk hydration; not wired into pipeline or E10 `operations/backup.py` |
| 10. E5 consumes approved mappings | `services/data_processing/consolidation.py:343-422` | **ADAPTER ONLY** | `prepare_e5_consolidation_source()` converts ISM → E4 `MappingReport`; E5 itself has no native ISM fields |
| 11. Consolidated output generated | `consolidation.py::consolidate_datasets()` | Works via adapter | Verified in `test_ism_workbook_and_e5.py` and `test_ism_audit_accuracy_and_workbook.py` |
| 12. Lineage & ISM audit preserved | `consolidation.py` `lineage.json` | **PARTIAL** | E4 `ManualOverrideRecord` transfers; ISM `applied_profile_id`, `applied_profile_version`, `ai_status`, and `MappingAuditEvent` log do **NOT** propagate into E5 `lineage.json` / `manifest.json` |

### Exact Missing Connections
1. `processing/data_processing_pipeline.py:437` — add optional `ism_service` / `ism_request` path alongside E4 `map_schema_columns()`.
2. `cli/main.py` — add `export-mapping-workbook` / `import-mapping-workbook` / optional ISM profile flags on `consolidate` & `run-pipeline`.
3. `services/data_processing/consolidation.py` & `models.py` — persist optional `ism_profile_id`, `ism_profile_version`, `ai_status`, and `ism_audit_events` inside E5 `lineage.json` / `manifest.json`.
4. `operations/backup.py` — `registry/ism_profiles/*.json` is already picked up by the `registry/*.json` rglob (`backup.py:55`), verify in an E10 backup test (currently untested for ISM).

---

## 2. Part 2 — AI Implementation Readiness Audit (`ai_adapter.py`)

Inspected [ai_adapter.py](file:///workspaces/Workora/workora-engine/src/workora_engine/schema/ism/ai_adapter.py) (316 lines) and [models.py](file:///workspaces/Workora/workora-engine/src/workora_engine/schema/ism/models.py):

| Capability | Status | Exact Finding / Gap |
| --- | --- | --- |
| Provider interface | **Implemented** | `AiMappingProvider` `Protocol` (`provider_name`, `recommend(payload)`) + `NoOpAiMappingProvider` |
| Input schema | **Implemented** | `AiMappingRequestPayload` / `AiColumnContext` dataclasses |
| Output schema | **Implemented** | `AiMappingRecommendation` + `validate_ai_response()` |
| Prompt / system-instruction design | **Not implemented** | No prompt template, system instructions, or JSON-schema prompt formatter exists yet |
| Structured response validation | **Implemented** | Rejects non-list, unknown source cols, hallucinated canonical fields, bad score ranges, duplicate source cols. *Minor gap:* invalid `semantic_compatibility` / `data_type_compatibility` strings silently coerce to `"UNKNOWN"` instead of emitting a warning |
| Timeout handling | **Partially implemented (Defect)** | Uses `with concurrent.futures.ThreadPoolExecutor(max_workers=1)` + `future.result(timeout=...)`. **Caveat:** exiting the `with` block calls `shutdown(wait=True)`, so a truly hung provider call blocks thread cleanup past the configured timeout |
| Retry policy | **Not implemented** | Makes 1 attempt only; does not reuse E8 `execute_with_retry()` for transient `429`/network errors |
| Privacy controls | **Implemented** | `allow_external_ai=False` blocks external providers (`UNSAFE_CONFIGURATION`); `authorize_sample_values_for_ai=False` blocks samples |
| Sensitive data restrictions | **Partially implemented** | Suppresses sample values on columns matching `DEFAULT_SENSITIVE_COLUMN_PATTERNS`, but does **not** regex-redact secrets/PII embedded inside `business_description` strings or free-form headers |
| Token / cost controls | **Not implemented** | No max-token cap, max-columns-per-batch chunking, payload byte limit, or per-job cost budget tracking |
| Provider failure fallback | **Implemented** | Falls back cleanly to deterministic matching (`UNAVAILABLE_FALLBACK` / `INVALID_RESPONSE_FALLBACK`) |
| Model version tracking | **Not implemented** | Records `provider_name: str` only; missing `model_id`, `model_version`, `prompt_version`, latency, and token usage |
| Auditability | **Partially implemented** | `ai_status` / `ai_warnings` stored on `MappingRequest` and `ai_recommendation` on `IsmMappingEntry`; missing provider/model version + prompt hash in `MappingAuditEvent` |

---

## 3. Part 3 — Tricky Mapping Accuracy Test Results

Executed in [test_ism_audit_accuracy_and_workbook.py](file:///workspaces/Workora/workora-engine/tests/integration/test_ism_audit_accuracy_and_workbook.py) (`3 passed in 0.36s`, `flake8` 0, `mypy --strict` 184 files clean):

| Source Column | Target Field Tested | Observed Status | Suggested Target | Conflicts |
| --- | --- | --- | --- | --- |
| `Customer Number` | `client_reference` | `UNMAPPED` | `None` | `[]` |
| `Gross Amount` | `net_amount` | `UNMAPPED` | `None` | `[]` |
| `Invoice Date` | `transaction_date` | `UNMAPPED` | `None` | `[]` |
| `Product Code` | `sku` | `UNMAPPED` | `None` | `[]` |
| `Account Number` | `customer_id` | `UNMAPPED` | `None` | `[]` |
| `Debit Amount` | `credit_amount` | `UNMAPPED` | `None` | `[]` |
| `metric_alpha` (same decimals) | `total_amount` | `UNMAPPED` | `None` | `[]` |
| `Tax Amount` | `total_amount` | `UNMAPPED` | `None` | `[]` |
| `Delivery Date` (same ISO dates) | `invoice_date` | `UNMAPPED` | `None` | `[]` |

**Result:** **0 / 9 unsafe auto-approvals.**  
*UX observation:* Because token similarity stayed below `synonym_review_threshold=0.60`, pairs like `Gross Amount` vs `net_amount` stopped at `UNMAPPED` without surfacing a protected-conflict warning note (safe, though slightly less informative to an operator).

---

## 4. Part 4 — Customer Workbook Multi-Round Validation Results

Verified in `test_part4_multi_round_workbook_clarification_reexport_audit_and_e5`:
- Exported 5-sheet (+ `veryHidden` `_Metadata`) workbook containing request ID, schema fingerprint, and template version.
- Rejected invalid decision (`MAYBE` → `INVALID_DECISION_VALUE`), duplicate decision row (`DUPLICATE_MAPPING_ID`), and unknown column/mapping row (`UNKNOWN_MAPPING_ID`).
- **Round 1:** Customer approved `Cust_ID`, requested `NEEDS_CLARIFICATION` on `Inv_Date`, corrected `Billed_Val` → `total_amount`. Consolidation remained blocked (`can_proceed_to_consolidation == False`).
- **Re-export after clarification:** Verified `NEEDS_CLARIFICATION` and `"Confirmed customer id"` persisted cleanly in re-exported `wb_v2.xlsx`.
- **Round 2:** Resolved `Inv_Date` → `invoice_date`. Audit trail preserved all actors (`ism_engine` → `cust_r1` → `cust_r2`).
- **E5 consumption:** Consolidated `2` rows, `reconciliation_ok=True`, leading zero `000501` preserved, exact `Decimal` sum `400.00`.

---

## 5. Final Audit Classification

### 1. Fully Implemented (Standalone Module)
- Discovery enrichment (`build_discovery_records`), deterministic matching + protected concept guards (`matching.py`).
- 7-status decision lifecycle + `record_decision()` audit trail (`models.py`, `service.py`).
- Persistent versioned `MappingProfileStore` with atomic `0o600` JSON, tenant isolation, symlink refusal, and **restart hydration** (`profiles.py`).
- 4-level schema drift detector (`drift.py`).
- Pure-stdlib 5-sheet (+ `_Metadata`) Excel export/import with tamper/macro/XXE/duplicate/conflict/unknown/type validation & multi-round clarification re-export (`workbook.py`).

### 2. Implemented But NOT Connected to Real Pipeline
- `processing/data_processing_pipeline.py` (still calls E4 `map_schema_columns()` at line 437).
- `cli/main.py` (no workbook export/import CLI commands; `consolidate` calls E4 directly at line 343).
- E5 `lineage.json` / `manifest.json` (does not persist ISM profile ID/version, `ai_status`, or `MappingAuditEvent` log).

### 3. Partially Implemented
- `ai_adapter.py` timeout (`ThreadPoolExecutor` `shutdown(wait=True)` blocks on truly hung provider).
- `ai_adapter.py` silent coercion of invalid `semantic_compatibility` / `data_type_compatibility` enum strings to `"UNKNOWN"`.
- Sensitive-data filtering covers column samples only (not regex redaction inside `business_description` / headers).
- AI auditability lacks `model_id`, `model_version`, `prompt_version`, latency, and token usage.
- E10 backup compatibility for `registry/ism_profiles/` relies on existing `registry/*.json` glob but has no dedicated test yet.

### 4. Not Implemented
- Any real LLM / AI provider adapter (no HTTP client, SDK, or live semantic mapping test).
- Prompt template / JSON-schema prompt builder.
- AI retry policy (E8 `execute_with_retry()` integration).
- Token / column-chunking / cost budget controls.
- Customer-facing web UI and email delivery.

### 5. Failed Tests
- **0 failed** in `test_ism_audit_accuracy_and_workbook.py` (`3 passed in 0.36s`, `flake8` exit `0`, `mypy --strict` `184` files clean).
- *(Earlier baseline recorded pre-existing intermittent `DEF-RBI11-011` flake in untouched `test_dex9_packaging_and_delivery.py:281`.)*

### 6. Remaining Integration Work (Recommended Before Production Sign-Off)
1. Wire ISM cleanly as an optional mode into `processing/data_processing_pipeline.py` and `cli/main.py` (including export/import workbook commands).
2. Propagate `applied_profile_id`, `applied_profile_version`, `ai_status`, and ISM audit summary into E5 `lineage.json` / `manifest.json`.
3. Fix `ThreadPoolExecutor` shutdown-on-timeout leak in `ai_adapter.py` and stop silent coercion of invalid enum strings.
4. Before plugging in a real AI provider: add prompt/schema builder, E8 retry wrapper, token/cost caps, `model_id`/`model_version`/`prompt_version` tracking, PII regex scrubbing on descriptions, and explicit live-provider evaluation on synthetic datasets.
5. Add dedicated E10 backup/restore test covering `registry/ism_profiles/`.
