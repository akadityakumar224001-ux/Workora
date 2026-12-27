# DEX-4 — Layout, Table Detection & DEX-5 Integration Contract (`dex4.v1`)

**Schema Version:** `dex4.v1`  
**Layout Version:** `dex4.layout.v1`  
**Rules Version:** `dex4.rules.v1`

---

## 1. Public API

- `analyze_document_dex4(source, *, source_file_id=None, config=None, ml_classifier=None, measure_memory=False) -> SourceDocumentAnalysis`
  - Accepts `UnifiedDocumentExtractionResult` (DEX-3) or `PdfDocumentExtractionResult` (DEX-2) directly — DEX-5 consumes the output without re-parsing source PDFs/images.
- `analyze_documents_batch(sources, *, config=None, ml_classifier=None) -> tuple[SourceDocumentAnalysis, ...]`
- `classify_elements(elements, *, page_heights, config, ml_classifier=None) -> ClassificationResult`
- `load_dex4_config(path: Path) -> Dex4Config`

## 2. Layout Analysis & Semantic Regions (20 `RegionType` Values)

`HEADER`, `VENDOR_INFORMATION`, `BUYER_INFORMATION`, `DOCUMENT_METADATA`, `DOCUMENT_REFERENCE`, `BILLING_ADDRESS`, `SHIPPING_ADDRESS`, `LINE_ITEM_TABLE`, `TAX_SUMMARY`, `SUBTOTAL_SECTION`, `TOTALS_SECTION`, `PAYMENT_TERMS`, `BANK_DETAILS`, `FOOTER`, `PAGE_HEADER`, `PAGE_NUMBER`, `STAMP`, `SIGNATURE`, `OTHER`, `UNKNOWN_REGION`.

Supports both DEX-2 (`NATIVE_PDF_TEXT`) and DEX-3 (`LOCAL_OCR` / `MIXED`). Cross-page repeated headers/footers detected over `>= 2` pages. Ambiguous reading order or overlapping blocks mark `uncertain = True` and `LayoutStatus.REVIEW_REQUIRED`.

## 3. Enriched Table Structure Model (`StructuredTable`)

- Source: DEX-2 `TableCandidate`s or DEX-3 `OcrWord` coordinates (reusing DEX-2 `CoordinateTableExtractor`).
- Rejects `TABLE_LIKE_TEXT` and `UNSTRUCTURED` (never emits misleading empty grids).
- Adds: header-row detection, merged-cell `col_span` detection (`merged=True`), multi-line single-column continuation stitching (`row_span`), malformed row retention (`is_malformed=True`, never silently dropped), and cross-page continuation linking (`is_continuation`, `continued_from_table_id`, `continued_from_page`, `repeated_header`).
- **Scope boundary:** Zero invoice column mapping and zero arithmetic (deferred to DEX-5/DEX-6).

## 4. DEX-5 Handoff Models (`dex4_models.py`)

| Concept | Model | Key Lineage / Contract Fields |
|---|---|---|
| Source document | `SourceDocumentAnalysis` | `schema_version`, `rules_version`, `layout_version`, `source_file_id`, `source_document_id`, `source_sha256`, `job_id`, `execution_id`, `is_mixed_bundle`, `overall_classification_status`, `overall_layout_status` |
| Derived document | `DerivedDocument` | deterministic `derived_document_id` (`ddoc_<32hex>`), `source_file_id`, `source_document_id`, `source_sha256`, `page_numbers`, `classification`, `layout_status`, `tables`, `table_continuations`, `is_attachment_candidate`, `review_required`, `lineage_reason` |
| Page | `PageLayoutResult` | `page_number`, `width_pt`, `height_pt`, `rotation_deg`, `provenance`, `elements`, `regions`, `tables`, `repeated_headers`, `repeated_footers`, `detected_page_number_label`, `classification`, `layout_status`, `reading_order_mode` |
| Element / Region | `LayoutElement`, `LayoutRegion` | `element_id`/`region_id`, `bbox`, `text`, `provenance`, `evidence`, `uncertain` |
| Table / Row / Cell | `StructuredTable`, `StructuredTableRow`, `StructuredTableCell` | `table_id`, `cell_id`, `row_span`, `col_span`, `merged`, `is_header`, `is_malformed`, `bbox`, `provenance` |
| Boundary | `DocumentBoundary` | `boundary_id`, `before_page`, `after_page`, `decision`, `evidence`, `alternative_candidates`, `review_required` |

`to_public_dict()` excludes internal storage keys, absolute filesystem paths, and diagnostic exception text.
