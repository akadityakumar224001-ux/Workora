# DEX-1 — Implementation Report (Document Ingestion & Security Validation)

**Date:** 2026-12-27  
**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-1 (Document Ingestion & Security Validation)  
**Production Readiness:** **NOT production-ready** (zero external dependencies; `pypdf`, `Pillow`, antivirus/malware scanning, and ACID database storage remain pending approval/integration).

---

## 1. Public Ingestion Interface

Package: `workora_engine.services.document_extraction`

- `ingest_document(submission, *, job_id, storage, metadata_store, config=None, pdf_inspector=None, image_inspector=None, execution_id=None, batch_id=None) -> DocumentValidationResult`
- `ingest_document_stream(stream, *, original_filename, job_id, storage, metadata_store, config=None, pdf_inspector=None, image_inspector=None, execution_id=None, source_reference=None, expected_sha256=None) -> DocumentValidationResult`
- `ingest_documents(submissions, *, job_id, storage, metadata_store, config=None, pdf_inspector=None, image_inspector=None, execution_id=None, batch_id=None, cancel_event=None, measure_memory=False) -> DocumentBatchResult`
- `load_document_ingestion_config(path: Path) -> DocumentIngestionConfig`
- Replaceable protocols: `PdfInspector`, `ImageInspector` (default implementations: `StdlibPdfInspector`, `StdlibImageInspector`).
- Low-level detector: `workora_engine.ingestion.detector.detect_document_format()`.

## 2. Supported Formats & Detection

| Format | Extensions (case-insensitive) | MIME Type | Signature Verified |
|---|---|---|---|
| `PDF` | `.pdf` | `application/pdf` | `%PDF-` at byte `0` |
| `JPEG` | `.jpg`, `.jpeg` | `image/jpeg` | `\xff\xd8\xff` |
| `PNG` | `.png` | `image/png` | `\x89PNG\r\n\x1a\n` |
| `TIFF` | `.tif`, `.tiff` | `image/tiff` | `II*\x00` (LE) / `MM\x00*` (BE) |

Rejected strictly: executables (`MZ`, `ELF`, Mach-O), scripts (`#!`), archives (`ZIP`, `gzip`, `bzip2`, `7z`, `rar`), OLE2/OOXML Office files, BigTIFF (`II+\x00`/`MM\x00+`), GIF, SQLite, polyglot offset `%PDF-`, and mismatched extensions (configurable via `reject_extension_mismatch`). E3 `detect_file_format()` remains strictly CSV/XLSX/XLSM-only.

## 3. Default Resource Limits (`DocumentIngestionConfig`)

| Setting | Default | Purpose |
|---|---|---|
| `max_document_size_bytes` | `26,214,400` (25 MiB) | Per-document byte cap (pre-stage + streaming) |
| `max_batch_bytes` | `104,857,600` (100 MiB) | Cumulative batch byte cap |
| `max_documents_per_batch` | `50` | Maximum documents accepted per batch call |
| `max_pdf_pages` | `100` | Maximum PDF page count (observed & declared `/Count`) |
| `max_image_width` / `max_image_height` | `10,000` / `10,000` | Dimension caps checked before decode |
| `max_image_pixels` | `40,000,000` (40 MP) | Single-frame pixel-bomb cap |
| `max_total_tiff_pixels` | `200,000,000` (200 MP) | Cumulative multi-frame TIFF pixel cap |
| `max_tiff_frames` | `100` | Maximum frames in a multi-frame TIFF |
| `max_storage_bytes` | `524,288,000` (500 MiB) | Total workspace storage cap |
| `max_filename_length` | `200` | Normalized filename length cap (hard max `255`) |
| `max_concurrency` | `4` | Bounded worker pool (hard max `16`) |
| `chunk_size_bytes` | `65,536` (64 KiB) | Streaming copy / SHA-256 read size |
| `pdf_inspector_max_scan_bytes` | `10,485,760` (10 MiB) | Bounded PDF dictionary scan cap (+ trailer always checked) |
| `allowed_color_modes` | `1, L, LA, P, RGB, RGBA, YCbCr` | Rejects exotic modes and `CMYK` unless enabled |

## 4. Storage, Quarantine & Metadata Model

- **Accepted / duplicate staged files:** `inputs/<job_id>/<doc_id>.bin` (`0o700` dir, `0o600` file), written atomically via temp file + `fsync` + `os.link()` (refuses overwrite).
- **Quarantined files:** `quarantine/<job_id>/<doc_id>.bin` (`0o700` dir, `0o600` file) with JSON metadata in `quarantine_records/<job_id>/<doc_id>.json`; never eligible for downstream processing and never auto-deleted.
- **Metadata & audit store (`DocumentMetadataStore`):** atomic JSON persistence under `docs/<job_id>/<doc_id>.json`, `audit/<job_id>/<doc_id>.json`, and `quarantine_records/<job_id>/<doc_id>.json`. Rebuilds SHA-256 and casefolded-filename indexes on reload. Zero document content persisted.
- **Public metadata safety:** `DocumentMetadata.to_public_dict()` excludes `storage_key`, `quarantine_key`, and absolute paths.

