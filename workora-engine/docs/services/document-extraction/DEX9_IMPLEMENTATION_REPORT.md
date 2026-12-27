# DEX-9 — Implementation Report (`dex9.v1`)

**Milestone:** `DEX-9` — Structured Output Generation, Consolidation & Delivery Packaging
**Status:** **COMPLETE (versioned schemas, CSV/XLSX/JSON/JSONL, release policies, integrity verification & shared `ArtifactRegistry` publication)**
**Scope Boundaries Preserved:** Zero customer review UI/portal, zero public download links, zero email delivery, zero cloud storage migration, zero external sharing, zero billing/payments, zero Gmail/Outlook, zero PO/payment/statement reconciliation, zero new OCR/extraction/validation logic, zero autonomous AI approvals, zero Redis/Kubernetes/distributed workers, zero external runtime dependencies (`dependencies = []`). **Parquet is deferred (`pyarrow` not installed).**

---

## 1. Summary of Delivered Capabilities

1. **Delivery Eligibility & Release Policy (`dex9_consolidation.py`):**
   - Configurable policies: `APPROVED_ONLY`, `APPROVED_WITH_WARNINGS`, `REVIEW_EXPORT`, `DIAGNOSTIC_EXPORT`.
   - Explicit classifications (`EXTRACTED`, `VALIDATED`, `VALIDATED_WITH_WARNINGS`, `VALIDATION_FAILED`, `REVIEW_REQUIRED`, `HUMAN_REVIEWED`, `CORRECTED`, `APPROVED_FOR_RELEASE`, `REJECTED_OR_EXCLUDED`).
   - Never silently includes failed/rejected/unresolved-`CRITICAL` records in approved outputs and never silently discards excluded documents (every submitted doc appears in `processing_summary.csv`, excluded docs appear in `excluded_documents.csv`, review-pending docs appear in `review_required_invoices.csv`).
   - Review-completed cases require explicit `APPROVED`/`CLOSED` AND `ELIGIBLE_FOR_RELEASE_GATE` unless policy opts out.
2. **Versioned Canonical Output Schemas & Data Dictionary (`dex9_models.py`):**
   - Stable versioned schemas (`dex9.v1`, `dex9.manifest.v1`) across: `Invoice Summary` (23 cols), `Line Items` (16 cols), `Tax Details` (8 cols), `Exceptions` (11 cols), `Processing Summary` (12 cols), and `Data Dictionary` (10 cols, auto-generated for every field).
   - Preserves credit-note semantics and sign, preserves identifiers as text (leading zeros kept), uses exact `Decimal` strings, groups `currency_totals` strictly by `(invoice_type, currency)` (zero implicit FX), deduplicates `(batch_id, document_id, derived_document_id)`, and masks sensitive tax/bank IDs unless `include_sensitive_fields=True`.
3. **Output Format Writers (`dex9_writers.py`):**
   - **CSV:** Streaming UTF-8 / optional UTF-8-SIG BOM, configurable delimiter & quoting, spreadsheet formula-injection protection (reusing E5 `sanitize_spreadsheet_cell`), quota enforcement, reopen header + row-count check.
   - **XLSX:** Disk-spooled multi-worksheet OOXML workbook (`Invoice Summary`, `Line Items`, `Tax Details`, `Exceptions`, `Processing Summary`, `Data Dictionary`) with frozen header row (`<pane ySplit="1" state="frozen"/>`), readable column widths, **automatic sheet splitting** when exceeding `xlsx_max_rows_per_sheet`, exact `<v>` numeric cells for finite `Decimal`s, `inlineStr` for text/IDs (leading zeros preserved), formula-injection escaping, and ZIP/sheet reopen verification.
   - **JSON:** Structured nested output preserving `invoice -> line_items -> tax_entries`, `schema_version`, exact `Decimal` strings, ISO dates, and currency conventions.
   - **JSONL:** Bounded-memory streaming one-record-per-line NDJSON with `schema_version` envelope and atomic final move.
   - **README:** Plain business-language summary of counts, files, statuses, caveats, and warnings.
