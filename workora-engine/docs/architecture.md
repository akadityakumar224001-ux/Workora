# Workora Engine Foundation Architecture

This document summarizes the implemented E1/E2 foundation boundaries. The full roadmap and cross-document reconciliation live in `WORKORA-ENGINE-IMPLEMENTATION-PLAN.md` at the repository root.

## Module Dependency Rules

Direction of imports must remain strictly acyclic:

- `core/version.py` → standard library only
- `core/logging.py` → standard library only
- `core/exceptions.py` → standard library + `core/logging.py` (for detail redaction)
- `core/security.py` → standard library + `core/exceptions.py`
- `core/status.py` → standard library + `core/exceptions.py`
- `core/config.py` → standard library + `core/exceptions.py` + `core/security.py`
- `core/models.py` → standard library + `core/exceptions.py` + `core/status.py` + `core/version.py`
- `storage/interfaces.py` → standard library + `core/models.py` + `core/status.py`
- `storage/local.py` → standard library + `core/*` + `storage/interfaces.py`
- `storage/metadata.py` → standard library + `core/*` + `storage/interfaces.py`
- `ingestion/*` → standard library + `core/*` + `storage/local.py`
- `schema/*` → standard library + `core/*` + `storage/local.py` + `ingestion/*`
- `services/data_processing/*` → standard library + `core/*` + `storage/local.py` + `ingestion/*` + `schema/*`
- `exceptions/models.py`, `exceptions/manager.py` → standard library + `core/*`
- `validation/*` → standard library + `core/*` + `exceptions/{models,manager}.py` + `ingestion/models.py` + `schema/models.py` + `services/data_processing/{models,dedup_models}.py`
- `exceptions/reports.py` → standard library + `core/*` + `exceptions/models.py` + `services/data_processing/{models,writers}.py` + `storage/local.py` + `validation/models.py`
- `processing/{models,pipeline,retry,checkpoints,resource_manager,execution,orchestrator}.py` → standard library + `core/*` + `storage/{interfaces,metadata}.py`
- `processing/data_processing_pipeline.py` → `processing/*` + `storage/local.py` + `ingestion/*` + `schema/*` + `services/data_processing/*` + `validation/*` + `exceptions/reports.py`
- `delivery/*` → standard library + `core/*` + `ingestion/hashing.py` + `storage/local.py`
- `operations/*` → standard library + `core/*` + `delivery/models.py` + `ingestion/hashing.py` + `processing/models.py` + `storage/{local,metadata}.py`
- `cli/main.py` → standard library + `core/*` + `delivery/*` + `exceptions/reports.py` + `ingestion/service.py` + `operations/*` + `processing/*` + `schema/*` + `services/data_processing/*` + `validation/*`

Future service engines (`services/data_processing`, `services/document_extraction`, `services/reporting`) must depend only on `core/`, shared pipeline modules, and `storage/interfaces.py` — never on `cli/` or web application code.

## Error Taxonomy vs. Data-Quality Exceptions

- `core/exceptions.py` holds Python **runtime exceptions** (`WorkoraError` subclasses ending in `Error`), classified into the 5 `WORKORA-ENGINE-001` categories (`INPUT`, `DATA`, `PROCESSING`, `INFRASTRUCTURE`, `SECURITY`) and mapped to `WORKORA-TECH-001` platform codes via `PLATFORM_ERROR_CODE_MAP`.
- `workora_engine/exceptions/` (Milestone E7) holds **record-level data-quality exception records**, lifecycle transition guards, operator-configured prioritisation, non-destructive correction suggestions, and atomic business-readable exception report publication (`exceptions/reports.py` stays separate from `exceptions/__init__.py` to preserve acyclic imports with `validation/*`).

## Storage & Metadata Abstractions

`storage/interfaces.py` defines `StorageBackend` and `MetadataStore` as `typing.Protocol` / `abc.ABC` contracts so execution logic stays decoupled from local filesystem + SQLite (initial implementation in E3/E9) and object storage + PostgreSQL (future cloud integration).

## Customer-Safe vs. Internal Output

- Operational logs and `WorkoraError.to_diagnostic_dict()` are internal only (and still redact sensitive keys/tokens).
- `WorkoraError.to_safe_dict()` exposes only `category`, `code`, `message` (the sanitised `customer_message`), `retryable`, `job_id`, and `execution_id` — no internal paths, details dicts, or stack traces.
