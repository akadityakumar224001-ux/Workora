# DEX-3 — OCR Architecture & Provider Evaluation

**Schema Version:** `dex3.v1`  
**Config Version:** `dex3.cfg.v1`  
**Checkpoint Version:** `dex3.cp.v1`

---

## 1. Technology Evaluation (§3)

| Option | Commercial License | Offline / Local | GPU Req. | RAM / Disk | Printed Business Docs | Table / Layout | Install Complexity | Verdict |
|---|---|---|---|---|---|---|---|---|
| **Tesseract OCR (`tesseract` + CLI)** | Apache-2.0 | Yes | None (CPU) | Low (~100–300 MB) | Good on clean 300 DPI prints | Word/line/block TSV bboxes | OS binary + `tessdata` | **Selected initial local provider** (`TesseractOcrEngine`) |
| PaddleOCR | Apache-2.0 | Yes | Optional | Heavy (~1–2 GB w/ framework) | Strong on dense tables/scans | Very strong | High (many wheels + model downloads) | Deferred; revisit if Tesseract misses accuracy gates |
| EasyOCR | Apache-2.0 | Yes | Recommended | Heavy (PyTorch > 1 GB) | Good multilingual | Weak table grouping | High | Deferred (heavy CPU footprint) |
| RapidOCR (ONNX) | Apache-2.0 | Yes | None (CPU) | Moderate (~150–300 MB) | Strong | Good | Moderate (`onnxruntime`) | Candidate fallback behind `OcrEngine` protocol |

**Installation requirements (NOT installed in this offline sandbox):**
- OS packages: `tesseract-ocr`, plus explicit language packs (e.g., `tesseract-ocr-eng`, `tesseract-ocr-hin`).
- Python rendering package: `pypdfium2` (Apache-2.0 / BSD-3) for `PyPdfium2Renderer`, and `Pillow` (MIT-CMU) for non-PNG raster decoding/saving prior to production.

## 2. Module Responsibilities

1. `ocr_models.py` — frozen `dex3.v1` contracts (`OcrConfig`, `OcrLanguageConfig`, `PreprocessingConfig`, `PreprocessingMetadata`, `OcrWord`, `OcrLine`, `OcrBlock`, `OcrChar`, `OcrConfidenceSummary`, `OcrQualityIndicators`, `OcrPageResult`, `UnifiedPageExtractionResult`, `UnifiedDocumentExtractionResult`).
2. `ocr_interfaces.py` — replaceable `PdfPageRenderer` and `OcrEngine` protocols (`RenderedPageImage`, `RawOcrOutput`).
3. `preprocessing.py` — pure-stdlib non-destructive image pipeline (`load_png_grayscale`, `save_png_grayscale`, EXIF orientation `1..8`, 90° projection heuristic, projection-profile deskew `±15°`, ITU-R BT.601 grayscale, contrast stretch, integral-image shadow reduction, 3×3 median denoise, Otsu & adaptive mean binarisation, border trim, bounded bilinear upscale, objective `ImageDiagnostics`).
4. `ocr_adapters.py` — `TesseractOcrEngine` (`shell=False`, validated argv, `--version`, `--list-langs` pre-flight check, TSV parser, timeout), `PyPdfium2Renderer` (lazy import, DPI/pixel caps), and `PageImageWorkspace` (`0o700`/`0o600` temp isolation, disk budget, SHA-256 verification, cleanup).
5. `ocr_quality.py` — deterministic line/block grouping, honest confidence aggregation (`confidence_available=False` when omitted), Unicode script detection, and quality statuses (`OCR_COMPLETED`, `OCR_COMPLETED_WITH_WARNINGS`, `OCR_LOW_QUALITY`, `OCR_EMPTY`, `OCR_FAILED`, `REVIEW_REQUIRED`).
6. `ocr_pipeline.py` — `route_page_for_ocr()`, `process_document_hybrid()`, `load_ocr_config()`, bounded concurrency (`max_concurrency <= 8`), selective transient-only retries, `dex3.cp.v1` checksum-verified page checkpoints, `cancel_event`, zero-content logging.

## 3. Hybrid Routing Table (DEX-2 → DEX-3)

| DEX-2 Recommendation | Condition | DEX-3 `HybridRouteDecision` | Runs OCR? | Native Text Kept? |
|---|---|---|---|---|
| `EXTRACTION_FAILED` | Parser error on page | `EXTRACTION_FAILED` | No | Error kept |
| `BLANK_OR_EMPTY` | No text, no image | `BLANK_OR_EMPTY` | No | N/A |
| `NATIVE_TEXT_SUFFICIENT` | Clean/readable native PDF text | `NATIVE_TEXT_SUFFICIENT` | **No (skipped)** | Yes |
| `OCR_CANDIDATE` | `char_count == 0` (scanned) | `OCR_REQUIRED` | Yes | N/A |
| `OCR_CANDIDATE` | `char_count > 0` (bad font/CID) | `OCR_FALLBACK` | Yes | Yes (separate field) |
| `MIXED_CONTENT_REVIEW` | Text + large image | `MIXED_CONTENT_REVIEW` | If `run_ocr_on_mixed_pages` | Yes (no concatenation) |

## 4. Security Controls

- `subprocess.run(..., shell=False)` with regex-validated language tags (`^[a-z]{2,3}(?:_[a-zA-Z0-9]{2,12})?$`); `allow_model_download=True` rejected.
- No execution of embedded PDF scripts, actions, or attachments; no unsafe deserialisation.
- Execution-isolated `0o700` temp directory, `0o600` files, `max_temp_disk_bytes`, SHA-256 verification before OCR, deterministic cleanup.
- Zero extracted invoice text in logs; zero internal filesystem paths in `to_public_dict()`.
- Zero external cloud OCR transfer.
