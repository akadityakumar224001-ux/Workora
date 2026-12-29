# Workora Engine (`workora-engine`)

Standalone, platform-independent Python foundation for the Workora managed business-processing engine.

> **Status:** Foundation + E3–E11 implemented and verified (`181` tests, zero external runtime dependencies).  
> **Not production-ready.** See [E11_PRODUCTION_READINESS_ASSESSMENT.md](docs/implementation/E11_PRODUCTION_READINESS_ASSESSMENT.md) for mandatory pre-production gates (`defusedxml`, malware/CVE scanning, Parquet/Polars, ACID metadata DB/object storage, controlled pilot).

## Scope

Implemented in this foundation:
- Package layout (`src/workora_engine/`) with zero external runtime dependencies.
- Validated job/execution/file identifiers and immutable core models (`core/models.py`).
- 14-state job lifecycle and transition enforcement (`core/status.py`).
- 5-category centralised error taxonomy with customer-safe serialization (`core/exceptions.py`).
- Strict JSON configuration validation (`core/config.py`, `config/engine.json`, `config/limits.json`).
- Structured JSON logging with recursive secret redaction (`core/logging.py`).
- Filename sanitisation, path-traversal guards, and isolated working directories (`core/security.py`).
- Provider-neutral `StorageBackend` and `MetadataStore` interfaces (`storage/interfaces.py`) plus isolated atomic `LocalStorageBackend` (`storage/local.py`).
- Reusable Milestone E3 file ingestion & validation engine (`ingestion/`): streaming SHA-256 hashing, content-based format detection, CSV encoding/delimiter/structure inspection, `iter_csv_chunks()`, `iter_excel_sheet_rows()`, hardened streaming XLSX/XLSM inspection (macros never executed), archive-bomb/XXE guards, 7-category validation results, duplicate-file detection, and partial-failure isolation.
- Reusable Milestone E4 schema discovery, profiling & column mapping engine (`schema/`): streaming column profiling (`SCHEMA_ONLY` / `SAMPLE` / `FULL`), exact vs. sampled vs. approximate stats, privacy-safe sample suppression, cautious type inference (preserving leading-zero IDs and ambiguous dates), deterministic order-sensitive/insensitive SHA-256 fingerprinting, Unicode normalisation with collision tracking, explainable multi-signal mapping with protected-concept guards & manual override audit trails, cross-file schema comparison, and versioned drift detection.
- Reusable Milestone E5 data standardisation & consolidation engine (`services/data_processing/`): exact `Decimal` standardisation, explicit date/timezone parsing, leading-zero preservation, declarative rule engine (zero `eval`/`exec`), multi-file/multi-worksheet vertical consolidation, unmapped-column retention policies, source lineage, formula-injection sanitisation, streaming CSV & disk-spooled XLSX writers, atomic staged publication, idempotency fingerprints, and record-count reconciliation.
- Reusable Milestone E6 deduplication & reconciliation engine (`services/data_processing/deduplication.py`, `reconciliation.py`, `e6_delivery.py`): O(N) exact SHA-256 hashing, composite business-key indexing, legitimate-repeat & conflict separation, blocked fuzzy probable-duplicate review flagging, explicit survivorship rules (default `RETAIN`, authorised `EXCLUDE`/`MERGE`), `Decimal`-safe 1:1 / 1:N / N:1 / explicit N:M reconciliation, currency/FX safeguards, atomic staged reports, and deterministic group IDs.
- Reusable Milestone E7 data quality assessment & exception reporting engine (`validation/`, `exceptions/`): 6 quality dimensions (`COMPLETENESS`, `VALIDITY`, `CONSISTENCY`, `UNIQUENESS`, `ACCURACY_INDICATOR`, `INTEGRITY`), 12 declarative rule types (including code-only `CustomValidatorRegistry`, zero config `eval`/`exec`), coverage-aware weighted scoring (CRITICAL failures always force `FAIL`), strict exception status lifecycle, explainable prioritisation, non-destructive correction suggestions, cross-module E3–E6 integration, privacy-safe masking (`expose_actual_values=False` by default), and atomic publication of 12 reports (+ optional XLSX).
- Reusable Milestone E8 pipeline orchestration & execution management (`processing/`, `storage/metadata.py`): 8-stage DAG coordinator wiring E1–E7, `StageStatus` + 14-state `JobStatus` lifecycle enforcement, thread-safe `LocalMetadataStore`, 8-class error classification, bounded exponential-backoff retry with deterministic optional jitter, SHA-256-sealed checkpoints, idempotency protection (4 scenarios), resource/concurrency gates, atomic `pipeline_manifest.json` + `execution_summary.json` publication, and retention-aware cleanup.
- Reusable Milestone E9 output packaging, delivery & artifact management (`delivery/`): thread-safe `ArtifactRegistry` (11 artifact types, immutable versions, audit log), E8 output discovery & format/safety validation (collision-safe unique `art_<16hex>` IDs), configurable `WORKORA_DELIVERY/` layout, `64 KiB` streaming copy & deterministic ZIP creation, non-self-referential `DELIVERY_MANIFEST.json`, business-friendly `README.txt`, independent `verify_delivery_package()`, safe publication/rollback, retrieval, and auditable dry-run/executed retention cleanup.
- Operational reliability, observability & recovery (`operations/`, hardened `core/logging.py`): traceability fields, `_SafeStreamHandler`, expanded sensitive redaction, `MetricsCollector`, 5-class `FailureDiagnosis`, read-only 10-check `diagnose`, `recover-scan`, symlink-safe `cleanup-orphans`, `ShutdownCoordinator`, and versioned metadata backup/verify/rollback-safe restore.
- P1.9.2 business persistence and P1.9.3 identity foundation (`application/`): private file-backed SQLite WAL with `synchronous=FULL`, explicit checksum-verified migrations, scoped idempotency, append-only audit/outbox, hash-bound recovery intents and verified online backups; provider-neutral issuer+subject identity mapping; injected identity-verifier and enrollment-policy contracts; revalidated organisation membership/capability authorization; guarded membership lifecycle and narrowly scoped operator suspension. Email is not an identity key or persisted field. No identity provider, login/session UI, public registration, invitation delivery or operator-grant provisioning authority is selected or integrated. Upload/scanning, request/offer workflows, engine execution, customer delivery and complete DB-plus-artifact recovery remain out of scope.
- Minimal CLI (`version`, `validate-config`, `statuses`, `ingest`, `consolidate`, `deduplicate`, `reconcile`, `assess-quality`, `run-pipeline`, `package-delivery`, `verify-package`, `diagnose`, `recover-scan`, `cleanup-orphans`, `backup-metadata`, `restore-metadata`).
- Unit, integration, and security tests (`tests/`).

