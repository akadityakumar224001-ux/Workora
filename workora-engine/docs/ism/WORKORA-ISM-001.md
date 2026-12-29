# WORKORA-ISM-001 — Intelligent Schema Mapping Architecture

**Module:** `workora_engine.schema.ism`  
**Integration:** E4 Schema Discovery & Mapping (`workora_engine.schema`) + E5 Data Standardisation & Consolidation (`workora_engine.services.data_processing`)  
**Dependencies:** Pure Python stdlib (`dependencies = []`, Python `>=3.12`)

## 1. Purpose & Reuse Principles
ISM adds intelligent, explainable, auditable schema mapping, customer/operator approval workflows, reusable versioned mapping profiles, schema drift assessment, and a 5-sheet Excel Customer Mapping Workbook on top of existing E3/E4/E5 infrastructure without duplicating existing code.

| Reused Component | Usage in ISM |
| --- | --- |
| E3 `ingestion/readers/excel_reader.py` + `xml_safety.py` | Hardened streaming OOXML workbook import (zip-bomb, XXE, traversal, macro guards) |
| E4 `schema/normalisation.py`, `mapping.py`, `models.py`, `profiler.py` | Column discovery, `normalise_column_name`, `is_type_compatible`, `token_similarity_score`, `DatasetSchema` |
| E5 `services/data_processing/writers.py` + `consolidation.py` | `sanitize_spreadsheet_cell`, `_col_letter`, `ConsolidationSource`, `consolidate_datasets` |
| Core `core/exceptions.py`, `security.py`, `logging.py`, `models.py` | Error taxonomy, `resolve_safe_path`, `validate_identifier`, structured JSON logs, `canonical_sha256` |

## 2. Module Layout
- [models.py](file:///workspaces/Workora/workora-engine/src/workora_engine/schema/ism/models.py) — Strong IDs, enums, policies, discovery/AI/entry/profile/drift/workbook models.
- [matching.py](file:///workspaces/Workora/workora-engine/src/workora_engine/schema/ism/matching.py) — Enriched discovery snapshots, deterministic matching pipeline, synonym hints, protected concept guards.
- [ai_adapter.py](file:///workspaces/Workora/workora-engine/src/workora_engine/schema/ism/ai_adapter.py) — Provider-independent `AiMappingProvider` Protocol, privacy-minimised payload builder, strict schema validator, timeout/error fallback.
- [profiles.py](file:///workspaces/Workora/workora-engine/src/workora_engine/schema/ism/profiles.py) — Thread-safe `MappingProfileStore` with atomic `0o600` JSON persistence & **full disk hydration on restart**.
- [drift.py](file:///workspaces/Workora/workora-engine/src/workora_engine/schema/ism/drift.py) — `assess_profile_drift()` classifying `NO_CHANGE`, `MINOR_CHANGE`, `REVIEW_REQUIRED`, and `BREAKING_CHANGE`.
- [workbook.py](file:///workspaces/Workora/workora-engine/src/workora_engine/schema/ism/workbook.py) — Pure-stdlib 5-sheet (+ hidden `_Metadata`) Excel export and hardened import.
- [service.py](file:///workspaces/Workora/workora-engine/src/workora_engine/schema/ism/service.py) — `IntelligentSchemaMappingService` orchestrator & E4/E5 integration bridge.

## 3. Security & Privacy Architecture
- **No external AI by default:** `policy.allow_external_ai=False`; external providers blocked with `SecurityError(UNSAFE_CONFIGURATION)` unless authorised.
- **Sample suppression:** `authorize_sample_values_for_ai=False` and `authorize_sample_values_in_workbook=False` by default; sensitive columns (`email`, `ssn`, `iban`, `salary`, etc.) are always suppressed.
- **Zero arbitrary execution:** No `eval()`, `exec()`, `compile()`, macros, or formula evaluation anywhere in ISM.
- **Tenant & path isolation:** `ACCESS_VIOLATION` on cross-tenant profile reads/overwrites; symlink-refused `persist_dir`; `resolve_safe_path()` confinement; `0o700` dirs / `0o600` atomic files.
