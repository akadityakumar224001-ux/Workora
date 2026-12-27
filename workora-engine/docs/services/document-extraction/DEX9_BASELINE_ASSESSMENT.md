# DEX-9 — Baseline Verification & Pre-Implementation Assessment

**Date:** 2026-12-27
**Milestone:** `DEX-9` — Structured Output Generation, Consolidation & Delivery Packaging

---

## 1. Existing Relevant Modules & Reusable Capabilities

| Module | Verified State | Reuse Decision |
|---|---|---|
| `delivery/registry.py` (`ArtifactRegistry`) | Verified | **Reused directly** — thread-safe atomic registry storing `ArtifactRecord`s, immutable `PackageRecord` versions, and delivery audit trail. Zero competing registry created. |
| `delivery/models.py` | Verified | **Reused directly** — `ArtifactRecord`, `ArtifactType`, `ArtifactValidationStatus`, `DeliveryReason`, `PackageRecord`, `PublicationStatus`, `RetentionPolicy`. |
| `delivery/packager.py` | Verified | **Reused directly** — `_is_safe_archive_entry`, `compute_content_tree_hash`, `_DETERMINISTIC_ZIP_DT`. |
| `services/data_processing/writers.py` | Verified | **Reused directly** — `sanitize_spreadsheet_cell`, `_col_letter`, `_is_finite_decimal_text`. Extended via a dedicated multi-sheet OOXML writer for DEX-9 (frozen header rows + sheet splitting + leading-zero text preservation). |
| `storage/local.py` (`LocalStorageBackend`) | Verified | **Reused directly** — isolated `0o700`/`0o600` directories/files, atomic `os.replace`, `resolve_safe_path`. |
| `core/models.py`, `core/exceptions.py`, `core/logging.py` | Verified | **Reused directly** — `canonical_sha256`, `utc_now`, `ErrorCode`, `LogContext`. |
| DEX-5..DEX-8 | Verified | Immutable `CanonicalInvoiceRecord`, `DocumentValidationReport`, `ReviewCase` / `get_derived_record()`, and `Dex8BatchRecord` / `get_validation_output()`. |

---

## 2. Baseline QA & Missing Capabilities

- **`pytest -q`:** `233 passed in 11.81s` (0 failures, 0 warnings).
- **`mypy --config-file pyproject.toml`:** `Success: no issues found in 121 source files` (`strict = true`).
- **`flake8 --max-line-length=100 src tests`:** `0` findings.
- **`bandit -r src -q`:** `0` High, `6` Medium (pre-existing E3 `B314`), `13` Low, `0` `#nosec`.
- **Missing capabilities to build in DEX-9:**
  1. Versioned invoice/line-item/tax/exception/processing-summary schemas + data dictionary (`dex9.v1`).
  2. Configurable delivery eligibility / release policy enforcement (`APPROVED_ONLY`, `APPROVED_WITH_WARNINGS`, `REVIEW_EXPORT`, `DIAGNOSTIC_EXPORT`).
  3. Multi-batch consolidation preserving currency separation (zero implicit FX), credit-note semantics, and full provenance.
  4. Streaming CSV (with optional BOM + delimiter/quoting), multi-sheet OOXML XLSX (frozen panes, column widths, auto-splitting), JSON, and streaming JSONL writers.
  5. Pre-publication round-trip integrity verification, deterministic ZIP packaging, immutable package versioning, and checksum-verified retrieval through `ArtifactRegistry`.
- **Parquet evaluation:** `pyarrow` / `fastparquet` are **not installed** in this pure-stdlib environment (`dependencies = []`). Parquet is deferred and not implemented.
- **Architectural inconsistencies noted:** None blocking; E5 `StreamingXlsxWriter` supports only 1 worksheet, so DEX-9 introduces a reusable multi-sheet OOXML writer reusing E5 helpers without breaking E5 callers.

---

## 3. Planned DEX-9 Modules

- `dex9_models.py` — Versioned schemas, release policies, `Dex9ExportConfig`, `DATA_DICTIONARY`, dataset bundle & manifest models.
- `dex9_consolidation.py` — Release eligibility classifier and multi-batch Decimal-safe consolidator.
- `dex9_writers.py` — Streaming CSV, multi-sheet XLSX (with auto-split), nested JSON, streaming JSONL, and business README writers.
- `dex9_packager.py` — Staged generation, full readback/integrity verification, deterministic ZIP creation, `ArtifactRegistry` publication, and checksum-verified retrieval.
