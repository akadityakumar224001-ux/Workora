# DEX-3 — Test Catalogue & Benchmark Results

**Fixtures:** 100% synthetic raster pixel images and PDF builders — zero real customer documents.  
**Important Honesty Note:** `tesseract`, `tessdata`, `pypdfium2`, and `Pillow` are **not installed** in this environment. Scenarios requiring OCR execution (`A`, `I`, `J`, `K`, `L`, `O`, `Q`, `R`, `S`, `T`) verify the full pipeline, routing, TSV parsing, error handling, and recovery using **mocked/stub adapters** — **not** live Tesseract recognition accuracy.

---

## 1. DEX-3 §15 Scenario Coverage Matrix (A–T)

| Scenario | Description | Test File | Verification Type & Outcome |
|---|---|---|---|
| **A** | Clean scanned invoice | `test_ocr_preprocessing_and_adapters.py`, `test_ocr_hybrid_dex3.py` | Mocked Tesseract TSV (`INVOICE 100.00`, bboxes, conf `94.5`) |
| **B** | Low-resolution scan | `test_ocr_preprocessing_and_adapters.py` | Real pixel upscale `120 → 240 px` + low-density warning |
| **C** | Rotated scan (`EXIF=6`) | `test_ocr_preprocessing_and_adapters.py` | Real lossless 90° CW rotation (`120×100 → 100×120`) |
| **D** | Slightly skewed scan (`+5°`) | `test_ocr_preprocessing_and_adapters.py` | Real projection-profile deskew detects `-5°`, boosts 0° horizontal score |
| **E** | Blurry document | `test_ocr_preprocessing_and_adapters.py` | Real Laplacian `sharpness_variance` lower on blurred image |
| **F** | Noisy document (salt-and-pepper) | `test_ocr_preprocessing_and_adapters.py` | Real 3×3 median removes 100% of isolated background specks (`>50 → 0`; thin 1px gaps trade-off noted) |
| **G** | Shadowed document | `test_ocr_preprocessing_and_adapters.py` | Real integral-image shadow reduction lifts mean brightness |
| **H** | Faded low-contrast text | `test_ocr_preprocessing_and_adapters.py` | Real autocontrast stretch + Otsu binarisation lifts `contrast_stddev` |
| **I** | Multi-page scanned PDF (3p) | `test_ocr_hybrid_dex3.py` | Stub renderer + fake OCR in order `[1, 2, 3]` |
| **J** | Mixed digital & scanned PDF (4p) | `test_ocr_hybrid_dex3.py` | Page 1 native skipped from OCR, p2 `OCR_REQUIRED`, p3 `MIXED_CONTENT_REVIEW` (no dup), p4 blank skipped (`calls == 2`) |
| **K** | Multi-language (`eng` vs Devanagari) | `test_ocr_hybrid_dex3.py` | Flags `mixed_language_warning=True`, `DEVANAGARI`, `REVIEW_REQUIRED` |
| **L** | Blank scanned / empty OCR | `test_ocr_hybrid_dex3.py` | Blank PDF skips OCR; empty OCR returns `OCR_EMPTY` |
| **M** | Large image (> cap) | `test_ocr_preprocessing_and_adapters.py` | `IMAGE_LIMIT_EXCEEDED` before decode |
| **N** | Corrupted image | `test_ocr_preprocessing_and_adapters.py` | `OCR_IMAGE_INVALID` |
| **O** | OCR timeout | Both test files | Mocked `TimeoutExpired` → retryable `TIMEOUT_ERROR` (`max_retries=1` executes 2 calls) |
| **P** | OCR engine unavailable | `test_ocr_preprocessing_and_adapters.py` | **Unmocked** real `TesseractOcrEngine` raises `OCR_ENGINE_UNAVAILABLE` |
| **Q** | Missing language model | `test_ocr_preprocessing_and_adapters.py` | Mocked `--list-langs` missing `hin` → `OCR_LANGUAGE_UNAVAILABLE` (no download) |
| **R** | Interrupted OCR execution | `test_ocr_hybrid_dex3.py` | `cancel_event` stops unstarted pages (`PROCESS_INTERRUPTED`), temp workspace purged |
| **S** | Partial page failure | `test_ocr_hybrid_dex3.py` | Page 2 times out → `PARTIAL_EXTRACTION`, `failed_pages=(2,)`, p1 & p3 kept |
| **T** | Repeated OCR execution | `test_ocr_hybrid_dex3.py` | Resume from `dex3.cp.v1` checkpoints skips p1 & p3 (`resumed=(1,3)`), runs only p2 |

Additional verified: unmocked `PyPdfium2Renderer` raises `OCR_RENDERER_UNAVAILABLE`; injection language tag rejected; `allow_model_download=True` rejected; missing OCR confidence stays `confidence_available=False` / `None`; zero extracted text in logs; zero internal paths in `to_public_dict()`; strict JSON `load_ocr_config()` rejects unknown keys.

---

## 2. Recorded Synthetic Benchmarks (§16)

Executed via [bench_dex3.py](file:///home/codespace/.gemini/antigravity/brain/181467dd-ef3a-4f48-aee2-db3448d342b2/scratch/bench_dex3.py) (`Python 3.14.2`, pure-stdlib preprocessing + **STUB OCR** — live Tesseract NOT installed):

| Benchmark | Dims / Pages | Workers | Runtime | Pages/s | Peak Traced RAM | Peak Temp Disk |
|---|---|---|---|---|---|---|
| `prep_300x200_light` (`grayscale`) | `300×200` | 1 | 643.52 ms | — | 1,976,857 B (~1.89 MiB) | — |
| `prep_300x200_deskew` | `300×200` | 1 | 2,472.68 ms | — | 1,977,409 B (~1.89 MiB) | — |
| `prep_300x200_full` (all filters + adaptive + trim) | `300×200` | 1 | 7,006.12 ms | — | 2,533,706 B (~2.42 MiB) | — |
| `prep_600x400_deskew_otsu` | `600×400` | 1 | 4,365.69 ms | — | 2,171,689 B (~2.07 MiB) | — |
| `pipeline_1p_150dpi` (`240×180` stub) | 1p | 1 | 1,232 ms | 0.8 | 1,465,174 B (~1.40 MiB) | 699 B |
| `pipeline_6p_300dpi_seq` (`240×180` stub) | 6p | 1 | 10,570 ms | 0.6 | 1,476,414 B (~1.41 MiB) | 699 B |
| `pipeline_6p_300dpi_par2` (`240×180` stub) | 6p | 2 | 19,482 ms | 0.3 | 2,962,728 B (~2.83 MiB) | 1,050 B |

*Observation:* Pure-Python pixel loops are **GIL-bound** (2 threads ran slower than 1 thread: `0.3` vs `0.6 pages/s`, 2× memory). For production CPU throughput on full 300 DPI (`~2480×3508`) scans, install C/native-accelerated `Pillow`, `pypdfium2`, and `tesseract-ocr` (and benchmark again with real scans before sizing workers!).
*(Note: `bench_dex3.py` ran immediately before the 2-line deskew sign fix `rotate_arbitrary(cur, -detected_skew)` → `rotate_arbitrary(cur, detected_skew)`; runtime characteristics are identical.)*

---

## 3. Commands

```bash
cd /workspaces/Workora/workora-engine
pytest -q tests/unit/test_ocr_preprocessing_and_adapters.py tests/integration/test_ocr_hybrid_dex3.py
pytest -q
mypy --config-file pyproject.toml
flake8 --max-line-length=100 src tests
bandit -r src -q
```
