# Output Packaging, Delivery & Artifact Management (Milestone E9)

`workora_engine.delivery` transforms verified E8 execution outputs into organised, checksum-verified, versioned, retrievable delivery packages (`WORKORA_DELIVERY/` directories and streaming ZIP archives).

> **Status:** Implemented with zero external runtime dependencies (stdlib only).  
> **Not production-ready.** Durable SQLite/PostgreSQL metadata & backup/restore, cloud object storage, signed external download links, email delivery, and malware scanning remain out of scope / pending.

## 1. Architecture

| Module | Responsibility |
|---|---|
| `delivery/models.py` | Immutable contracts: `ArtifactType` (11 categories), `ArtifactValidationStatus`, `PublicationStatus`, `PackageFormat`, `DeliveryReason`, `RetentionPolicy`, `ArtifactRecord`, `DeliveryManifest`, `PackageRecord`, `PackageVerificationResult`, `CleanupReport`, `DeliveryResult` |
| `delivery/registry.py` | Thread-safe `ArtifactRegistry` (in-memory or atomic JSON persistence under `<workspace>/registry/`, `0700`/`0600`, immutable published versions, duplicate rejection, audit log) |
| `delivery/discovery.py` | Discovers outputs from E8 `pipeline_manifest.json`, validates format/extension/non-empty/limits/checksums, assigns unique `art_<16hex>` IDs (preventing E5/E6/E7 `execution_manifest` collisions), resolves filename collisions, enforces mandatory artifact types |
| `delivery/packager.py` | Streaming `64 KiB` copy + live SHA-256, business-friendly `README.txt`, non-self-referential `DELIVERY_MANIFEST.json`, deterministic incremental ZIP creation (fixed DOS timestamp `2020-01-01`), independent `verify_delivery_package()` |
| `delivery/service.py` | `DeliveryService` (staged build → independent verification → atomic publication → registration → retrieval → auditable dry-run/executed retention cleanup) and strict JSON `load_delivery_config()` |

## 2. Default Delivery Package Structure

```text
WORKORA_DELIVERY/
    README.txt
    DELIVERY_MANIFEST.json
    01_PRIMARY_OUTPUTS/         # consolidated_csv/xlsx, retained_records, merged_records
    02_QUALITY_REPORTS/         # overall_quality_summary, scorecard, dimension/column/rule reports, suggestions
    03_RECONCILIATION/          # reconciliation & deduplication summaries, results, unmatched, ambiguous, conflicts
    04_EXCEPTIONS/              # exception_register, critical_exceptions, rejected_records, review_required, exceptions
    05_AUDIT_AND_LINEAGE/       # lineage_audit, field_lineage, transformation_summary, integrity, manifests, summary
    06_SUPPORTING_FILES/
        additional_outputs/     # fallback supporting documents
```

Only artifacts present for the execution are included (no empty placeholder files). Colliding logical names such as E5/E6/E7 `execution_manifest`, `exceptions`, and `lineage_audit` are prefixed by stage slug and disambiguated deterministically (`<stem>_2.<ext>`).

## 3. Delivery Manifest & Checksum Design

`DELIVERY_MANIFEST.json` (`manifest_version = "1.0.0"`) records: `job_id`, `execution_id`, `package_id`, `package_version`, `version_number`, `delivery_reason`, `parent_package_id`, `created_at`, `pipeline_version`, `config_fingerprint`, `execution_status`, `artifacts` (each with `artifact_id`, `artifact_name`, `artifact_type`, `package_path`, `file_format`, `size_bytes`, `sha256`, `artifact_version`, `source_stage`, `record_count`), `quality_summary`, `exception_summary`, `warning_summary`, `content_tree_sha256`, and `validation_results`.

**No self-reference:** `content_tree_sha256` hashes the sorted list of `{"path", "sha256", "size_bytes"}` across all package files **excluding** `DELIVERY_MANIFEST.json` itself. `manifest_sha256` is tracked externally in `PackageRecord`.

