# DEX-3 — Language Support & Verification Status

**Policy:** No silent English assumption in `OcrLanguageConfig` (explicit `languages` required; `OcrConfig()` defaults explicitly to `("eng",)` in Python config). Runtime model auto-download is **strictly disabled** (`allow_model_download=True` raises `CONFIGURATION_ERROR`).

---

## 1. Script-Detection Mapping Implemented (`ocr_quality.py`)

| Tesseract Code | Language | Expected Unicode Script | Live Tesseract Tested in This Sandbox? |
|---|---|---|---|
| `eng` | English | `LATIN` | **No** (binary & `tessdata` not installed) |
| `fra`, `deu`, `spa` | French, German, Spanish | `LATIN` | **No** |
| `hin`, `mar` | Hindi, Marathi | `DEVANAGARI` | **No** (unit-tested script detection & missing-lang error via mocks only) |
| `ben` | Bengali | `BENGALI` | **No** |
| `tam` | Tamil | `TAMIL` | **No** |
| `tel` | Telugu | `TELUGU` | **No** |
| `ara` | Arabic | `ARABIC` | **No** |
| `rus` | Russian | `CYRILLIC` | **No** |
| `chi_sim`, `chi_tra`, `jpn` | Chinese / Japanese | `CJK` | **No** |

## 2. Verified Behavior vs. Unverified Live Recognition

- **Verified via automated unit/integration tests:**
  - Language tag validation blocks injection patterns (e.g., `"eng;rm -rf /"`).
  - Multi-language config parsing (`"eng+hin"`).
  - Missing language pack check via mocked `--list-langs` raises `OCR_LANGUAGE_UNAVAILABLE` without auto-downloading.
  - Unicode script detector flags Devanagari characters appearing under `eng`-only config with `mixed_language_warning = True` and `OcrStatus.REVIEW_REQUIRED`.
- **NOT verified (no OCR engine installed):**
  - Real-world recognition accuracy for English, Hindi, regional Indian languages, or international scripts.
  - Do **not** claim universal language support or live accuracy until target `tessdata` packs are installed and evaluated on licensed multilingual test sets.