Out of scope for this foundation:
- Provider integration, customer login/session management, public registration and invitation delivery; P1.9.3 provides provider-neutral verification and membership authorization contracts only.
- Customer-facing request workflows, secure upload/scanning, engine execution, authenticated delivery and pilot readiness.
- Complete operational backup/restore across SQLite, customer files, engine registries, artifacts and delivery journals; P1.9.2 verifies SQLite-only online snapshots.
- PDF & Invoice Extraction (`DOCUMENT_EXTRACTION`).
- Reports & Business Intelligence (`REPORTING_BI`).
- Customer-facing website, API, or cloud orchestration.

## Local Development

Requires Python 3.12+. From `workora-engine/`:

```bash
# Run tests
pytest

# Run static type checking
mypy

# Run CLI without editable install
PYTHONPATH=src python3 -m workora_engine version
PYTHONPATH=src python3 -m workora_engine validate-config --engine config/engine.json --limits config/limits.json
PYTHONPATH=src python3 -m workora_engine statuses
PYTHONPATH=src python3 -m workora_engine ingest --engine config/engine.json --limits config/limits.json sales.csv summary.xlsx
```

If installing into a dedicated virtual environment later:

```bash
pip install -e .
workora-engine version
```

Documentation:
- [docs/architecture.md](docs/architecture.md)
- [docs/ingestion.md](docs/ingestion.md) (Python API & CLI examples)
- [docs/schema-discovery.md](docs/schema-discovery.md) (E4 discovery, profiling, drift & examples)
- [docs/column-mapping.md](docs/column-mapping.md) (E4 normalisation, mapping & safety controls)
- [docs/consolidation.md](docs/consolidation.md) (E5 standardisation, consolidation, API & CLI examples)
- [docs/transformation-rules.md](docs/transformation-rules.md) (E5 declarative rules & lineage reference)
- [docs/deduplication-reconciliation.md](docs/deduplication-reconciliation.md) (E6 methodology, configs, outputs & CLI examples)
- [docs/data-quality-exceptions.md](docs/data-quality-exceptions.md) (E7 dimensions, scoring, rules, exceptions, outputs & benchmarks)
- [docs/pipeline-orchestration.md](docs/pipeline-orchestration.md) (E8 8-stage orchestration, retry, checkpoints, manifest & benchmarks)
- [docs/delivery-artifacts.md](docs/delivery-artifacts.md) (E9 registry, layout, manifest, verification, retention & benchmarks)
- [docs/operations/E10_OPERATIONAL_RUNBOOK.md](docs/operations/E10_OPERATIONAL_RUNBOOK.md) (E10 runbook)
- [docs/operations/E10_OPERATIONAL_READINESS_CHECKLIST.md](docs/operations/E10_OPERATIONAL_READINESS_CHECKLIST.md) (E10 readiness checklist)
- [docs/implementation/E10_BASELINE_ASSESSMENT.md](docs/implementation/E10_BASELINE_ASSESSMENT.md) & [E10_IMPLEMENTATION_REPORT.md](docs/implementation/E10_IMPLEMENTATION_REPORT.md)
- [docs/implementation/E11_PRODUCTION_READINESS_ASSESSMENT.md](docs/implementation/E11_PRODUCTION_READINESS_ASSESSMENT.md) & [E11_KNOWN_LIMITATIONS.md](docs/implementation/E11_KNOWN_LIMITATIONS.md)
- [docs/architecture/E11_INTEGRATION_CONTRACTS.md](docs/architecture/E11_INTEGRATION_CONTRACTS.md)
- [docs/operations/ENGINE_OPERATIONS_GUIDE.md](docs/operations/ENGINE_OPERATIONS_GUIDE.md)
- [docs/testing/END_TO_END_TEST_CATALOGUE.md](docs/testing/END_TO_END_TEST_CATALOGUE.md)
- [docs/error-handling.md](docs/error-handling.md)
- [docs/security.md](docs/security.md)
- [../WORKORA-ENGINE-IMPLEMENTATION-PLAN.md](../WORKORA-ENGINE-IMPLEMENTATION-PLAN.md)

## Configuration

Configuration files currently use strict JSON (`config/engine.json`, `config/limits.json`) so the foundation runs without external packages. Unknown keys, invalid bounds, booleans where numbers are expected, and unsafe paths fail fast before execution. YAML support will be added only after `PyYAML` is explicitly approved and pinned.

## Security Notes

- Treat all input files and filenames as untrusted.
- Never place real customer data in tests, `examples/`, or Git.
- Never expose `WorkoraError.to_diagnostic_dict()` or stack traces to customers; use `WorkoraError.to_safe_dict()`.
- Do not commit `.env` files or secrets; `.env.example` holds placeholders only.
