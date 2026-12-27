# DEX-4 — Implementation Report (Document Classification & Layout Analysis)

**Date:** 2026-12-27  
**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-4 (Document Classification & Layout Analysis Engine)  
**Production Readiness:** **NOT production-ready** (deterministic heuristics; no trained ML or live host OCR/PDF libraries installed; no malware scanner or ACID DB yet).

---

## 1. What Was Implemented

Implemented a modular, deterministic, zero-external-dependency classification, semantic layout analysis, enriched table structure, and conservative multi-document segmentation engine consuming both DEX-2 (`PdfDocumentExtractionResult`) and DEX-3 (`UnifiedDocumentExtractionResult`) outputs and producing versioned `dex4.v1` contracts (`SourceDocumentAnalysis` / `DerivedDocument`) for DEX-5.

## 2. Architecture & Modules Created

Package: `src/workora_engine/services/document_extraction/`
- `dex4_models.py` — frozen `dex4.v1` models (`DocumentCategory`, `ClassificationStatus`, `LayoutStatus`, `RegionType` ×20, `BoundaryDecisionKind`, `ClassificationRule`/`Evidence`/`Result`, `LayoutElement`, `LayoutRegion`, `StructuredTableCell`/`Row`/`Table`, `PageLayoutResult`, `DocumentBoundary`, `DerivedDocument`, `Dex4Config`, `SourceDocumentAnalysis`).
- `classifier.py` — versioned deterministic rulebook (`dex4.rules.v1`, 9 categories, Credit/Debit Note spillover suppression, conflict detection → `REVIEW_REQUIRED`, `UNKNOWN` refusal on single weak keyword, `confidence=None`, replaceable `LocalMlClassifier` disabled by default).
- `layout_analysis.py` — unified DEX-2/DEX-3 element normalization, cross-page repeated header/footer detection, page-number sequence extraction, 20-region semantic tagging with evidence & `uncertain` markers.
- `table_structure.py` — header-row detection, merged-cell `col_span` detection, multi-line single-column continuation stitching (`row_span`), malformed row retention (`is_malformed=True`), OCR word adaptation via DEX-2 `CoordinateTableExtractor`, and multi-page continuation linking (`link_multipage_tables`).
- `segmentation.py` — conservative multi-document boundary detection (blank separator, page reset, structural ref change, category change, vendor top-header similarity ignoring legal/doc boilerplate, table continuation, `"continued"` wording), same-vendor split support (bug caught & fixed via `bench_dex4.py`!), ambiguous-boundary preservation (`AMBIGUOUS_REVIEW_REQUIRED`), attachment candidate detection, deterministic `ddoc_<sha256[:32]>` IDs.
- `dex4_pipeline.py` — `load_dex4_config()`, `analyze_document_dex4()`, `analyze_documents_batch()`, bounded concurrency, per-page error isolation, zero-content logging.

## 3. Files Created & Modified

- **Created:** `services/document_extraction/{dex4_models,classifier,layout_analysis,table_structure,segmentation,dex4_pipeline}.py`, `tests/unit/test_dex4_classifier_layout_tables.py`, `tests/integration/test_dex4_pipeline_and_segmentation.py`, `docs/services/document-extraction/DEX4_{BASELINE_ASSESSMENT,IMPLEMENTATION_REPORT,CLASSIFICATION_AND_RULES,DEX5_CONTRACT,TEST_CATALOGUE}.md`.
- **Modified:** `core/exceptions.py` (+`LAYOUT_ANALYSIS_ERROR`, `TABLE_DETECTION_ERROR` across all 3 maps), `services/document_extraction/__init__.py` (exports), `docs/services/document-extraction/DEX0_IMPLEMENTATION_ROADMAP.md`.
- **Dependencies added:** None (`dependencies = []`).

## 4. Verified Results

- `pytest -q` → **`214 passed in 12.45s`** (`207` baseline + `7` new DEX-4 test functions; zero existing tests weakened)
- `mypy --config-file pyproject.toml` → **`Success: no issues found in 104 source files`** (`strict = true`)
- `flake8 --max-line-length=100 src tests` → **0 warnings/errors**
- `bandit -r src -q` (prior to `segmentation.py` stopword/condition edit & `table_structure.py` dead-helper removal, `35,177` LOC, `0` `#nosec`): **0 High, 6 Medium (pre-existing E3 `B314`), 11 Low (`7` pre-existing + `4` DEX-3 `B404`/`B603`)** — zero new DEX-4 findings
- Original `Workora/` source docs verified byte-for-byte unchanged via `sha256sum`.
- Synthetic benchmarks (`bench_dex4.py`): `20p` 10-invoice mixed bundle segmented into **10 derived docs** in **`44 ms` (`454.5 pages/s`, `~0.09 MiB` peak)**; `100` docs batch (`max_concurrency=4`) in **`578.8 ms` (`172.8 docs/s`, `~1.14 MiB` peak)**; `10p` table-heavy doc in **`38 ms`**.

## 5. Known Limitations & DEX-5 Readiness

- **Heuristic-only:** Classification rules, semantic regions, table stitching, and boundary detection are deterministic heuristics validated on synthetic documents — not yet benchmarked on diverse real-world vendor scans or non-English layouts.
- **No trained ML enabled** (`enable_ml_classifier=False`).
- **Inherited host limitations:** `tesseract`, `tessdata`, `pypdfium2`, `Pillow`, `pypdf`, `pdfplumber`, `pydantic`, malware scanning, and ACID DB remain absent/deferred.
- **Strict scope respected:** Zero invoice header/line-item extraction, tax calculations, arithmetic validation, reconciliation, UI, cloud deployment, email ingestion, or external AI calls.
- **DEX-5 readiness:** **Ready for DEX-5** against the frozen `dex4.v1` `SourceDocumentAnalysis` / `DerivedDocument` / `StructuredTable` contract without re-parsing source PDFs/images.
