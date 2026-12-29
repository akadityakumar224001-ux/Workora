# WORKORA-ISM-004 — Mapping Profile & Schema Drift Specification

## 1. Reusable Mapping Profile (`MappingProfile`)
Contains: `profile_id`, `tenant_id`, `customer_ref`, `source_system`, `mapping_version`, `status`, `source_schema_fingerprint`, `order_insensitive_fingerprint`, `worksheet_name`, `approved_mappings`, `original_column_names`, `expected_types`, `business_descriptions`, `value_pattern_signatures`, creation/approval timestamps & actors, and `parent_profile_version`.

## 2. Profile Lifecycle (`ALLOWED_PROFILE_TRANSITIONS`)
- `DRAFT` → `PENDING_APPROVAL` | `APPROVED` | `DEPRECATED`
- `PENDING_APPROVAL` → `APPROVED` | `DRAFT` | `DEPRECATED`
- `APPROVED` → `SUPERSEDED` | `DEPRECATED`
- `SUPERSEDED` → `DEPRECATED`
- `DEPRECATED` → *(terminal)*

Approved, superseded, and deprecated versions are **immutable** (`CONFLICTING_SOURCE_VERSION` on overwrite). Promoting a new version marks the prior `APPROVED` version as `SUPERSEDED` while retaining full audit history.

## 3. Persistence & Restart Hydration (`MappingProfileStore`)
- Atomic `0o600` JSON snapshots under `<persist_dir>/registry/ism_profiles/<profile_id>_v<N>.json` (`0o700` dir).
- **Hydrates automatically from disk on initialization** (survives process restarts).
- Refuses symlink `persist_dir` (`PATH_TRAVERSAL_DETECTED`) and cross-tenant access (`ACCESS_VIOLATION`).

## 4. Schema Drift Detection (`assess_profile_drift`)
Compares incoming `DatasetSchema` + `ColumnDiscoveryRecord` snapshots against an approved `MappingProfile`:
- **`NO_CHANGE`** — Exact fingerprint + worksheet match (`profile_still_valid=True`, `requires_new_proposal=False`).
- **`MINOR_CHANGE`** — Reordered columns (matching `order_insensitive_fingerprint`) or new optional unmapped columns (`profile_still_valid=True`).
- **`REVIEW_REQUIRED`** — Potential renamed column, removed optional column, worksheet rename, compatible type shift, or value-pattern shift (`profile_still_valid=False`, `requires_new_proposal=True`).
- **`BREAKING_CHANGE`** — Removed **required** column or incompatible data-type change (`profile_still_valid=False`, `requires_new_proposal=True`).

Approved profiles are **never** mutated automatically when drift occurs.
