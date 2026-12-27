# DEX-1 — Baseline Assessment (Document Ingestion & Security Validation)

**Date:** 2026-12-27  
**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-1 (Document Ingestion & Security Validation)  
**Scope:** Verify DEX-0 documentation, shared core engine health, reusable modules, and offline environment constraints prior to implementing DEX-1.

---

## 1. Verified Prerequisites

| Check | Result | Notes |
|---|---|---|
| DEX-0 documentation present | **Pass** | All 5 documents under `docs/services/document-extraction/` verified (`DEX0_BASELINE_ASSESSMENT.md`, `DEX0_ARCHITECTURE.md`, `DEX0_TECHNOLOGY_DECISIONS.md`, `DEX0_IMPLEMENTATION_ROADMAP.md`, `DEX0_ACCEPTANCE_CRITERIA.md`). |
| Existing shared engine tests | **Pass** | `cd /workspaces/Workora/workora-engine && pytest -q` → **`181 passed in 9.80s`**. |
| `services/document_extraction/` exists? | **No (expected)** | Only `services/data_processing/` exists before DEX-1. |
| Original `Workora/` source docs | **Preserved** | Untouched; never modified by DEX-1. |

## 2. Shared Core Modules Reused Directly

- `core/models.py`: `JobId`, `ExecutionId`, `FileId`, `utc_now`.
- `core/status.py`: `ServiceCode.DOCUMENT_EXTRACTION`, `ExceptionSeverity`.
- `core/exceptions.py`: 5-category `ErrorCode` taxonomy (`INPUT`, `DATA`, `PROCESSING`, `INFRASTRUCTURE`, `SECURITY`), `WorkoraError` subclasses, `PLATFORM_ERROR_CODE_MAP`.
- `core/logging.py`: `LogContext`, `get_logger`, JSON formatting, redaction, `_SafeStreamHandler`.
- `core/security.py`: `validate_identifier`, `sanitize_filename`, `resolve_safe_path`.
- `core/config.py`: `LimitsConfig` (reused for shared OOXML/ZIP inspection compatibility).
- `storage/local.py`: `LocalStorageBackend` (`0700` dirs / `0600` files, atomic temp-file writes, `resolve_safe_path` isolation).
- `ingestion/detector.py`: existing magic-byte detection module (extended minimally without altering E3 CSV/XLSX/XLSM strictness).
- `ingestion/hashing.py`: streaming SHA-256 (`compute_sha256_file` pattern reused during streaming staging).

## 3. Gaps Identified Requiring DEX-1 Implementation

1. **TIFF magic bytes missing in `ingestion/detector.py`**: `b"II*\x00"` (little-endian) and `b"MM\x00*"` (big-endian) are not yet listed in `_BINARY_SIGNATURES`.
2. **Document format acceptance missing in `ingestion/detector.py`**: `detect_file_format()` intentionally allows only `.csv`, `.xlsx`, `.xlsm` (must remain unchanged for E3). DEX-1 needs a sibling `detect_document_format()` helper accepting `pdf`, `jpeg`, `png`, and `tiff` while rejecting executables, macros, scripts, Office documents, and archives.
3. **No document-specific ingestion/validation subsystem**: Missing document IDs (`doc_<32hex>`), conservative PDF/image resource limits, structural PDF/image validators, quarantine isolation, duplicate-content classification (`NEW_DOCUMENT`, `IDENTICAL_CONTENT`, `SAME_FILENAME_DIFFERENT_CONTENT`, `DIFFERENT_FILENAME_SAME_CONTENT`), controlled bulk batch ingestion, and persistent document metadata/audit records.
4. **Document-specific error codes**: `core/exceptions.py` lacks explicit codes for `PDF_ENCRYPTED`, `PDF_PAGE_LIMIT_EXCEEDED`, `PDF_ZERO_PAGES`, `IMAGE_CORRUPTED`, `IMAGE_LIMIT_EXCEEDED`, `IMAGE_UNSUPPORTED_MODE`, `ACTIVE_CONTENT_DETECTED`, and `HASH_MISMATCH`.
5. **Unicode display filename handling**: `core/security.py`'s `sanitize_filename()` replaces non-ASCII characters with `_` (and raises if a filename is purely non-ASCII, e.g., `請求書.pdf`). DEX-1 must keep an ASCII-safe internal/fallback identifier while safely preserving non-traversal Unicode display names in metadata and never using untrusted filenames as filesystem paths.

## 4. Environment & Offline Dependency Constraints (Verified)

Checked locally prior to writing code:
- **System binaries:** `tesseract` ❌, `pdftoppm` ❌, `pdftotext` ❌, `gs` ❌, `convert` ❌.
- **Python packages:** `pypdf` ❌, `pypdfium2` ❌, `pdfplumber` ❌, `fitz` ❌, `pdfminer` ❌, `pytesseract` ❌, `PIL` (Pillow) ❌, `cv2` ❌, `numpy` ❌, `pydantic` ❌.
- Note: `defusedxml` is importable in the host Python environment (`True`), though it is **not** declared in `pyproject.toml` and is not needed or modified in DEX-1.
- **Architectural decision (honest, zero unapproved installs):**
  - Do **not** install `Pillow` or `pypdf` without approval (and no offline wheel/network exists in this sandbox).
  - Implement DEX-1 with **zero external runtime dependencies** (`dependencies = []`) using replaceable `PdfInspector` and `ImageInspector` `Protocol` interfaces backed by pure-stdlib structural binary inspectors:
    - `StdlibPdfInspector`: validates `%PDF-` header/version, `%%EOF` truncation, `xref`/`startxref`, object presence, `/Encrypt` encryption markers, active-content dictionary tokens (`/JS`, `/JavaScript`, `/OpenAction`, `/AA`, `/Launch`, `/EmbeddedFile`, `/RichMedia`, `/SubmitForm`, `/ImportData`), `/ObjStm` detection, and uncompressed `/Type /Page` counting. **Honest limitation:** compressed object streams (`/ObjStm`) cannot be inflated reliably as full PDF object graphs without an approved `pypdf` parser; when encountered without uncompressed page objects, `page_count` is reported as `None` with an explicit warning.
    - `StdlibImageInspector`: validates PNG chunks/CRCs/`IHDR`/`IEND`/dimensions/color-type/bit-depth, JPEG `SOI`/`SOF`/`SOS`/`EOI`/component count/`APP1` EXIF Orientation (`0x0112`), and TIFF LE/BE multi-frame IFD chains with cycle guard, compression validation, strip/tile truncation bounds, orientation, and per-frame + cumulative pixel-bomb limits. **Honest limitation:** stdlib inspectors do not perform full pixel-stream decompression; pixel-level corruption detection requires approved `Pillow`.
  - Once `pypdf` and `Pillow` are approved and installed, drop-in adapters implement the exact same `PdfInspector` / `ImageInspector` protocols without changing callers, models, quarantine, metadata, or batch orchestration.

## 5. Security Controls Carried Forward & Noted Limits

- **Not present in DEX-1:** Antivirus/malware scanning (must be integrated prior to production ingestion of untrusted customer documents).
- **Present in DEX-1:** Content-based format verification, extension-mismatch rejection/quarantine, path-traversal and symlink refusal, opaque internal filenames (`<doc_id>.bin`), isolated `0700`/`0600` job and quarantine directories, streaming SHA-256 hashing with byte caps, zero execution of PDF JS/actions/attachments, zero password cracking/encryption removal, and redaction of sensitive metadata from logs.
