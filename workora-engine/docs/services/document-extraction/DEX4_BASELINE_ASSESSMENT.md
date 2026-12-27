# DEX-4 — Baseline Assessment (Document Classification & Layout Analysis)

**Date:** 2026-12-27  
**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-4 (Document Classification & Layout Analysis Engine)

---

## 1. Verified Pre-DEX-4 State

| Layer | Verified Status | Reusable Interfaces | Notes |
|---|---|---|---|
| **DEX-0** | Complete | `DEX0_ARCHITECTURE.md`, `DEX0_TECHNOLOGY_DECISIONS.md` | Deterministic rules first; optional local ML strictly behind explicit opt-in switch; no external AI without consent |
| **DEX-1** | Complete | `DocumentMetadata`, `DocumentValidationResult`, `LocalStorageBackend`, `DocumentMetadataStore` | PDF/JPG/JPEG/PNG/TIFF ingestion, SHA-256, `0o700`/`0o600` isolation, quarantine |
| **DEX-2** | Complete | `PdfDocumentExtractionResult`, `PageExtractionResult`, `BoundingBox`, `TextBlock`, `WordToken`, `TableCandidate`, `RulingLine` | Native text + coords + table candidates + quality/routing |
| **DEX-3** | Adapters & stdlib preproc complete (live OCR binary NOT installed offline) | `UnifiedDocumentExtractionResult`, `UnifiedPageExtractionResult`, `OcrPageResult`, `OcrBlock`, `OcrLine`, `OcrWord` | Mock-verified hybrid routing; real raster preprocessing |
| **Core** | Complete | `core/exceptions.py`, `core/logging.py`, `core/models.py`, `core/security.py` | 5-category error taxonomy, zero-content JSON logging, `canonical_sha256` |
| **Dependencies** | Zero runtime deps | `pyproject.toml`: `dependencies = []` | Repository uses frozen stdlib `@dataclass` models (no `pydantic` installed) |

## 2. Gaps Addressed by DEX-4

1. No business document classification (`INVOICE`, `CREDIT_NOTE`, `DEBIT_NOTE`, `RECEIPT`, `PURCHASE_ORDER`, `DELIVERY_NOTE`, `VENDOR_STATEMENT`, `OTHER_BUSINESS_DOCUMENT`, `UNKNOWN`).
2. No multi-document boundary detection / page segmentation (`DerivedDocument`, `DocumentBoundary`).
3. No multi-page document continuity or cross-page repeated header/footer detection.
4. No semantic layout region tagging (20 `RegionType` regions across native DEX-2 and OCR DEX-3 pages).
5. No enriched table structure model (header/data rows, merged-cell `col_span`, multi-line cell stitching, malformed row retention, cross-page continuation linking).
6. No versioned `SourceDocumentAnalysis` handoff contract for DEX-5.

## 3. Existing Known Limitations Carried Forward

- `tesseract`, `tessdata`, `pypdfium2`, `Pillow`, `pypdf`, `pdfplumber`, and `pydantic` are **not installed** in this offline environment.
- Pre-existing Bandit items: 6 Medium (`B314` E3 XML), 7 Low (`B405`/`B406`/`B105`), 4 Low (`B404`/`B603` DEX-3 Tesseract `shell=False` subprocess).
- Duplicate `WORKORA-OPS-001` business document in `Workora/` (untouched).
- No malware scanner or ACID DB yet.
- DEX-4 introduces **zero** new external dependencies and **zero** incompatible edits to DEX-1, DEX-2, or DEX-3 public interfaces.
