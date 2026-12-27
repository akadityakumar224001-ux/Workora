# DEX-0 — Baseline Assessment (PDF & Invoice Extraction)

**Date:** 2026-12-27  
**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION` (already defined in `core/status.py`)  
**Scope:** Architecture, integration assessment, and planning only. **Zero extraction code implemented.**

## 1. Shared Engine Verification Status

The existing Workora Shared Core Engine (`/workspaces/Workora/workora-engine/`, E1–E11 verified prior to DEX-0) passes:
- `pytest -q` → `181 passed in 9.78s`
- `mypy --config-file pyproject.toml` → `Success: no issues found in 79 source files` (`strict = true`)
- `flake8 --max-line-length=100 src tests` → `0 warnings/errors`
- `bandit -r src` (`23,272` LOC, `0` skipped lines) → `0 High, 6 Medium (B314), 7 Low (B405 ×2, B406 ×1, B105 ×4)`
- `src/workora_engine/services/document_extraction/` does **not** exist yet (only `services/data_processing/` exists).

## 2. Reusable Shared Core Modules

| Shared Package / Module | Reusability in `DOCUMENT_EXTRACTION` | Notes / Gaps |
|---|---|---|
| `core/models.py` | **Direct reuse** | `JobId`, `ExecutionId`, `FileId`, `InputFileRef`, `OutputArtifactRef`, `ExecutionManifest`, `canonical_sha256`, `utc_now` |
| `core/status.py` | **Direct reuse** | `ServiceCode.DOCUMENT_EXTRACTION` already exists; 14-state `JobStatus`, `QualityStatus`, `ExceptionSeverity` |
| `core/exceptions.py` | **Reuse + small extension** | 5-category `ErrorCode` taxonomy; DEX will add PDF/OCR/image-specific codes (e.g., `OCR_FAILED`, `PDF_ENCRYPTED`, `IMAGE_TOO_LARGE`, `UNSUPPORTED_LAYOUT`, `EXTRACTION_EMPTY`) |
| `core/logging.py` | **Direct reuse** | Traceable JSON logs, `_SafeStreamHandler`, redaction already covers `iban`, `card_number`, `account_number`, `invoice_content`, `customer_data`, `raw_record` |
| `core/security.py` | **Direct reuse** | `validate_identifier`, `sanitize_filename`, `resolve_safe_path`, `create_isolated_work_dir` |
| `storage/interfaces.py` & `storage/local.py` | **Reuse** | Streaming input staging (`stage_input_stream`), SHA-256, `0700`/`0600` dirs/files; temp page image lifecycle needs explicit retention hooks |
| `storage/metadata.py` | **Reuse** | Thread-safe `LocalMetadataStore` (atomic JSON; ACID SQLite/PostgreSQL still pending) |
| `ingestion/hashing.py` | **Direct reuse** | Streaming `compute_sha256_file` |
| `ingestion/detector.py` | **Needs controlled extension in DEX-1** | Already recognises `%PDF-`, PNG, and JPEG magic bytes, **but rejects them** because `_SUPPORTED_EXTENSIONS` is `{".csv", ".xlsx", ".xlsm"}`. **Does NOT yet detect TIFF** (`II*\x00` / `MM\x00*`)! |
| `services/data_processing/deduplication.py` | **Direct reuse (via adapter)** | Exact hash, composite business-key (`vendor + invoice_number`), conflict, legitimate-repeat, and blocked fuzzy matching — no duplicated dedup engine needed |
| `services/data_processing/standardisation.py` | **Direct reuse** | `Decimal`, date/tz, currency, identifier standardisation |
| `services/data_processing/writers.py` | **Direct reuse** | `StreamingCsvWriter`, `StreamingXlsxWriter`, `sanitize_spreadsheet_cell`, `write_json_file` |
| `validation/` & `exceptions/` | **Reuse + document rules** | `QualityRule` engine, coverage-aware scoring, `DataQualityException`, status transitions, `publish_quality_reports()` |
| `processing/` | **Reuse orchestrator** | `PipelineOrchestrator`, `RetryConfig`, `CheckpointManager`, `ResourceManager`, `ExecutionContext` (DEX needs a document-specific `PipelineDefinition` rather than reusing E8's CSV/schema DAG directly) |
| `delivery/` | **Reuse with new folder rules** | `ArtifactRegistry`, `DeliveryService`, `verify_delivery_package()`, streaming ZIP, retention cleanup |
| `operations/` | **Direct reuse** | `MetricsCollector`, `diagnose_error`, `run_health_diagnostics`, `scan_incomplete_executions`, `ShutdownCoordinator`, `create_metadata_backup` |

## 3. Environment Tool & Dependency Inventory (Verified)

Checked locally without installing any packages:
- **System PDF/OCR binaries:** `tesseract` ❌, `pdftoppm` ❌, `pdftotext` ❌, `gs` ❌, `convert` ❌ (none installed).
- **Python PDF/OCR/ML packages:** `pypdf` ❌, `pypdfium2` ❌, `pdfplumber` ❌, `fitz` (PyMuPDF) ❌, `pdfminer` ❌, `pytesseract` ❌, `rapidocr_onnxruntime` ❌, `easyocr` ❌, `paddleocr` ❌, `PIL` (Pillow) ❌, `cv2` (OpenCV) ❌, `numpy` ❌, `pydantic` ❌ (none installed).
- **Implication:** Every PDF/image/OCR dependency must be explicitly approved, licensed-checked, and pinned before DEX-1/DEX-2/DEX-3 begin.

## 4. Integration Limitations & Missing Capabilities

1. **Ingestion format gating:** `ingestion/detector.py` and `ingestion/service.py` reject PDF/JPG/PNG/TIFF and lack TIFF magic-byte detection, page-count limits, PDF encryption inspection, and image pixel-dimension/decompression-bomb guards (`MAX_IMAGE_PIXELS`).
2. **Hardcoded `ServiceCode.DATA_PROCESSING`:** E8 `orchestrator.py` currently hardcodes `service_code=ServiceCode.DATA_PROCESSING` when constructing `JobRecord`. DEX-1/DEX-2 will need a small backward-compatible `service_code: ServiceCode = ServiceCode.DATA_PROCESSING` parameter on `PipelineOrchestrator`!
3. **E9 default `DeliveryFolderRule`s:** `DEFAULT_FOLDER_RULES` maps E5–E7 data-processing artifact IDs; DEX-9 will supply document-extraction-specific `DeliveryFolderRule`s (invoice headers, line items, duplicate docs, review queue).
4. **No document-level splitting or page-image staging helper:** `WORKORA-TECH-001` §5.2 notes *"multiple invoices in one PDF"*; no page-level artifact/reference model exists yet.
5. **Known shared-core reliability limits carried over from E11:**
   - Atomic JSON metadata store (not ACID SQLite/PostgreSQL).
   - No malware scanner integration yet (critical before ingesting untrusted customer PDFs/images).
   - E3/E4 `B314`/`B405` Bandit findings remain pending approved `defusedxml`.
   - `WORKORA-OPS-001` business document remains duplicated in `Workora/`.
   - No OS-level hard cgroup memory limit (important for OCR/image-rendering workers).

## 5. Recommended Architecture Summary

Create an isolated service package `src/workora_engine/services/document_extraction/` reusing `core/`, `storage/`, `ingestion/hashing.py`, `services/data_processing/{deduplication,standardisation,writers}.py`, `validation/`, `exceptions/`, `processing/`, `delivery/`, and `operations/` — with **provider-agnostic protocols** for PDF text extraction, PDF rendering, OCR, layout/table detection, and optional approved ML/LLM extraction so no single OCR vendor is locked in.
