# WORKORA-ISM-005 — Testing & Acceptance Report

**Date:** 2026-12-28  
**Module:** `workora_engine.schema.ism` (Intelligent Schema Mapping & Approval)  
**Environment:** Python `3.14.2`, pure stdlib (`dependencies = []`)  
**Verdict:** **`DEVELOPMENT / PILOT READY` (Deterministic + Pluggable AI Interface)**  
*(External LLM SDK/HTTP adapter is intentionally not bundled in this zero-dependency core build; live external AI testing awaits an approved provider adapter & authorization.)*

## 1. Automated Test Results

| Check | Result |
| --- | --- |
| Baseline `pytest -q` (pre-ISM) | `313 passed, 1 failed in 16.78s` (pre-existing intermittent `DEF-RBI11-011` flake in `test_dex9_packaging_and_delivery.py:281`) |
| Post-ISM full `pytest -q` | **`322 passed in 16.40s`** (+8 new ISM tests, 0 failed, 0 skipped; `DEF-RBI11-011` did not reproduce) |
| ISM unit + integration suite | **`8 passed in 1.28s`** |
| `flake8 --max-line-length=100` (ISM src & tests) | **Exit `0` (0 findings)** |
| `mypy --config-file pyproject.toml` (`strict = true`) | **`Success: no issues found in 184 source files`** |
| `bandit -r src/workora_engine/schema/ism -q -f csv` | **`0 HIGH`, `0 MEDIUM`, `1 LOW`** (benign output-only `B406` `xml.sax.saxutils.escape`, matching E5 `writers.py` & `DEX-9` `dex9_writers.py`); **`0` `#nosec`** |

## 2. Coverage Against §14 Test Requirements

| Area | Test File | Status |
| --- | --- | --- |
| Exact, normalised, configured alias, synonym matching | `tests/unit/test_ism_matching_and_ai.py` | Verified |
| Semantic AI matching, privacy sample gate, external AI block | `tests/unit/test_ism_matching_and_ai.py` | Verified (mock provider) |
| AI unavailable, timeout, invalid/hallucinated response fallback | `tests/unit/test_ism_matching_and_ai.py` | Verified |
| Protected concept pairs (`gross/net`, `invoice/order`, `customer/account`, `taxable/total`, `debit/credit`) | `tests/unit/test_ism_matching_and_ai.py` | Verified |
| Incompatible data types, missing/extra columns, financial/customer policy gates | `tests/unit/test_ism_matching_and_ai.py` | Verified |
| Operator approval & immutable audit trail | `tests/unit/test_ism_matching_and_ai.py` | Verified |
| Profile lifecycle, immutability, cross-tenant `ACCESS_VIOLATION`, symlink refusal, **restart hydration** | `tests/unit/test_ism_profiles_and_drift.py` | Verified |
| Schema drift (`NO_CHANGE`, `MINOR_CHANGE`, `REVIEW_REQUIRED`, `BREAKING_CHANGE`) | `tests/unit/test_ism_profiles_and_drift.py` | Verified |
| 5-sheet (+ `_Metadata`) Excel export, data validations, sheet protection, formula-injection escaping | `tests/integration/test_ism_workbook_and_e5.py` | Verified |
| Hostile/invalid workbook rejections (corrupt, macro `.xlsm`, tampered request ID, duplicate ID, conflicting targets) | `tests/integration/test_ism_workbook_and_e5.py` | Verified |
| Customer workbook round-trip import (`APPROVE`, `CORRECT`, `REJECT`) → E5 `consolidate_datasets()` + leading zeros + exact `Decimal` + separate unmapped retention | `tests/integration/test_ism_workbook_and_e5.py` | Verified |
| Large heterogeneous dataset (`5,000` rows) | `tests/integration/test_ism_workbook_and_e5.py` | Verified |

## 3. Known Limitations & Status Breakdown
- **Implemented & Tested:** Enriched discovery, deterministic matching + protected concept guards, provider-independent AI interface + strict validator + fallbacks, 7-status approval framework, operator/customer audit trail, reusable versioned profiles with disk hydration on restart, 4-level drift engine, 5-sheet (+ `_Metadata`) Excel export/import, and E5 consolidation integration.
- **Partially Implemented:** No dedicated CLI subcommand wrapping `export-mapping-workbook` / `import-mapping-workbook` yet (Python API only).
- **Not Implemented (Intentionally Out of Scope):** Live external LLM HTTP client (e.g., Gemini/OpenAI SDK — plug into `AiMappingProvider` once approved), customer-facing web UI, and automated email delivery of mapping workbooks.
