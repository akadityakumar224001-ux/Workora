# Workora Core Engine — End-to-End Test Catalogue

Complete map of the test pyramid (`181` passing tests across unit, integration, security, and E2E suites).

| Layer | File(s) | Coverage |
|---|---|---|
| **Unit — Core (E1/E2)** | `test_models.py`, `test_status.py`, `test_exceptions.py`, `test_config.py`, `test_logging.py`, `test_cli.py`, `test_storage_interfaces.py` | Immutable models, 14-state lifecycle, 5-category error guard, strict JSON config, log redaction, storage ABCs, CLI |
| **Unit — Ingestion (E3)** | `test_csv_ingestion.py`, `test_excel_ingestion.py`, `test_local_storage.py` | Encodings, BOM, delimiters, jagged/malformed CSV, XLSX/XLSM (no macro exec), merged/hidden/formula sheets, atomic storage |
| **Unit — Schema (E4)** | `test_schema_normalisation.py`, `test_type_inference.py`, `test_column_mapping.py`, `test_schema_comparison_drift.py` | Unicode normalisation, collision rules, leading-zero IDs, ambiguous dates, explainable mapping, overrides, drift |
| **Unit — Data Proc (E5/E6)** | `test_standardisation.py`, `test_transformation_rules.py`, `test_deduplication.py`, `test_reconciliation.py` | Exact `Decimal`, dates/tz, declarative rules, exact/key/conflict/repeat/fuzzy dedup, 1:1/1:N/N:1/N:M recon |
| **Unit — Quality (E7)** | `test_quality_rules.py`, `test_quality_scoring.py`, `test_exception_manager.py` | All 12 rule types, custom registry, re-normalised scoring, CRITICAL FAIL override, lifecycle, prioritisation, suggestions |
| **Unit — Orchestration (E8)** | `test_pipeline_dag_and_retry.py`, `test_checkpoints_and_metadata.py` | DAG/cycle checks, mandatory guards, 8-class error classification, seeded backoff, checkpoint tamper/drift, expiration, quotas |
| **Unit — Delivery (E9)** | `test_artifact_registry.py`, `test_delivery_packager_and_verify.py` | Registry CRUD/immutability/thread safety, discovery validation, deterministic packaging, ZIP safety, independent verification |
| **Unit — Operations (E10)** | `test_logging_metrics_diagnostics.py` | Traceability fields, expanded redaction, broken-stream safety, 5-class diagnosis, `MetricsCollector`, 10-check `diagnose` |
| **Integration (E3–E10)** | `test_ingestion_service.py`, `test_schema_profiling.py`, `test_consolidation_engine.py`, `test_e6_delivery_and_cli.py`, `test_quality_assessment_e7.py`, `test_pipeline_e8.py`, `test_delivery_e9.py`, `test_recovery_backup_and_cli_e10.py` | Multi-stage E3→E10 pipelines, rollback on `OSError(28)`, idempotency, recovery, cleanup, metadata backup/restore, CLI round-trips |
| **Security** | `tests/security/` + checks inside E3/E7/E9/E10/E11 | Path traversal, symlinks, zip bombs, XXE split-boundary DTDs, formula injection, executable extensions, log/report redaction |
| **E2E Acceptance (E11)** | `tests/e2e/test_e11_acceptance.py` | Scenarios A–E, G–I, 14-state lifecycle, exact Decimal totals, independent CSV/XLSX/ZIP verification, security, public facade |

## Progressive Benchmark Script (Scenario F)
Measured outside `pytest` to keep unit tests fast: `INGEST+PROFILE` at `10k`, `100k`, `500k`, and `1,000,000` rows (`0.38 MiB` peak ingest memory across all sizes; `7.92 MiB` sampled profiling peak) and `DEDUP_EXACT` at `10k` and `100k` rows.
