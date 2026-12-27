# DEX-2 — Implementation Report (PDF Parsing & Native Text Extraction)

**Date:** 2026-12-27  
**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-2 (PDF Parsing & Native Text Extraction)  
**Production Readiness:** **NOT production-ready** (zero external dependencies; `pypdf` / `pdfplumber` adapters, antivirus scanning, and ACID DB remain pending approval/integration).

---

## 1. Summary

Implemented a modular, library-agnostic native PDF text extraction subsystem integrated with DEX-1 ingestion, SHA-256 verification, isolated local storage, structured zero-content logging, and page-level checksum-verified checkpointing. Zero OCR, image preprocessing, invoice classification, or invoice field/business-rule mapping were implemented.

## 2. Modules Implemented (`src/workora_engine/services/document_extraction/`)

- `extraction_models.py` — `dex2.v1` frozen dataclasses (`BoundingBox`, `FontInfo`, `WordToken`, `TextBlock`, `ImageRegion`, `RulingLine`, `TableCell`, `TableCandidate`, `PageQualityIndicators`, `PageExtractionError`, `PageExtractionResult`, `PdfExtractionConfig`, `OcrPageHandoff`, `PdfDocumentExtractionResult`).
- `extraction_interfaces.py` — replaceable protocols (`PdfDocumentLoader`, `PdfDocumentHandle`, `TableExtractor`, `RawPageData`).
- `stdlib_pdf_parser.py` — pure-stdlib native PDF content-stream parser (`StdlibPdfDocumentLoader`, `StdlibPdfDocumentHandle`) with bounded `FlateDecode` / `ASCIIHexDecode` / `ASCII85Decode` decompression, `/ToUnicode` CMap decoding (`bfchar`/`bfrange`), `CID`/`Identity-H` missing-CMap detection, `WinAnsi`/`MacRoman` handling, `Tm`/`CTM`/`/Rotate` coordinates, `Do` image/form XObjects, ruling line detection, per-page error isolation, and operator/timeout caps.
- `layout.py` — header/footer/body region tagging, overlap and rotation detection, prose multi-column gutter detection (excluding table regions), and honest `AMBIGUOUS_SOURCE_ORDER` fallback preserving original stream order and coordinates.
- `tables.py` — `CoordinateTableExtractor` distinguishing `EXTRACTED_TABLE`, `POSSIBLE_TABLE`, `TABLE_LIKE_TEXT` (empty `rows=()`), and discarded `UNSTRUCTURED`; excludes borderless 2-column prose; zero business-field mapping.
- `quality.py` — evidence-based page indicators (no invented confidence %) and DEX-3 recommendations (`NATIVE_TEXT_SUFFICIENT`, `OCR_CANDIDATE`, `MIXED_CONTENT_REVIEW`, `BLANK_OR_EMPTY`, `EXTRACTION_FAILED`).
- `pdf_native.py` — `extract_pdf_document()`, `load_pdf_extraction_config()`, `build_ocr_handoff_list()`, DEX-1 eligibility gate, SHA-256 re-verification, `cancel_event`, timeouts, and `dex2.cp.v1` page checkpointing/resumption.

## 3. Error Codes Added (`core/exceptions.py`)

| ErrorCode | Category | Platform Code | Retryable? |
|---|---|---|---|
| `PDF_PARSE_ERROR` | `INPUT` | `VALIDATION_ERROR` | No |
| `PDF_UNSUPPORTED_FILTER` | `INPUT` | `UNSUPPORTED_FORMAT` | No |
| `PDF_FONT_ENCODING_ERROR` | `DATA` | `BUSINESS_RULE_FAILURE` | No |

## 4. Files Created / Modified

- **Created:** `services/document_extraction/{extraction_models,extraction_interfaces,stdlib_pdf_parser,layout,tables,quality,pdf_native}.py`, `tests/fixtures/pdf_extraction_builders.py`, `tests/unit/test_pdf_layout_tables_quality.py`, `tests/integration/test_pdf_extraction_dex2.py`, `docs/services/document-extraction/DEX2_{BASELINE_ASSESSMENT,IMPLEMENTATION_REPORT,EXTRACTION_CONTRACT,TEST_CATALOGUE}.md`.
- **Modified:** `core/exceptions.py` (+3 error codes), `services/document_extraction/__init__.py` (exports), `docs/services/document-extraction/DEX0_IMPLEMENTATION_ROADMAP.md`.
- **Dependencies added:** None (`dependencies = []`).

## 5. Known Limitations & Out-of-Scope Boundaries

1. **No third-party PDF libraries installed:** Pure-stdlib parser supports classic `xref` tables, fallback object scanning, `FlateDecode`/`ASCIIHexDecode`/`ASCII85Decode`, standard encodings, and `/ToUnicode` CMaps. Compressed `/ObjStm` object streams, `/Type /XRef` cross-reference streams, complex OpenType/CFF/Type3 glyph programs, actual `/Widths` metrics (proportional heuristic used), and exotic filters (`JBIG2Decode`/`JPXDecode`/`LZWDecode`) require approved `pypdf` / `pdfplumber` adapters.
2. **Table extraction:** Heuristic coordinate + ruling-line clustering only; merged/nested/multi-page tables and borderless irregular layouts may degrade to `POSSIBLE_TABLE` or `TABLE_LIKE_TEXT`.
3. **Reading order:** Overlapping or mixed-rotation pages intentionally fall back to `AMBIGUOUS_SOURCE_ORDER` rather than guessing.
4. **No OCR, preprocessing, classification, field mapping, tax math, reconciliation, UI, or cloud deployment.**
5. **Security / ops gaps carried forward:** No malware scanner integrated; atomic JSON persistence (not ACID SQLite/PostgreSQL); no OS-level cgroup memory limits; pre-existing E3/E4 `B314`/`B405` Bandit findings remain pending `defusedxml`.

## 6. Verified QA Summary

- `pytest -q` → **`201 passed in 10.69s`** (`194` baseline + `7` new DEX-2 tests covering scenarios A–P, checkpoints, cancellation, tampering, zip-bombs, table kinds, and config validation)
- `mypy --config-file pyproject.toml` → **`Success: no issues found in 92 source files`** (`strict = true`, prior to `tables.py` `pad = 8.0 → 16.0` literal change)
- `flake8 --max-line-length=100 src tests` → **0 warnings/errors** (plus clean re-run on `tables.py` after `pad = 16.0` update)
- `bandit -r src -q` → **0 High, 6 Medium (pre-existing E3 `B314`), 7 Low (pre-existing `B405`/`B406`/`B105`), 0 `#nosec`** across **`30,129` LOC** (zero new findings)
- Original `Workora/` source docs verified byte-for-byte unchanged via `sha256sum`.