## 5. Validation Status Lifecycle & Duplicate Policies

- Statuses: `RECEIVED` → `VALIDATING` → `{ACCEPTED, ACCEPTED_WITH_WARNINGS, DUPLICATE_CONTENT, REJECTED, QUARANTINED, FAILED}` (all terminal; illegal transitions raise `ProcessingError(INVALID_STATE_TRANSITION)`).
- Duplicate relations (cross-batch + prior store, indexed from eligible documents only):
  - `NEW_DOCUMENT`
  - `IDENTICAL_CONTENT` (same SHA-256 + same casefolded filename)
  - `DIFFERENT_FILENAME_SAME_CONTENT` (same SHA-256 + different filename)
  - `SAME_FILENAME_DIFFERENT_CONTENT` (same filename + different SHA-256 → always preserved with warning)
- Duplicate policies (`DuplicatePolicy`): `ALLOW_WITH_WARNING`, `MARK_DUPLICATE` (default), `REJECT`.

## 6. Document-Specific Error Codes Added to `core/exceptions.py`

| ErrorCode | Category | Platform Code | Retryable? |
|---|---|---|---|
| `PDF_ENCRYPTED` | `INPUT` | `VALIDATION_ERROR` | No |
| `PDF_PAGE_LIMIT_EXCEEDED` | `INPUT` | `FILE_UPLOAD_ERROR` | No |
| `PDF_ZERO_PAGES` | `INPUT` | `VALIDATION_ERROR` | No |
| `IMAGE_CORRUPTED` | `INPUT` | `VALIDATION_ERROR` | No |
| `IMAGE_LIMIT_EXCEEDED` | `INPUT` | `FILE_UPLOAD_ERROR` | No |
| `IMAGE_UNSUPPORTED_MODE` | `INPUT` | `VALIDATION_ERROR` | No |
| `ACTIVE_CONTENT_DETECTED` | `SECURITY` | `FILE_SECURITY_ERROR` | No |
| `HASH_MISMATCH` | `SECURITY` | `FILE_SECURITY_ERROR` | No |

## 7. Known Limitations & Out-of-Scope Confirmation

1. **Zero external packages installed:** Uses pure-stdlib `StdlibPdfInspector` and `StdlibImageInspector` behind replaceable protocols; compressed PDF `/ObjStm` object streams, encrypted PDF internals, and full pixel-stream decompression require approved `pypdf` and `Pillow`.
2. **No antivirus/malware scanning:** Must be integrated before production deployment.
3. **Strict scope respected:** Zero PDF text extraction, OCR, image preprocessing, document classification, invoice field/line-item extraction, table extraction, AI extraction, business-rule validation, reconciliation, review UI, cloud storage, or external integrations implemented.
4. **Files created:** `services/document_extraction/{__init__,models,config,validators,metadata_store,ingestion}.py`, `tests/fixtures/doc_builders.py`, `tests/unit/test_doc_validators.py`, `tests/integration/test_doc_ingestion_dex1.py`, `docs/services/document-extraction/DEX1_{BASELINE_ASSESSMENT,IMPLEMENTATION_REPORT,SECURITY_MODEL,TEST_CATALOGUE}.md`.
5. **Files modified:** `core/exceptions.py`, `ingestion/detector.py`, `ingestion/__init__.py`, `docs/services/document-extraction/DEX0_IMPLEMENTATION_ROADMAP.md`.

## 8. Verified QA Summary

- `pytest -q` → **`194 passed in 10.72s`** (181 baseline + 13 new DEX-1 test functions covering all 26 §13 scenarios)
- `mypy --config-file pyproject.toml` → **`Success: no issues found in 85 source files`** (`strict = true`)
- `flake8 --max-line-length=100 src tests` → **0 warnings/errors**
- `bandit -r src -q` → **0 High, 6 Medium (pre-existing E3 `B314`), 7 Low (pre-existing `B405`/`B406`/`B105`), 0 `#nosec`** across **`26,791` LOC** (zero new findings introduced by DEX-1)
- Original `Workora/` source docs verified byte-for-byte unchanged via `sha256sum`.

*Run commands:*
```bash
cd /workspaces/Workora/workora-engine
pytest -q tests/unit/test_doc_validators.py tests/integration/test_doc_ingestion_dex1.py
pytest -q
mypy --config-file pyproject.toml
flake8 --max-line-length=100 src tests
bandit -r src -q
```