4. **Integrity Verification, Deterministic ZIP & Shared `ArtifactRegistry` (`dex9_packager.py`):**
   - Stages all outputs in isolated `.dex9_stage_*` directory (`0o700`), cleaned in `finally` on any error or interruption.
   - Pre-publication checks: duplicate primary invoice check, line-item FK integrity, tax-detail FK integrity, file existence/size/SHA-256 verification, and `zf.testzip()` ZIP archive integrity (reusing `_is_safe_archive_entry` & `_DETERMINISTIC_ZIP_DT` from `delivery/packager.py`).
   - Reuses shared `ArtifactRegistry` (`list_packages`, `register_artifact`, `register_package`, `get_package`, `get_artifact`) — never overwrites published package versions (allocates `v1`, `v2`, ...; marks parent `SUPERSEDED` while keeping it retrievable) and reuses existing published package idempotently when `(execution_id, content_tree_sha256)` matches.
   - `retrieve_verified_artifact(package_id, artifact_id, ...)` blocks cross-package IDs (`SecurityError`), rejects arbitrary filesystem paths, and verifies SHA-256 checksums before returning bytes.

---

## 2. Files Created & Modified

### Created Source Modules (`src/workora_engine/services/document_extraction/`)
- `dex9_models.py`
- `dex9_consolidation.py`
- `dex9_writers.py`
- `dex9_packager.py`

### Modified Source Files
- `src/workora_engine/services/document_extraction/__init__.py` (DEX-9 public exports).

### Created Tests
- `tests/integration/test_dex9_packaging_and_delivery.py`

### Created / Updated Documentation (`docs/services/document-extraction/`)
- `DEX9_BASELINE_ASSESSMENT.md`
- `DEX9_IMPLEMENTATION_REPORT.md`
- `DEX9_SCHEMAS_POLICIES_AND_FORMATS.md`
- `DEX9_TEST_CATALOGUE_AND_BENCHMARKS.md`
- Updated `DEX0_IMPLEMENTATION_ROADMAP.md` (marked DEX-9 complete).

---

## 3. Defects Found & Fixed During Verification

1. Replaced `registry.list_packages_for_job(...)` with actual `ArtifactRegistry.list_packages(job_id=...)` method.
2. Handled `ArtifactRecord | None` cleanly in reuse path and `retrieve_verified_artifact` for `mypy --strict`.
3. Narrowed `Dex9ExportConfig.csv_quoting` to `Literal[0, 1, 2, 3, 4, 5]` to match `csv.writer`.
4. Removed unused `Any` imports (`dex9_writers.py`, `dex9_packager.py`), unused `io` import (test), and unused `readme_sha` variable (`dex9_packager.py`).

---

## 4. Security, Privacy & QA Verification

- **Grep audit:** `0` `assert`, `0` `eval(`, `0` `exec(` across `dex9_*.py`.
- **`bandit -r src -q`:** `0` High, `6` Medium (pre-existing E3 `B314`), `14` Low (`13` pre-existing + `1` benign `B406` from `xml.sax.saxutils.escape` used strictly to escape output XML, identical to E5 `writers.py:16`), `0` `#nosec`, `46,461` LOC.
- **Formula-injection & leading-zero safety:** Verified in both CSV and XLSX exports.
- **Sensitive masking:** `vendor_identifier` / `buyer_identifier` / sensitive exception evidence masked by default (`include_sensitive_fields=False`). Zero invoice contents/bank details logged.
- **Original `Workora/` source docs:** All 6 SHA-256 checksums unchanged.
- **`pytest -q`:** `235 passed in 14.73s` (0 failures, 0 warnings; baseline before DEX-9 was `233 passed`).
- **`mypy --config-file pyproject.toml`:** `Success: no issues found in 125 source files` (`strict = true`).
- **`flake8 --max-line-length=100 src tests`:** `0` findings (exit 0).

---

## 5. Known Limitations & Issue Classification

- **High (upstream, unchanged):** DEX-3 offline OCR binaries (`tesseract`, `tessdata`, `pypdfium2`, `Pillow`) remain unavailable in this sandbox.
- **Medium:** **Parquet** deferred (`pyarrow` / `fastparquet` absent under `dependencies = []`).
- **Medium:** `write_json_nested` builds the nested JSON object in memory (capped by `max_output_bytes`); use `JSONL` / `CSV` for very large exports.
- **Medium:** No persistent database or cloud object storage adapter yet; local `LocalStorageBackend` + JSON `ArtifactRegistry` only.
- **Low:** Not described as production-ready — validated solely on synthetic invoice batches in an offline sandbox.

---

## 6. Recommended Next Milestone

**DEX-10 — Reliability, Performance & Per-Document Recovery Hardening** (persistent registry/batch-metadata recovery, disk-pressure & interrupted-write failure-injection expansion, bounded-memory stress tests, and end-to-end pipeline CLI integration). Stopping here pending explicit approval before starting **DEX-10**.
