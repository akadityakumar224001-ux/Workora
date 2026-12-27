# DEX-3 — Implementation Report (OCR & Scanned Document Processing)

**Date:** 2026-12-27  
**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-3 (OCR & Scanned Document Processing)  
**Operational Status:** **Adapters & pure-stdlib preprocessing COMPLETE; live OCR NOT operational in this offline sandbox** (`tesseract-ocr`, `tessdata`, `pypdfium2`, and `Pillow` are NOT installed). **NOT production-ready.**

---

## 1. Summary

Implemented the modular, replaceable DEX-3 OCR & scanned-document subsystem integrated with DEX-1 (validated documents, isolated storage, SHA-256) and DEX-2 (hybrid native-vs-OCR routing without duplicating content or running unnecessary OCR on digital PDF pages). Real pixel-level preprocessing, EXIF/90° orientation, projection-profile deskewing, and security/recovery paths are implemented and verified; live OCR recognition is implemented behind `TesseractOcrEngine` (`shell=False`, pre-flight `--list-langs`) and tested via mocked subprocesses because no OCR binary is installed locally.

## 2. Modules Implemented (`src/workora_engine/services/document_extraction/`)

- `ocr_models.py` — `dex3.v1` contracts (`OcrStatus`, `HybridRouteDecision`, `OcrLanguageConfig`, `PreprocessingConfig`, `ImageDiagnostics`, `PreprocessingMetadata`, `OcrChar`, `OcrWord`, `OcrLine`, `OcrBlock`, `OcrConfidenceSummary`, `OcrQualityIndicators`, `OcrPageResult`, `OcrConfig`, `UnifiedPageExtractionResult`, `UnifiedDocumentExtractionResult`).
- `ocr_interfaces.py` — replaceable `PdfPageRenderer` and `OcrEngine` protocols.
- `preprocessing.py` — pure-stdlib 8-bit PNG codec (`load_png_grayscale`, `save_png_grayscale`), EXIF `1..8` correction, 90° orientation heuristic, projection-profile deskew (`±15°`, sign bug caught & fixed during unit testing!), BT.601 grayscale, autocontrast stretch, integral-image shadow reduction, 3×3 median denoise, Otsu & adaptive binarisation, border trim, bounded bilinear upscale, objective `ImageDiagnostics`.
- `ocr_adapters.py` — `TesseractOcrEngine` (`shell=False`, argv validation, `--version`, `--list-langs` pre-flight check, TSV parser, timeouts), `PyPdfium2Renderer` (lazy import, DPI/pixel caps), `PageImageWorkspace` (`0o700`/`0o600` temp isolation, disk budget, SHA-256 verification, safe cleanup).
- `ocr_quality.py` — deterministic word→line→block grouping, honest confidence summary (`confidence_available=False` when omitted), Unicode script detection (Latin/Devanagari/Bengali/Tamil/Telugu/Arabic/Cyrillic/CJK), quality statuses.
- `ocr_pipeline.py` — `load_ocr_config()`, `route_page_for_ocr()`, `process_document_hybrid()`, bounded concurrency (`max_concurrency <= 8`), selective transient-only retries, `dex3.cp.v1` checksum-verified page checkpoints, `cancel_event`, zero-content logging.

## 3. Error Codes Added (`core/exceptions.py`)

| ErrorCode | Category | Platform Code | Retryable? |
|---|---|---|---|
| `OCR_LANGUAGE_UNAVAILABLE` | `INPUT` | `CONFIGURATION_ERROR` | No |
| `OCR_IMAGE_INVALID` | `INPUT` | `VALIDATION_ERROR` | No |
| `OCR_EXECUTION_ERROR` | `PROCESSING` | `PROCESSING_ERROR` | No |
| `OCR_ENGINE_UNAVAILABLE` | `INFRASTRUCTURE` | `PROCESSING_ERROR` | No |
| `OCR_RENDERER_UNAVAILABLE` | `INFRASTRUCTURE` | `PROCESSING_ERROR` | No |
| `TEMP_CLEANUP_FAILED` | `INFRASTRUCTURE` | `STORAGE_ERROR` | No |

## 4. Files Created / Modified

- **Created:** `services/document_extraction/{ocr_models,ocr_interfaces,preprocessing,ocr_adapters,ocr_quality,ocr_pipeline}.py`, `tests/unit/test_ocr_preprocessing_and_adapters.py`, `tests/integration/test_ocr_hybrid_dex3.py`, `docs/services/document-extraction/DEX3_{BASELINE_ASSESSMENT,IMPLEMENTATION_REPORT,OCR_ARCHITECTURE,TEST_CATALOGUE,LANGUAGE_SUPPORT}.md`.
- **Modified:** `core/exceptions.py` (+6 error codes), `services/document_extraction/__init__.py` (exports), `docs/services/document-extraction/DEX0_IMPLEMENTATION_ROADMAP.md`.
- **Dependencies added:** None (`dependencies = []`).

## 5. Security & Bandit Notes

- `bandit -r src -q` (`32,977` LOC, `0` `#nosec`): **0 High, 6 Medium (pre-existing E3 `B314`), 11 Low** (`7` pre-existing + `4` new expected Low `B404`/`B603` from `TesseractOcrEngine`'s `subprocess.run(..., shell=False)` calls). All subprocess calls use explicit validated argv lists with `shell=False` and regex-validated language tags; no document content reaches command arguments.
- Runtime model downloads are blocked (`allow_model_download=True` rejected). Zero extracted text logged; zero internal paths in `to_public_dict()`; no cloud OCR transfer.

## 6. Verified QA Summary

- `pytest -q` → **`207 passed in 11.45s`** (`201` baseline + `6` new DEX-3 test functions covering scenarios **A–T**; live OCR tested via mocks only, unmocked `TesseractOcrEngine` & `PyPdfium2Renderer` confirmed returning unavailable error codes)
- `mypy --config-file pyproject.toml` → **`Success: no issues found in 98 source files`** (`strict = true`)
- `flake8 --max-line-length=100 src tests` → **0 warnings/errors**
- Original `Workora/` source docs verified byte-for-byte unchanged via `sha256sum`.

## 7. Honest Gaps & Known Limitations

1. **DEX-3 §19 Criterion #2 NOT met in this offline sandbox:** `tesseract`, `tessdata`, `pypdfium2`, and `Pillow` must be approved and installed on target hosts for live OCR & PDF rendering.
2. **Pure-stdlib preprocessing limitations:** Supports non-interlaced 8-bit PNG only (JPEG/TIFF pixel preprocessing requires `Pillow`); pure-Python pixel loops are GIL-bound (2 threads ran slower than 1 thread in `bench_dex3.py`) and 3×3 median filtering can erode 1px text gaps (selective per-document tuning required).
3. **No live multilingual accuracy tested:** Hindi/Devanagari/other scripts tested via mocked script-mismatch detection only.
4. **No malware scanner, no ACID DB, no OS cgroup limits, and strict scope maintained** (no classification, invoice field mapping, tax math, reconciliation, UI, or cloud deployment).
