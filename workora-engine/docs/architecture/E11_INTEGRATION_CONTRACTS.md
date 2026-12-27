# Workora Core Engine — E11 Integration Contracts

This document defines the verified module boundaries, data contracts, identifiers, error structures, and storage conventions across E1–E10.

## 1. Identifier & Timestamp Formats

| Identifier / Field | Format | Enforced In |
|---|---|---|
| `JobId` | `job_<32 lowercase hex>` | `core/models.py` |
| `ExecutionId` | `exec_<32 lowercase hex>` | `core/models.py` |
| `FileId` | `file_<32 lowercase hex>` | `core/models.py` |
| `artifact_id` (E9 registry) | `art_<16 lowercase hex>` (SHA-256 of `execution_id`, `storage_key`, `package_version`) | `delivery/discovery.py` |
| `package_id` | `pkg_<16 lowercase hex>` | `delivery/service.py` |
| `exception_id` | `exc_<16 lowercase hex>` | `exceptions/manager.py` |
| `backup_id` | `bkp_<YYYYMMDDTHHMMSSZ>_<8 hex>` | `operations/backup.py` |
| Timestamps | Timezone-aware UTC ISO-8601 (`utc_now()`) | All modules |
| Checksums | 64-char lowercase SHA-256 hex digest | All modules |

## 2. Acyclic Package Dependency Graph

```text
core/version.py
  └─ core/logging.py
       └─ core/exceptions.py
            ├─ core/security.py
            ├─ core/status.py
            ├─ core/config.py
            └─ core/models.py
                 ├─ storage/interfaces.py
                 │    ├─ storage/local.py
                 │    └─ storage/metadata.py
                 ├─ ingestion/*
                 │    └─ schema/*
                 │         └─ services/data_processing/*
                 ├─ exceptions/{models,manager}.py
                 │    └─ validation/*
                 │         └─ exceptions/reports.py
                 ├─ processing/* (orchestrator uses abstract StorageBackend/MetadataStore)
                 ├─ delivery/*
                 ├─ operations/*
                 ├─ cli/main.py
                 └─ __init__.py (stable public API facade)
```

## 3. Shared Cross-Module Contracts

- **Status Lifecycle:** 14 `JobStatus` states (`core/status.py`), strictly enforced via `validate_transition()`. Terminal states (`INPUT_REJECTED`, `COMPLETED`, `COMPLETED_WITH_WARNINGS`, `FAILED`, `CANCELLED`, `EXPIRED`) allow zero outgoing transitions.
- **Error Taxonomy:** 5 `ErrorCategory` subclasses (`InputError`, `DataError`, `ProcessingError`, `InfrastructureError`, `SecurityError`) validated at construction against `ERROR_CODE_CATEGORY_MAP`. Customer payloads expose only `to_safe_dict()`.
- **Financial Precision:** `Decimal` exclusively across E4 profiling summaries, E5 standardisation/derivation, E6 reconciliation & variances, and E7 range/cross-field comparisons. Binary `float` is forbidden for monetary matching/sums.
- **Lineage Preservation:** E3 SHA-256 + `FileId` → E4 `DatasetSchema` + `MappingReport` → E5 `FieldLineageEntry` + lineage columns → E6 `SourceRecord` + `group_id` → E7 `DataQualityException.source_record_ref` → E8 `pipeline_manifest.json` → E9 `DELIVERY_MANIFEST.json`.
- **Idempotency & Versioning:** E8 `PipelineConfig.to_canonical_dict()` fingerprints processing semantics only (excluding submission/retention flags). E9 `DELIVERY_MANIFEST.json` excludes itself from `content_tree_sha256` (zero self-reference).
- **Resolved Integration Defect:** E5/E6/E7 all emit `artifact_id="execution_manifest"`; E8 `orchestrator.py` now disambiguates duplicate `out_hashes` keys with `:<storage_key>`, and E9 discovery assigns unique `art_<16hex>` IDs keyed by `(execution_id, storage_key, package_version)`.
