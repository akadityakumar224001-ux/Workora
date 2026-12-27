# DEX-0 — Technology Decision Record (PDF & Invoice Extraction)

**Date:** 2026-12-27  
**Guiding Principle:** Local-first, permissive commercial licensing, deterministic extraction/validation before ML, replaceable adapter protocols, zero premature cloud infrastructure. **No packages have been installed in DEX-0.**

## 1. PDF Text Extraction

| Option | License | Commercial Use | Local? | Pros | Limitations |
|---|---|---|---|---|---|
| **`pypdf`** | BSD-3-Clause | Yes | Yes | Pure Python, light, encryption/JS object inspection, metadata, page count | Weak table/coordinate extraction |
| **`pdfplumber`** (uses `pdfminer.six`) | MIT | Yes | Yes | Excellent word bounding boxes, rule/line table extraction, pure Python | Slower on huge PDFs; higher RAM per page |
| **`pypdfium2`** (PDFium bindings) | Apache-2.0 / BSD-3 | Yes | Yes | Fast text + native rendering in one library, Google/Chromium PDFium engine | Binary wheel needed |
| `PyMuPDF` (`fitz`) | AGPL-3.0 (paid commercial) | **License risk unless paid** | Yes | Very fast text/render/layout | AGPL requires open-sourcing SaaS/engine or buying Artifex license |

**Recommended Initial Choice:** **`pypdf`** (security inspection, page count, encryption/metadata, lightweight digital checks) **+ `pdfplumber`** (coordinates, anchor extraction, native tables). Avoid AGPL `PyMuPDF` unless a commercial license is approved.

## 2. PDF Rendering (for Scanned / Mixed Pages)

| Option | License | Commercial Use | Local? | Pros | Limitations |
|---|---|---|---|---|---|
| **`pypdfium2`** | Apache-2.0 / BSD-3 | Yes | Yes | No external Poppler binary install, fast, cross-platform wheels | Verify wheel availability on target OS |
| `pdf2image` + Poppler (`pdftoppm`) | MIT + GPL-2.0/3.0 | Yes (separate CLI binary) | Yes | Mature CLI rendering | Requires OS-level `poppler-utils` installation |
| Ghostscript | AGPL-3.0 / commercial | **License risk** | Yes | Handles quirky PS/PDF | AGPL + historical PDF RCE attack surface |

**Recommended Initial Choice:** **`pypdfium2`** (clean Apache/BSD license, no Poppler system dep, strict pixel caps enforced before rasterizing).

## 3. OCR (Scanned PDFs & Images)

| Option | License | Commercial Use | Local? | External Data? | Pros | Limitations |
|---|---|---|---|---|---|---|
| **Tesseract OCR (`tesseract` + `pytesseract`)** | Apache-2.0 | Yes | Yes | No | Mature, 100+ languages, word bounding boxes + confidences, widely audited | Requires OS binary + traineddata packs; weaker on curved/noisy tables |
| **RapidOCR (`rapidocr-onnxruntime`)** | Apache-2.0 | Yes | Yes | No | Pure `pip` install (ONNX models), strong accuracy on invoices/tables, fast on CPU | Larger model footprint (~100–200 MB), verify memory |
| `EasyOCR` | Apache-2.0 | Yes | Yes | No | Good multilingual support | Heavy PyTorch dependency (>1 GB), slow on CPU |
| `PaddleOCR` | Apache-2.0 | Yes | Yes | No | Top open-source layout/table accuracy | Heavy dependency chain & complex installs |
| Cloud OCR (AWS Textract / Azure DI / GCP DocAI) | Commercial SaaS | Yes (paid) | **No** | **YES — leaves host** | Strong out-of-box invoice models | Recurring cost, requires customer data-transfer consent |

**Recommended Initial Choice:** **Replaceable `OcrEngine` protocol** with **Tesseract (`pytesseract`) as primary local baseline** (Apache-2.0, lightweight, word-level confidence + bboxes) — evaluate **RapidOCR (ONNX)** in DEX-3 benchmark if CPU accuracy/deployment packaging justifies it. Cloud OCR stays strictly optional/deferred behind explicit opt-in consent.

