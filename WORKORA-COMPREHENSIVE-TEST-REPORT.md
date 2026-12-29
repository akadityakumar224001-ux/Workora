# WORKORA — Comprehensive Engine Testing & Validation Report

**Date:** 2026-12-28  
**Scope:** Independent testing and validation of Workora's Shared Core Engine (`E1`–`E11`), Data Processing & Consolidation Engine, PDF & Invoice Extraction Engine (`DEX-0`–`DEX-11`), and Reports & Business Intelligence Engine (`RBI-0`–`RBI-12`).  
**Type:** Validation & assessment only — **no new features or milestones started**, **no production source files modified**, **no destructive changes**.

---

## 1. Repository & Environment Details

| Item | Value |
| --- | --- |
| Workspace | `/workspaces/Workora` (`workora-engine/` `0.1.0`) |
| Git HEAD | `4d532ee` (`main`, `origin/main`) |
| Uncommitted local work | `RBI-6`–`RBI-12` files + `operations/backup.py` & `services/reporting/__init__.py` (plus new `test_data/` & this report) |
| Python | `3.14.2` |
| Runtime Dependencies | `dependencies = []` (pure stdlib in [pyproject.toml](file:///workspaces/Workora/workora-engine/pyproject.toml)) |
| Host Resources | `2` vCPU, `7.8 GiB` RAM (`5.1 GiB` available), `18 GiB` free disk |
| Tools Available | `pytest 9.2.0`, `flake8`, `mypy`, `bandit` |
| Tools / Binaries Absent | `ruff`, `tesseract`, `pdftoppm`, `gs`, `openpyxl`, `pandas`, `pyarrow`, `polars`, `pypdf`, `reportlab`, `Pillow`, `pip-audit` |
| Installed (Undeclared) Host Packages | `defusedxml 0.7.1`, `PyYAML 6.0.3`, `psutil 7.2.2` |
| Original Docs Integrity (`Workora/`) | All 6 files verified byte-unchanged via `sha256sum` (`WORKORA-PRD-001` missing; `WORKORA-OPS-001` duplicates `Workora - Product Idea.txt`) |
| Empty Folder Noted | `/workspaces/Workora/Service Engine 2 - PDF & Invoice Extraction/` exists but is empty |

---

## 2. Test Commands Executed

```bash
# Baseline test suite
cd /workspaces/Workora/workora-engine && PYTHONPATH=src pytest -v --tb=short

# Linting, strict typing, security scan
cd /workspaces/Workora/workora-engine && flake8 --max-line-length=100 src tests
cd /workspaces/Workora/workora-engine && mypy --config-file pyproject.toml
cd /workspaces/Workora/workora-engine && bandit -r src -q -f csv

# Synthetic data generation & validation harnesses (zero real customer data)
python3 /workspaces/Workora/test_data/generate_synthetic_data.py
python3 /workspaces/Workora/test_data/run_comprehensive_validation.py
python3 /workspaces/Workora/test_data/run_benchmarks.py

# Original documentation checksum verification
sha256sum /workspaces/Workora/Workora/*
```

---

## 3. Baseline Results (Step 2)

| Check | Result | Pre-existing Issues / Notes |
| --- | --- | --- |
| `pytest -v --tb=short` | **`314 passed in 26.31s`** (0 failed, 0 skipped) | Intermittent `DEF-RBI11-011` flake in `test_dex9_packaging_and_delivery.py` did **not** reproduce on this run |
| `flake8 --max-line-length=100 src tests` | **Exit `0` (`FLAKE8_OK`)** | 0 findings |
| `mypy --config-file pyproject.toml` | **Exit `0` (`MYPY_OK`)** | `Success: no issues found in 176 source files` (`strict = true`) |
| `bandit -r src -q -f csv` | **Exit `1`** | **`0 HIGH`**, **`6 MEDIUM`** (`B314` stdlib `xml.etree.ElementTree` in `detector.py` + `excel_reader.py`), **`14 LOW`** (`6` false-positive `B105` enum strings, `2` `B405`, `2` `B406` `saxutils.escape`, `1` `B404`, `3` `B603` `subprocess` with `shell=False` in `ocr_adapters.py`). `0` `#nosec` suppressions (`ocr_adapters.py` uses `# noqa: S404`/`S603`). |

---

## 4. Synthetic Test Data Directory (Step 3)

Created cleanly under [/workspaces/Workora/test_data/](file:///workspaces/Workora/test_data/) (100% synthetic, deterministic, reproducible via [generate_synthetic_data.py](file:///workspaces/Workora/test_data/generate_synthetic_data.py)):

- **`csv/`:** `sales_valid_jan_feb.csv`, `sales_dirty_mixed.csv` (duplicate, conflict, invalid date, missing ID, invalid amount, formula-injection cell `=CMD|'/C calc'!A0`), `sales_bom_semicolon.csv` (UTF-8-SIG BOM + `;`), `ops_metrics.csv` (missing cost).
- **`excel/`:** `finance_gl_multisheet.xlsx` (visible `GL_Entries` + `Accounts`, hidden `Internal_Notes`, merged range `A1:E1`, uncached formula `SUM(D3:D6)`), `corrupt_workbook.xlsx`, `macro_workbook.xlsm` (`vbaProject.bin`, never executed), `xxe_malicious.xlsx` (`<!DOCTYPE>` / `<!ENTITY>`).
- **`json/`:** `finance_events.json`, `sales_stream.jsonl`, `malformed_mixed.jsonl` (broken JSON + `NaN`), `deep_nested.json` (40 levels), `fake_parquet.parquet` (`PAR1` magic).
- **`documents/`:** `invoice_clean_gbp.pdf`, `credit_note_gbp.pdf`, `debit_note_gbp.pdf`, `invoice_eur.pdf`, `invoice_missing_total.pdf`, `invoice_corrupt.pdf`, `invoice_active_js.pdf` (`/OpenAction /JavaScript`), `invoice_encrypted.pdf`, `scanned_invoice_sample.png`, `scanned_invoice_multipage.tiff` (2 frames), `scanned_invoice_pdf_no_text.pdf`, `fake_invoice.jpg` (`MZ` executable bytes).
- **`expected/`:** [ground_truth.json](file:///workspaces/Workora/test_data/expected/ground_truth.json) (independently calculated exact `Decimal` totals & SHA-256 hashes).
- **Results:** [validation_results.json](file:///workspaces/Workora/test_data/validation_results.json) & [benchmark_results.json](file:///workspaces/Workora/test_data/benchmark_results.json).

*Note on scanned OCR samples:* Because `tesseract`, `tessdata`, `pypdfium2`, and `Pillow` are absent in this offline environment, PNG/TIFF/empty-PDF samples were validated through **DEX-1 ingestion**, **DEX-2 routing**, and **`TesseractOcrEngine` availability error handling** — **NOT** live OCR text extraction.

---

## 5. Individual Engine Validation Results (Step 4)

All 16 checks in [run_comprehensive_validation.py](file:///workspaces/Workora/test_data/run_comprehensive_validation.py) executed cleanly (`16 passed, 0 failed`).

### 5.1 Shared Core Engine (`E1`/`E2`/`E10`)
- **`config_and_cli` (`PASS`):** `version` CLI returned `0.1.0`; `validate-config` passed for `config/engine.json` + `config/limits.json`; unknown JSON key rejected with `CONFIGURATION_ERROR`.
- **`lifecycle_and_safe_errors` (`PASS`):** `CREATED -> VALIDATING_INPUT` permitted; terminal `COMPLETED -> RUNNING` blocked; `SecurityError.to_safe_dict()` strips internal paths (`/etc/shadow`) while `to_diagnostic_dict()` retains them.
- **`storage_perms_and_atomicity` (`PASS`):** `LocalStorageBackend` enforced `0o700` dirs / `0o600` files and round-tripped payloads atomically.

### 5.2 Data Processing & Consolidation Engine (`E3`–`E9`)
- **`e3_ingestion_matrix` (`PASS`):**
  - `sales_valid_jan_feb.csv` → `ELIGIBLE` (`csv`, `,`)
  - `sales_bom_semicolon.csv` → `ELIGIBLE` (`csv`, `utf-8-sig`, `has_bom=True`, `;`)
  - `finance_gl_multisheet.xlsx` → `ELIGIBLE_WITH_WARNINGS` (detected `Internal_Notes` `state="hidden"`, `GL_Entries` `merged=1`, `formulas=1`, `uncached_formulas=1`)
  - `macro_workbook.xlsm` → `ELIGIBLE_WITH_WARNINGS` (`has_macros=True`, never executed)
  - `corrupt_workbook.xlsx` & `xxe_malicious.xlsx` → `REJECTED`
- **`e4_schema_and_leading_zeros` (`PASS`):** Leading-zero `txn_id` (`000101`…) inferred as `IDENTIFIER` (never numeric); `posting_date`/`date` inferred as `DATE`; `qty` as `INTEGER`; `unit_price`/`amount` as `DECIMAL`.
- **`e6_dedup_and_reconcile` (`PASS`):** Correctly distinguished `BUSINESS_KEY_DUPLICATE` (row 2 differed in `note`) vs `EXACT_DUPLICATE` (`1` when `ignore_columns=("note",)`), flagged `CONFLICTING_DUPLICATE` (`1`) and `AMBIGUOUS` (`1` missing key); `Decimal` `0.10 == 0.100` reconciled `ok=True`.

### 5.3 PDF & Invoice Extraction Engine (`DEX-1`–`DEX-10`)
- **`dex_ingestion_and_ocr_routing` (`PASS`):**
  - Clean PDFs accepted (`ACCEPTED`).
  - `invoice_corrupt.pdf` → `QUARANTINED` (`CORRUPTED_FILE`); `invoice_active_js.pdf` → `QUARANTINED` (`ACTIVE_CONTENT_DETECTED`); `invoice_encrypted.pdf` → `QUARANTINED` (`PDF_ENCRYPTED`); `fake_invoice.jpg` → `QUARANTINED` (`INVALID_FILE_SIGNATURE`).
  - `scanned_invoice_sample.png` & `scanned_invoice_multipage.tiff` → `ACCEPTED_WITH_WARNINGS` (`eligible=True`).
  - `scanned_invoice_pdf_no_text.pdf` → DEX-2 classified page as `BLANK_OR_EMPTY` (empty content stream with zero raster XObjects).
  - `TesseractOcrEngine().is_available()` → **`False`**, `get_version()` raises `OCR_ENGINE_UNAVAILABLE`.
- **`dex_batch_extract_validate` (`PASS`):** Batch status `PARTIALLY_COMPLETED`:
  - `invoice_clean_gbp.pdf` → `COMPLETED` / `INVOICE` / `PASS`
  - `credit_note_gbp.pdf` → `COMPLETED_WITH_WARNINGS` / **`CREDIT_NOTE`** / `PASS_WITH_WARNINGS` *(confirms `DEF-001` fix holds!)*
  - `debit_note_gbp.pdf` → `COMPLETED` / **`DEBIT_NOTE`** / `PASS`
  - `invoice_eur.pdf` → `COMPLETED` / `INVOICE` / `PASS`
  - `invoice_missing_total.pdf` → `REVIEW_REQUIRED` / `INVOICE` / `FAILED`

### 5.4 Reports & Business Intelligence Engine (`RBI-1`–`RBI-12`)
- **`rbi_ingestion_formats_matrix` (`PASS`):** CSV, JSON, JSONL → `ACCEPTED`; multi-sheet XLSX → `ACCEPTED_WITH_WARNINGS`; `malformed_mixed.jsonl` → `REJECTED` (`JSONL_PARSE_ERROR` ×2); `deep_nested.json` → `REJECTED` (`RESOURCE_LIMIT_EXCEEDED`); `fake_parquet.parquet` → `REJECTED` (`UNSUPPORTED_FORMAT`). `ops_metrics.csv` profiling reported `cost` `null_token_count=1` (matches ground truth).
- **`rbi_calculations_vs_ground_truth` (`PASS`):** Exact `Decimal` match across Jan, Feb, diff, overall, and all 4 regions (see §9).

---

## 6. Cross-Engine Integration Results (Step 5)

| Path | Result | Verified Evidence |
| --- | --- | --- |
| **Data Processing (`E5` `StreamingCsvWriter`) → `RBI-1`** | **PASS** | `6` rows written with formula-injection escaping, leading zero `000101` preserved, exact SHA-256 lineage match in `RBI-1`, total `1322.50 == 1322.50` |
| **Document Extraction (`DEX-1`..`6` → `DEX-9` CSV) → `RBI-1`** | **PASS** | `DEX-9` `01_PRIMARY_OUTPUTS/invoice_summary.csv` (`4` rows, stored under extensionless internal key `..._invoice_summary_csv`) was **detected as `csv` by content inspection** in `RBI-1` (`ACCEPTED`); strict currency separation verified: GBP net `156.00` (expected `156.00`), EUR `238.00` (expected `238.00`) |
| **Source-to-Report + Calc/Recon + Exports + Dashboards + Recurring** | **PASS** | Verified in baseline `tests/e2e/test_rbi12_acceptance.py` (Scenarios 1–4) |

*Note on unsupported/missing integration paths:* No turnkey single CLI command connects `DEX-8` directly to `RBI-1` (Python API / artifact handoff only); `DEX-8` lacks a typed `get_extraction_output()` accessor (`DEF-005`).

---

## 7. Failure & Recovery Results (Step 6)

| Scenario | Result | Observed Behaviour |
| --- | --- | --- |
| Checksum mismatch (`expected_sha256="0"*64` in `DEX-1`) | **PASS** | `QUARANTINED`, `eligible_for_processing=False`, `error_codes=["HASH_MISMATCH"]` |
| Cooperative cancellation (`RBI-6` `cancel_check`) | **PASS** | Returned `FAILED` + `ReleaseEligibility.BLOCKED` |
| Corrupt backup ZIP (`verify_backup()`) | **PASS** | Detected and rejected (`ok=False`) |
| Permanent storage error (`DISK_FULL` in `RBI-10`) | **PASS** | Failed fast on attempt `1` (correctly non-retryable), status `FAILED`; resumed cleanly to `COMPLETED` once fixed |
| **Restart state hydration (`RecurringExecutionService`)** | **Confirmed Open Gap** | Fresh instance created against same `persist_dir` returned **`restarted_hydrated_executions = 0`** (live confirmation of **`DEF-RBI11-006`**) |
| Stage failure injection, transient retries, staging cleanup, backup/restore | **PASS** | Verified in baseline `test_e11_acceptance.py`, `test_dex10_reliability_and_recovery.py`, `test_rbi11_hardening_and_recovery.py`, `test_rbi12_acceptance.py` |

---

## 8. Security Validation Results (Step 8)

| Control | Result | Details |
| --- | --- | --- |
| Path traversal (`../`, `/etc/passwd`, `\`, NUL, `CON.csv`) | **PASS** | All 5 blocked with `PATH_TRAVERSAL_DETECTED` |
| Symlink storage root | **PASS** | Refused with `PATH_TRAVERSAL_DETECTED` |
| ZIP slip (`../../evil.txt` inside `.xlsx`) | **PASS** | `REJECTED` by E3 `ingest_files()` |
| XXE (`<!DOCTYPE>` / `<!ENTITY>` inside `.xlsx`) | **PASS** | `REJECTED` by E3 `ingest_files()` |
| Active PDF (`/OpenAction /JavaScript`) & encrypted PDF | **PASS** | `QUARANTINED` (`ACTIVE_CONTENT_DETECTED`, `PDF_ENCRYPTED`) |
| Disguised executable (`MZ` bytes as `.jpg`) | **PASS** | `QUARANTINED` (`INVALID_FILE_SIGNATURE`) |
| Formula injection (`=CMD`, `+1+1`, `-2+3`, `@SUM`) | **PASS** | All escaped with leading `'` by `sanitize_spreadsheet_cell()` |
| Unsafe execution AST scan (entire `src/`) | **PASS** | **0** hits for `eval`, `exec`, `compile`, `.system`, or `pickle` |
| Secret redaction (`password`, `iban`, `Bearer`) | **PASS** | All masked as `[REDACTED]` |
| Cross-tenant IDOR (`TemplateRegistry` tenant A vs B) | **PASS** | Blocked with `ACCESS_VIOLATION` |
| Local permissions | **PASS** | `0o700` directories, `0o600` files |
| Static analysis (`bandit`) | **Partial** | `0 HIGH`, `6 MEDIUM` (`B314` stdlib XML — `defusedxml` undeclared in `pyproject.toml`), `14 LOW` |
| External security assurance | **Untested** | No malware scanner, `pip-audit`, or third-party penetration test executed |

---

## 9. Live Performance Benchmarks (Step 7)

Measured live via [run_benchmarks.py](file:///workspaces/Workora/test_data/run_benchmarks.py) (Python `3.14.2`, `tracemalloc` Python heap, 2 vCPU / 7.8 GiB RAM):

| Benchmark | Rows | Input / Output Size | Duration (s) | Throughput (rows/s) | Peak Heap (MB) | Ground-Truth Check |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `E3_streaming_csv_read` | 10,000 | `0.30 MB` in | `0.058` | `171,615` | `2.89` | `10,000` rows |
| `E3_streaming_csv_read` | 100,000 | `3.00 MB` in | `0.516` | `193,813` | `5.63` | `100,000` rows |
| `E3_streaming_csv_read` | 500,000 | `14.98 MB` in | `5.248` | `95,265` | `5.63` | `500,000` rows |
| `E3_streaming_csv_read` | **1,000,000** | **`29.96 MB` in** | **`5.237`** | **`190,944`** | **`5.63`** | `1,000,000` rows |
| `RBI8_streaming_csv_export` | 10,000 | `0.29 MB` out | `0.131` | `76,200` | `0.38` | `10,000` rows |
| `RBI8_streaming_csv_export` | 100,000 | `2.90 MB` out | `1.364` | `73,323` | `0.38` | `100,000` rows |
| `RBI8_streaming_csv_export` | 500,000 | `14.51 MB` out | `6.972` | `71,719` | `0.38` | `500,000` rows |
| `RBI8_streaming_csv_export` | **1,000,000** | **`29.01 MB` out** | **`13.954`** | **`71,665`** | **`0.38`** | `1,000,000` rows |
| `RBI5_decimal_sum_4_regions` | 10,000 | — | `0.342` | `29,250` | `3.07` | `507500.00` (exact) |
| `RBI5_decimal_sum_4_regions` | 100,000 | — | `3.583` | `27,912` | `30.53` | `5075000.00` (exact) |
| `RBI5_decimal_sum_4_regions` | 500,000 | — | `18.595` | `26,889` | `152.91` | `25375000.00` (exact) |
| `RBI6_hash_match_decimal_recon` | 10,000 / side | — | `0.818` | — | `9.99` | `RECONCILED` |
| `RBI6_hash_match_decimal_recon` | 100,000 / side | — | `9.028` | — | `104.48` | `RECONCILED` |

*Notes:* Streaming CSV read & export stay flat at constant memory (`5.63 MB` / `0.38 MB`) through **1,000,000 rows**. `RBI-5` and `RBI-6` scale linearly in RAM (`~306 MB` at 1M and `~104 MB` at 100k/side respectively) — **500k/1M `RBI-6` and 1M `RBI-5` were not re-run in this script** to keep runtime brisk (prior `RBI-11` measurements: `RBI-5` 1M `66.172s` / `306.03 MB`; `RBI-6` 1M/side `147.044s` / `1,348.20 MB`).

---

## 10. Expected vs Actual Results (Exact Ground Truth)

| Dataset / Check | Metric | Expected | Actual | Match |
| --- | --- | ---: | ---: | --- |
| `sales_valid_jan_feb.csv` | Jan 2026 (INR) | `420.75` | `420.75` | Exact |
| `sales_valid_jan_feb.csv` | Feb 2026 (INR) | `901.75` | `901.75` | Exact |
| `sales_valid_jan_feb.csv` | Feb − Jan (INR) | `481.00` | `481.00` | Exact |
| `sales_valid_jan_feb.csv` | Overall (INR) | `1322.50` | `1322.50` | Exact |
| `sales_valid_jan_feb.csv` | Regional breakdown | `E:120.00 / N:600.95 / S:501.05 / W:100.50` | `E:120.00 / N:600.95 / S:501.05 / W:100.50` | Exact |
| `ops_metrics.csv` | Missing `cost` count | `1` | `1` | Exact |
| `finance_gl_multisheet.xlsx` | Hidden/merged/uncached formula | `Internal_Notes` hidden, merged≥1, uncached≥1 | `hidden`, `merged=1`, `uncached=1` | Exact |
| `DEX-9 -> RBI-1` (4 docs) | GBP net (Inv + CN + DN) | `156.00` | `156.00` | Exact |
| `DEX-9 -> RBI-1` (4 docs) | EUR total | `238.00` | `238.00` | Exact |
| Benchmark `RBI-5` 500K | Exact `Decimal` SUM | `25375000.00` | `25375000.00` | Exact |

---

## 11. Unified Defect Register (Fixed & Outstanding)

No new `CRITICAL` or `HIGH` defects were discovered during this validation run.

| ID | Severity | Engine / Area | Status | Summary |
| --- | --- | --- | --- | --- |
| `DEX-DEF-001` | **HIGH** | DEX-4 `classifier.py` | **FIXED** (re-verified) | Credit/debit notes with `"Invoice No:"` previously misclassified as `INVOICE` |
| `DEF-RBI11-001..004` | **HIGH** | RBI registries/services | **FIXED** (`RBI-11`) | `DataError` + `CONFIGURATION_ERROR` mismatches fixed to `ProcessingError` |
| `DEX-DEF-002` | **HIGH** | DEX-3 `ocr_adapters.py` | **OPEN (Pilot Blocker for OCR)** | Live OCR & PDF-render binaries (`tesseract`, `tessdata`, `pypdfium2`, `Pillow`) absent offline |
| `DEX-DEF-003` | **MEDIUM** | DEX-7 / DEX-8 | **OPEN** | Batch registry & review store are in-memory (no ACID DB adapter) |
| `DEX-DEF-004` | **MEDIUM** | `cli/main.py` | **OPEN** | No `extract-documents` CLI subcommand for DEX batch workflows |
| `DEX-DEF-005` | **MEDIUM** | DEX-8 `dex8_orchestrator.py` | **OPEN** | Missing typed `get_extraction_output()` handoff accessor |
| `DEX-DEF-006` | **MEDIUM** | E10 `operations/backup.py` | **OPEN** | Backup omits `dex8cp_*` checkpoints and raw `inputs/` / data blobs |
| `DEX-DEF-007` | **MEDIUM** | DEX-9 `dex9_writers.py` | **OPEN (deferred)** | Parquet unimplemented; `write_json_nested()` builds payload in RAM |
| `DEX-DEF-008` | **MEDIUM** | DEX-2 `stdlib_pdf_parser.py` | **OPEN** | Pure-stdlib PDF parser lacks `/ObjStm`, `/Type /XRef`, CFF/Type3 glyphs |
| `DEF-RBI11-005` | **MEDIUM** | E10 `operations/backup.py` | **FIXED** (`RBI-11`) | Added `reports/` & `dashboards/` `manifest.json` coverage |
| `DEF-RBI11-006` | **MEDIUM** | RBI registries & `RecurringExecutionService` | **OPEN (re-verified live)** | `0o600` JSON snapshots written, but restart returns `0` hydrated executions |
| `DEF-RBI11-007` | **MEDIUM** | RBI-6 `reconciliation_matching.py` | **OPEN** | Holds match entries in RAM (`104.48 MB` @ 100k/side; `1.35 GB` @ 1M/side) |
| `DEF-RBI11-008` | **MEDIUM** | RBI-5 `calc_service.py` | **OPEN** | Retains per-group row lists (`152.91 MB` @ 500k; `306 MB` @ 1M) |
| `CORE-XML` | **MEDIUM** | E3 `detector.py`, `excel_reader.py` | **OPEN** | 6 Bandit `B314` findings; guarded by `BoundedXmlStream` pending `defusedxml` pin |
| `DEF-RBI11-009` | **LOW** | RBI-8 `report_renderers.py`, `report_pdf.py` | **OPEN** | Minimal pure-stdlib OOXML/PDF styling (no auto-filters, Unicode fonts, or charts) |
| `DEX-DEF-009` | **LOW** | DEX-5 `dex5_pipeline.py` | **OPEN** | No authorised real-world labelled vendor invoice accuracy corpus measured |
| `DEX-DEF-010` | **LOW** | `pyproject.toml` | **OPEN** | `defusedxml` / `PyYAML` undeclared; `ruff`, `hypothesis`, `pip-audit` absent |
| `DEF-RBI11-011` | **LOW** | `test_dex9_packaging_and_delivery.py` | **OPEN (pre-existing)** | Intermittent `reused_existing=False` flake (did not reproduce in this run) |
| `DEF-RBI11-010` | **INFO** | `/workspaces/Workora/Workora/` | **OPEN** | `WORKORA-PRD-001` missing; `WORKORA-OPS-001` duplicates `Workora - Product Idea.txt` |

---

## 12. Capability Status Matrix

| Capability | Implemented | Tested | Partially Tested | Untested / Blocked |
| --- | :---: | :---: | :---: | --- |
| Shared Core (config, errors, lifecycle, security, storage, logging, CLI) | Yes | Yes | — | OS `SIGTERM` subprocess test |
| E3 CSV/XLSX/XLSM ingestion + archive/XXE guards | Yes | Yes | — | `defusedxml` replacement, malware scan |
| E4 Schema discovery, profiling, type inference | Yes | Yes | — | — |
| E5 Standardisation, consolidation, streaming CSV/XLSX writers | Yes | Yes | — | Parquet (disabled) |
| E6–E7 Deduplication, reconciliation, quality scoring | Yes | Yes | — | 1M-row E6–E7 end-to-end |
| E8–E10 DAG orchestration, packaging, diagnostics, metadata backup | Yes | Yes | Backup excludes raw blobs & `dex8cp_*` | ACID DB, distributed queue |
| DEX-1–DEX-2 Document ingestion & native digital PDF parsing | Yes | Yes | Pure-stdlib PDF limits (`/ObjStm`/Type3) | Encrypted PDF decryption |
| DEX-3 OCR & scanned document processing | Adapter only | Routing/error only | Mocked unit tests | **Blocked:** live Tesseract / `pdftoppm` / `Pillow` |
| DEX-4–DEX-9 Classification, extraction, validation, review, batch, export | Yes | Yes (synthetic) | — | Real-world vendor accuracy corpus |
| RBI-1–RBI-10 Ingestion (CSV/XLSX/JSON/JSONL), profiling, models, metrics, `Decimal` calc, recon, templates, exports, dashboards, recurring | Yes | Yes | `6/8` templates `CATALOGUE_ONLY`; restart hydration missing | Live Power BI / Tableau connectors, UI |
| External security / compliance (pentest, CVE scan, cloud IAM) | No | — | — | **Untested** |

---

## 13. Limitations & Overall Readiness Assessment

- **Honest Readiness Verdict (by Engine):**
  - **Shared Core & Data Processing (`E1`–`E11`):** **`ALPHA / CONTROLLED STAGING`** (pure-stdlib, zero-dependency, accurate on synthetic CSV/XLSX; needs `defusedxml`, ACID metadata DB, malware scan, and Parquet/Polars before unattended production).
  - **PDF & Invoice Extraction (`DEX-0`–`DEX-11`):** **`DEVELOPMENT READY`** (digital PDFs & security guards verified; **blocked for OCR pilot** until Tesseract/`pypdfium2`/`Pillow` are provisioned and real-world vendor accuracy is benchmarked).
  - **Reports & Business Intelligence (`RBI-0`–`RBI-12`):** **`PILOT READY` (single-node, operator-assisted pilot on `T3`/`T8`, ≤100k–250k rows/run)**. **NOT** certified for unattended multi-host production until restart hydration (`DEF-RBI11-006`), large-dataset memory streaming (`DEF-RBI11-007`/`008`), and external security testing are completed.
- **No Production Claim Without Evidence:** None of the three engines is claimed as unattended multi-host `PRODUCTION READY`.
- **Approval Gate:** Validation is complete. Awaiting your approval before fixing any open defects, committing/pushing `RBI-6`–`RBI-12` + `test_data/` + this report, or starting any subsequent phase.
