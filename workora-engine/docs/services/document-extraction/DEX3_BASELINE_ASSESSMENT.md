# DEX-3 — Baseline Assessment (OCR & Scanned Document Processing)

**Date:** 2026-12-27  
**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-3 (OCR & Scanned Document Processing)

---

## 1. Verified DEX-1 & DEX-2 State

- **DEX-1 (`services/document_extraction/{models,config,validators,metadata_store,ingestion}.py`):**
  Verified supporting PDF/JPG/JPEG/PNG/TIFF ingestion, magic-byte validation, SHA-256 hashing, `0o700`/`0o600` isolated storage, quarantine, duplicate detection, and bulk ingestion.
- **DEX-2 (`services/document_extraction/{extraction_models,extraction_interfaces,stdlib_pdf_parser,layout,tables,quality,pdf_native}.py`):**
  Verified supporting `extract_pdf_document()` returning `PdfDocumentExtractionResult`, page-level `PageProcessingRecommendation` (`NATIVE_TEXT_SUFFICIENT`, `OCR_CANDIDATE`, `MIXED_CONTENT_REVIEW`, `BLANK_OR_EMPTY`, `EXTRACTION_FAILED`), and `build_ocr_handoff_list()`.
- **Shared Core (`core/`, `storage/`, `processing/`):**
  Verified 5-category `ErrorCode` taxonomy, `RETRYABLE_ERROR_CODES` (transient-only), `LocalStorageBackend`, structured zero-content logging, and `canonical_sha256` checkpointing pattern.
- **Baseline Test Suite:** Running `pytest -q` prior to edits (`task-1034`).
- **Integration Defects Blocking DEX-3:** **None.**

## 2. Environment OCR & Rendering Inventory (Verified Live)

| Component | Status | Found Path / Package |
|---|---|---|
| `tesseract` binary | **NOT installed** | `None` |
| `tessdata` language packs | **NOT installed** | `[]` |
| `pdftoppm` / `pdftotext` / `gs` / `convert` / `ocrmypdf` | **NOT installed** | `None` |
| `pytesseract` | **NOT installed** | `False` |
| `pypdfium2` / `pdf2image` | **NOT installed** | `False` |
| `Pillow` (`PIL`) / `cv2` / `numpy` / `skimage` / `scipy` | **NOT installed** | `False` |
| `rapidocr_onnxruntime` / `easyocr` / `paddleocr` | **NOT installed** | `False` |

## 3. Honest Readiness Note (Criterion #2)

DEX-3 §19 Criterion #2 states *"OCR engine is installed and operational."* In this offline sandbox environment **no OCR binary or rendering wheel is installed**, and unauthorized downloads/installs are not performed. Therefore:
- DEX-3 implements the **complete, modular, replaceable OCR subsystem**, real `TesseractOcrEngine` CLI adapter (`shell=False`, TSV parser, lang-pack verification, timeouts), lazy `PyPdfium2Renderer` adapter, genuine pure-stdlib raster image preprocessing (grayscale, autocontrast, shadow reduction, 3×3 median denoise, Otsu/adaptive binarisation, border trim, EXIF rotation, projection-profile deskew, resolution resize), hybrid DEX-2+DEX-3 routing, unified result contract, quality assessment, checkpointing, and failure/recovery handling.
- **Live OCR execution against real Tesseract traineddata is NOT claimed as verified** in this sandbox. Install `tesseract-ocr`, language packs (`tesseract-ocr-eng`, `tesseract-ocr-hin`, etc.), `pypdfium2`, and `Pillow` on target hosts to activate live OCR without modifying downstream code.
