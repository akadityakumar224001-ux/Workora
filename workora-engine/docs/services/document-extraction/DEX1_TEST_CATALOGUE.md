# DEX-1 — Test Catalogue & Benchmark Results

**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-1 (Document Ingestion & Security Validation)  
**Fixtures:** 100% synthetic binary generators in [doc_builders.py](file:///workspaces/Workora/workora-engine/tests/fixtures/doc_builders.py) — zero real customer documents.

---

## 1. DEX-1 §13 Scenario Coverage Matrix

| # | Required Scenario | Test File & Function | Outcome Verified |
|---|---|---|---|
| 1 | Valid PDF | `test_doc_validators.py`, `test_doc_ingestion_dex1.py` | Accepted; `%PDF-1.4`, exact page count, `0o600` opaque `<doc_id>.bin` |
| 2 | Corrupted PDF | `test_doc_ingestion_dex1.py::test_pdf_and_image_security_rejections_and_quarantine` | `CORRUPTED_FILE`, quarantined, ineligible |
| 3 | Empty PDF (0 B) | `test_doc_ingestion_dex1.py::test_pdf_and_image_security_rejections_and_quarantine` | `EMPTY_FILE`, quarantined |
| 4 | Password-protected PDF | `test_doc_ingestion_dex1.py::test_pdf_and_image_security_rejections_and_quarantine` | Inline `/Encrypt` → `PDF_ENCRYPTED`, quarantined |
| 5 | Encrypted PDF | `test_doc_ingestion_dex1.py::test_pdf_and_image_security_rejections_and_quarantine` | Indirect `/Encrypt N 0 R` → `PDF_ENCRYPTED`, quarantined |
| 6 | Zero-page PDF | `test_doc_ingestion_dex1.py::test_pdf_and_image_security_rejections_and_quarantine` | `PDF_ZERO_PAGES`, quarantined |
| 7 | Valid JPG | `test_doc_validators.py`, `test_doc_ingestion_dex1.py` | Accepted; EXIF orientation `0x0112` extracted & warned |
| 8 | Valid PNG | `test_doc_validators.py`, `test_doc_ingestion_dex1.py` | Accepted; CRC32 + `IHDR`/`IDAT`/`IEND` verified |
| 9 | Valid TIFF | `test_doc_validators.py`, `test_doc_ingestion_dex1.py` | Accepted (LE & BE); strip bounds & compression verified |
| 10 | Corrupted image | `test_doc_validators.py`, `test_doc_ingestion_dex1.py` | Bad PNG CRC, TIFF IFD cycle → `IMAGE_CORRUPTED` |
| 11 | Truncated image | `test_doc_validators.py`, `test_doc_ingestion_dex1.py` | Missing PNG `IEND`, JPEG `EOI`, TIFF strip overrun → `IMAGE_CORRUPTED` |
| 12 | Excessively large dimensions | `test_doc_ingestion_dex1.py::test_pdf_and_image_security_rejections_and_quarantine` | `2000x10` > `max_image_width=1000` → `IMAGE_LIMIT_EXCEEDED` |
| 13 | Decompression-bomb-like input | `test_doc_validators.py`, `test_doc_ingestion_dex1.py` | Tiny crafted PNG claiming `500x500` (`250k > 50k`) → `IMAGE_LIMIT_EXCEEDED` |
| 14 | Multi-frame TIFF | `test_doc_validators.py`, `test_doc_ingestion_dex1.py` | 3 frames preserved in `frames`; > `max_tiff_frames` rejected |
| 15 | Incorrect extension | `test_doc_validators.py`, `test_doc_ingestion_dex1.py` | PNG as `.pdf`, ELF as `.jpg`, polyglot HTML+PDF → `INVALID_FILE_SIGNATURE` |
| 16 | Malicious filename | `test_doc_ingestion_dex1.py::test_filenames_unicode_malicious_traversal_and_symlink` | `CON.pdf`, `.hidden.pdf`, bidi `\u202e`, `\x00` → `PATH_TRAVERSAL_DETECTED` |
| 17 | Unicode filename | `test_doc_ingestion_dex1.py::test_filenames_unicode_malicious_traversal_and_symlink` | `Facture_Été_2026 — Müller.pdf`, `請求書_2026.pdf` preserved in metadata only |
| 18 | Duplicate filename | `test_doc_ingestion_dex1.py::test_duplicate_classification_policies_and_persistence_reload` | `SAME_FILENAME_DIFFERENT_CONTENT` preserved with warning |
| 19 | Path traversal attempt | `test_doc_ingestion_dex1.py::test_filenames_unicode_malicious_traversal_and_symlink` | `../../etc/passwd.pdf`, `..\secret.pdf`, `sub/invoice.pdf` rejected |
| 20 | Symbolic link attempt | `test_doc_ingestion_dex1.py::test_filenames_unicode_malicious_traversal_and_symlink` | Symlink to valid PDF refused via `os.lstat()` (`PATH_TRAVERSAL_DETECTED`) |
| 21 | Oversized file | `test_doc_ingestion_dex1.py::test_pdf_and_image_security_rejections_and_quarantine` | > `max_document_size_bytes` → `FILE_TOO_LARGE` |
| 22 | Excessive page count | `test_doc_ingestion_dex1.py::test_pdf_and_image_security_rejections_and_quarantine` | 5 pages > `max_pdf_pages=3` → `PDF_PAGE_LIMIT_EXCEEDED` |
| 23 | Duplicate content | `test_doc_ingestion_dex1.py::test_duplicate_classification_policies_and_persistence_reload` | `IDENTICAL_CONTENT` & `DIFFERENT_FILENAME_SAME_CONTENT` across reload + all 3 policies |
| 24 | Interrupted file write / batch | `test_doc_ingestion_dex1.py` | Mid-stream `OSError` cleans `.docstage_*`; `cancel_event` marks `PROCESS_INTERRUPTED` |
| 25 | Storage permission failure | `test_doc_ingestion_dex1.py::test_interrupted_write_permission_error_disk_full_and_no_content_in_logs` | Mocked `PermissionError` → `PERMISSION_DENIED`, status `FAILED` |
| 26 | Disk-space failure simulation | `test_doc_ingestion_dex1.py::test_interrupted_write_permission_error_disk_full_and_no_content_in_logs` | Mocked `ENOSPC` + `max_storage_bytes` cap → `DISK_FULL`, status `FAILED` |

### Additional Verified Scenarios
- Active PDF content (`/OpenAction`, `/JavaScript`, `/JS`) → `ACTIVE_CONTENT_DETECTED` (quarantined); fake `/JS` inside PDF binary stream does **not** false-positive.
- PDF `/ObjStm` compressed object stream emits honest `page_count_exact = False` warning.
- PDF `/Type /Page` chunk-boundary counting (`262,080`-byte stream padding) returns exact count `5`.
- Unsupported TIFF compression (`999`) → `UNSUPPORTED_FORMAT`; unsupported JPEG `CMYK` → `IMAGE_UNSUPPORTED_MODE`.
- Expected SHA-256 mismatch → `HASH_MISMATCH` (quarantined).
- Existing E3 `detect_file_format()` continues to reject PDF/TIFF/PNG/JPEG strictly.
- Document status transition enforcement rejects illegal transitions (e.g., `RECEIVED -> ACCEPTED`, `QUARANTINED -> ACCEPTED`).
- Strict JSON config loader rejects unknown keys and boolean-as-integer values.
- Public metadata (`to_public_dict()`) omits `storage_key`, `quarantine_key`, and absolute paths; logs exclude secret stream markers.

---

## 2. Recorded Synthetic Benchmarks (§14)

Executed via [bench_dex1.py](file:///home/codespace/.gemini/antigravity/brain/181467dd-ef3a-4f48-aee2-db3448d342b2/scratch/bench_dex1.py) in this Linux container (`Python 3.14.2`, local tmpfs, `tracemalloc` measured peak Python allocations):

| Benchmark | Docs | Failures | Size / Pixels | Runtime | Peak Traced RAM | Throughput | Notes |
|---|---|---|---|---|---|---|---|
| Single PDF (5 pages) | 1 | 0 | 808 B | 32.22 ms | 407,056 B (~0.39 MiB) | — | `ACCEPTED` |
| Multi-doc sequential (mixed PDF/PNG/JPG/TIFF) | 10 | 0 | 2,632 B | 342 ms | 435,383 B (~0.42 MiB) | 29.2 docs/s | `max_concurrency=1` |
| Large PDF (> 10 MiB scan cap) | 1 | 0 | 12,584,411 B (12 MiB) | 72.83 ms | 1,192,488 B (~1.14 MiB) | — | `ACCEPTED_WITH_WARNINGS` (`scan_truncated=True`) |
| Large PNG header (`8000x4500`) | 1 | 0 | 67 B / 36 MP | 18.24 ms | 337,184 B (~0.32 MiB) | — | `ACCEPTED_WITH_WARNINGS` (no pixel decode) |
| Bulk concurrent (`max_concurrency=4`) | 50 | 0 | 846,330 B | 1,538 ms | 1,088,930 B (~1.04 MiB) | 32.5 docs/s | Atomic JSON metadata persisted per doc |
| Streaming SHA-256 (`compute_sha256_file`) | 1 | 0 | 26,214,400 B (25 MiB) | 28.55 ms | 262,962 B (~0.25 MiB) | 875.7 MiB/s | Bounded `64 KiB` reads |

*Note: These are small local synthetic measurements (not production SLA claims). Real multi-megabyte scanned PDFs with `pypdf`/`Pillow` pixel decoding and persistent disk fsync latency will be substantially slower and heavier.*

---

## 3. Verification Commands

```bash
cd /workspaces/Workora/workora-engine
pytest -q tests/unit/test_doc_validators.py tests/integration/test_doc_ingestion_dex1.py
pytest -q
mypy --config-file pyproject.toml
flake8 --max-line-length=100 src tests
bandit -r src -q
```