## 4. Table Extraction (Native & Scanned)

| Option | License | Commercial Use | Local? | Pros | Limitations |
|---|---|---|---|---|---|
| **`pdfplumber` table rules** | MIT | Yes | Yes | Deterministic, bbox-aligned, handles bordered & stream tables on digital PDFs | Not for scanned images |
| **Word-coordinate row clustering (custom stdlib)** | Workora | Yes | Yes | Works uniformly over both `pdfplumber` words and OCR word bboxes; zero heavy ML deps | Requires tuning for borderless/wrapped rows |
| `Camelot` / `Tabula` | MIT | Yes | Yes | Known PDF table tools | `Camelot` uses OpenCV/Ghostscript; `Tabula` needs Java JVM |
| `docling` / layout transformers | MIT/Apache | Yes | Yes | Handles complex layouts | Very heavy PyTorch stack, premature for initial stack |

**Recommended Initial Choice:** **`pdfplumber` (native digital tables) + custom deterministic coordinate row/column clustering over unified `(text, bbox, page)` word tokens** (works identically on digital and OCR output!).

## 5. Image Preprocessing

| Option | License | Commercial Use | Local? | Pros | Limitations |
|---|---|---|---|---|---|
| **Pillow (`PIL`)** | MIT-CMU | Yes | Yes | Lightweight, `Image.MAX_IMAGE_PIXELS` bomb defense, TIFF/PNG/JPEG, rotate, grayscale, autocontrast | Basic deskew/binarisation only |
| `opencv-python-headless` | Apache-2.0 | Yes | Yes | Adaptive thresholding, Hough deskew, morphology | Larger wheel (~50–90 MB) |

**Recommended Initial Choice:** **Pillow** for DEX-1/DEX-3 baseline (image validation, pixel-bomb guard, TIFF multi-frame reading, rotation, grayscale/contrast). Add `opencv-python-headless` only if DEX-3 dirty-scan benchmarks show Pillow preprocessing is insufficient.

## 6. Document Classification & Field Extraction

- **Initial Stack (DEX-4 / DEX-5):** Deterministic configurable rule/anchor/regex + layout-zone extractor (zero external AI, fully explainable, reproducible, audit-friendly).
- **Optional Future Enhancement:** Pluggable `ExternalExtractor` / local structured model adapter evaluated **only** when deterministic rules fall below target accuracy on diverse unseen vendor layouts, gated behind explicit customer data-processing consent.

## 7. Structured Output Validation

- **Recommended Initial Choice:** Reuse existing Workora **frozen stdlib `@dataclass` + `Decimal` + strict JSON validators** (matching E1–E11 — zero `pydantic` requirement unless platform API layer later justifies it).

## 8. Proposed Dependency Summary (Approval Required Before Installing)

| Milestone | Proposed Package | License | Purpose |
|---|---|---|---|
| DEX-1 | `Pillow` (pinned) | MIT-CMU | Safe image decode, TIFF multi-page, pixel-bomb cap |
| DEX-1 / DEX-2 | `pypdf` (pinned) | BSD-3-Clause | PDF encryption/active-content/page-count inspection, basic text |
| DEX-2 | `pdfplumber` (pinned) | MIT | Native word coordinates & digital table extraction |
| DEX-3 | `pypdfium2` (pinned) | Apache-2.0 / BSD-3 | Local PDF → page image rendering (no Poppler dep) |
| DEX-3 | `pytesseract` (pinned) + system `tesseract-ocr` | Apache-2.0 | Replaceable local OCR adapter |
| *(Conditional DEX-3+)* | `opencv-python-headless` or `rapidocr-onnxruntime` | Apache-2.0 | Only if DEX-3 benchmarks justify |
| *(Deferred core gap)* | `defusedxml` | PSF-2.0 | Resolve existing E3 `B314`/`B405` Bandit items |

**Approval rule:** Zero packages above will be installed until explicitly approved for the corresponding milestone.