## 4. Verification, Versioning & Publication

- **Independent verification (`verify_delivery_package`):** accepts either a directory or a ZIP archive. Rejects symlinks, `..`, absolute paths, drive letters, backslashes, dotfiles, missing/unexpected files, checksum/size mismatches, `content_tree_sha256` mismatch, and ZIP expansion above `max_package_bytes` (or ratio > `1000×` past `50 MB`).
- **Immutability & versioning:** published packages cannot be overwritten (`DUPLICATE_EXECUTION`). Re-publishing with `CORRECTED_DELIVERY` / `REPLACEMENT_ARTIFACT` creates `v<N+1>`, sets `parent_package_id`, marks the prior package `SUPERSEDED` with `replaced_by_package_id`, and leaves prior package files intact on disk.
- **Safe publication:** refuses non-completed E8 executions by default (`INVALID_STATE_TRANSITION`), stages in `tmp/<job_id>/<exec_id>/delivery_staging/<pkg_id>/`, verifies dir + ZIP before moving to `deliveries/<job_id>/<pkg_id>/v<N>/`, cleans staging & incomplete outputs on failure.
- **Retention cleanup (`run_cleanup`):** supports `dry_run=True/False`, skips unexpired items, skips `active_recovery_exec_ids`, protects `PUBLISHED` immutable versions when `protect_published_immutable=True`, removes expired `SUPERSEDED` packages and stale `tmp/` dirs idempotently, and logs every pass in `delivery_audit.json`.

## 5. CLI & Python API Examples

```bash
cd workora-engine

# Build and publish verified delivery package (dir + ZIP) from E8 manifest
PYTHONPATH=src python3 -m workora_engine package-delivery \
  --workspace /tmp/e8_demo_ws \
  --config config/delivery.example.json \
  --manifest-key outputs/<job_id>/<exec_id>/pipeline/pipeline_manifest.json \
  --reason ORIGINAL_EXECUTION

# Independently verify either directory or ZIP archive
PYTHONPATH=src python3 -m workora_engine verify-package \
  /tmp/e8_demo_ws/deliveries/<job_id>/<pkg_id>/v1/WORKORA_DELIVERY_<pkg_id>.zip
```

## 6. Synthetic Benchmarks

Measured on CPython `3.14.2`, Linux, `tracemalloc` active, `PackageFormat.BOTH` (directory + streaming ZIP + independent verification of both):

| Case | Artifacts | Raw MiB | ZIP KiB | Discovery + Hash (ms) | Pack + ZIP (ms) | Verify Both (ms) | Peak MiB |
|---|---:|---:|---:|---:|---:|---:|---:|
| `SMALL_2_FILES` | 2 | 0.00 | 1.9 | 5.3 | 18.1 | 7.4 | 0.59 |
| `MANY_100_FILES` | 100 | 0.09 | 27.4 | 178.0 | 460.5 | 156.8 | 0.92 |
| `LARGE_9MIB_CSV` | 2 | 9.73 | 31.0 | 13.0 | 112.7 | 40.1 | 0.65 |

Because both copying and ZIP writing/verification stream in `64 KiB` chunks, peak traced memory stayed under `1 MiB` even on the `9.73 MiB` CSV file (`321×` compression ratio).

## 7. Known Limitations

- `ArtifactRegistry` uses atomic JSON files (`<workspace>/registry/`); ACID SQLite/PostgreSQL storage and backup/restore remain pending.
- `DeliveryService` relies on `LocalStorageBackend` (`root_dir`, `resolve_internal_path`, `os.replace`); cloud object-storage adapter is not yet implemented.
- No public download links, email delivery, external sharing, or customer authentication (out of scope for E9).
- Highly compressed CSVs (>1000× ratio over 50 MB) may trigger the conservative ZIP ratio safeguard.
- ZIP archive timestamps are fixed at `2020-01-01 00:00:00` for deterministic entry headers; `DELIVERY_MANIFEST.json` still includes `created_at` so two runs at different timestamps differ only in manifest metadata.
