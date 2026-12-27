# DEX-1 — Security Model (Document Ingestion & Validation)

**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-1 (Document Ingestion & Security Validation)  
**Threat Assumption:** Every submitted PDF, image, stream, filename, and metadata field is **untrusted** until verified.

---

## 1. Security Controls Implemented

| Threat / Attack Vector | Control Implemented | Enforcement Point | Error Code |
|---|---|---|---|
| Spoofed file extension (e.g., PNG/ELF/text as `.pdf`) | Content-signature detection (magic bytes + extension cross-check) | `ingestion/detector.py:detect_document_format` | `INVALID_FILE_SIGNATURE` |
| Polyglot PDF (HTML/GIF prefix before `%PDF-`) | Require `%PDF-` at byte `0`; flag offset `1..1024` | `detect_document_format` | `INVALID_FILE_SIGNATURE` |
| Executables, scripts, macros, Office/ZIP containers | Reject PE (`MZ`), ELF, Mach-O, `#!`, OLE2, ZIP/OOXML, BigTIFF, gzip/bzip2/7z/rar without extracting | `detect_document_format` | `UNSUPPORTED_FORMAT` / `INVALID_FILE_SIGNATURE` |
| Active PDF content (JS, auto-actions, attachments) | Dictionary scan outside `stream...endstream` for `/JavaScript`, `/JS`, `/OpenAction`, `/AA`, `/Launch`, `/EmbeddedFile`, `/RichMedia`, `/SubmitForm`, `/ImportData`; **never executed** | `StdlibPdfInspector` + `ingestion.py` | `ACTIVE_CONTENT_DETECTED` |
| Encrypted / password-protected PDFs | Detect inline & trailer `/Encrypt`; **never cracks passwords or strips encryption** | `StdlibPdfInspector` + `ingestion.py` | `PDF_ENCRYPTED` |
| Image decompression bombs | Enforce `max_image_width`, `max_image_height`, `max_image_pixels`, and cumulative `max_total_tiff_pixels` from headers **before any decode** | `StdlibImageInspector` | `IMAGE_LIMIT_EXCEEDED` |
| Malformed/truncated images & TIFF IFD loops | PNG chunk CRC32 + `IEND`; JPEG segment bounds + `EOI`; TIFF IFD cycle guard (`visited_ifds`), entry cap (`4096`), strip/tile bounds check | `StdlibImageInspector` | `IMAGE_CORRUPTED` |
| Path traversal & malicious filenames | Reject `/`, `\`, `..`, leading/trailing dots, control chars (`<32`, `127`), Unicode bidi overrides (`\u200e`–`\u2069`), Windows reserved names (`CON`..`LPT9`), > `max_filename_length` | `ingestion.py:_inspect_filename` | `PATH_TRAVERSAL_DETECTED` / `FILE_LIMIT_EXCEEDED` |
| Unicode filename storage hazards | Preserve NFC-normalized Unicode display name in metadata only; filesystem storage is strictly `<doc_id>.bin` | `ingestion.py` | — |
| Symbolic link & non-regular file attacks | `os.lstat()` check requiring `S_ISREG` and rejecting `S_ISLNK` **before opening** | `ingestion.py:_ingest_one` | `PATH_TRAVERSAL_DETECTED` |
| Overwrite / race conditions | Atomic write via temp file (`0o600`), `fsync`, and `os.link()` (fails with `FileExistsError` rather than overwriting) | `ingestion.py:_stage_stream_no_overwrite` | `STORAGE_UNAVAILABLE` |
| Directory escape & weak permissions | `resolve_safe_path()` strict root containment; `0o700` dirs, `0o600` files for `inputs/`, `quarantine/`, and `document_metadata/` | `LocalStorageBackend` / `DocumentMetadataStore` | `PATH_TRAVERSAL_DETECTED` |
| Storage exhaustion / oversized uploads | Pre-stage `st_size` check, streaming byte cap, `max_batch_bytes`, `max_storage_bytes`, `shutil.disk_usage()` check, `ENOSPC` handling | `ingestion.py` | `FILE_TOO_LARGE` / `FILE_LIMIT_EXCEEDED` / `DISK_FULL` |
| Tampered transfer (integrity mismatch) | Streaming SHA-256 verification against optional `expected_sha256` | `ingestion.py` | `HASH_MISMATCH` |
| Internal path / content leakage | `to_public_dict()` excludes `storage_key`, `quarantine_key`, and absolute paths; logs carry only IDs, sizes, codes, statuses, and durations | `models.py` / `ingestion.py` | — |
| Suspicious/rejected file contamination | Isolated `quarantine/<job_id>/<doc_id>.bin` (`0o600`) + metadata record; never auto-deleted without retention policy; never eligible for extraction | `ingestion.py` / `DocumentMetadataStore` | — |

## 2. Explicit Non-Controls & Production Gaps

1. **No antivirus or malware scanning is implemented in DEX-1.** An approved scanner (e.g., ClamAV or enterprise AV gateway) **must** scan untrusted uploads prior to production operation.
2. **No full PDF object-stream (`/ObjStm`) decompression or decryption.** `StdlibPdfInspector` cannot inspect objects hidden inside compressed `/ObjStm` streams or encrypted PDFs. Drop in an approved `pypdf` adapter implementing `PdfInspector` before production use.
3. **No full image pixel decompression.** `StdlibImageInspector` verifies container structure, CRCs/markers, headers, and pixel limits, not full zlib/DCT/LZW pixel decoding. Drop in an approved `Pillow` adapter implementing `ImageInspector` before production use.
4. **No OS-level cgroup / hard RSS enforcement.** Memory bounds are enforced via streaming reads, chunked scanning caps (`pdf_inspector_max_scan_bytes`), and bounded concurrency (`max_concurrency <= 16`).
5. **Local atomic JSON metadata store (not ACID SQLite/PostgreSQL).** Sufficient for local single-host validation; concurrent multi-host production deployments require a transactional database backend.
6. **Note on `ingestion/detector.py` E3 XML parsing.** Pre-existing E3 `detector.py`/`excel_reader.py` Bandit findings (`B314`/`B405`) are unchanged and out of DEX-1 scope (DEX-1 does **not** invoke ZIP/XML parsing at all).

## 3. Quarantine Lifecycle & Retention Rules

- Quarantined documents are moved atomically from `inputs/<job_id>/<doc_id>.bin` to `quarantine/<job_id>/<doc_id>.bin` with mode `0o600` inside a `0o700` job directory.
- A JSON record under `document_metadata/quarantine_records/<job_id>/<doc_id>.json` records `document_id`, `job_id`, `reason`, `error_codes`, `quarantine_key`, `sha256`, `original_filename`, and `quarantined_at` — **never** document contents.
- Quarantined documents always carry `eligible_for_processing = False` and cannot transition to `ACCEPTED` (`ALLOWED_DOCUMENT_TRANSITIONS[QUARANTINED] == frozenset()`).
- Oversized streams halted mid-read have `quarantine_key = None` (reading stops immediately to protect disk space), while their quarantine record preserves the rejection reason and metadata.
- Suspicious quarantined files are **not** automatically deleted by DEX-1; explicit retention/disposal policy must govern cleanup.
