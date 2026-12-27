# DEX-2 — Native PDF Extraction Contract (`dex2.v1`)

**Schema Version:** `dex2.v1`  
**Config Version:** `dex2.cfg.v1`  
**Checkpoint Version:** `dex2.cp.v1`  
**Coordinate System:** `coord_origin = "top_left"`, PDF points `(x0, y0, x1, y1)`.

---

## 1. Public Interfaces

- `extract_pdf_document(document, *, storage, config=None, loader=None, table_extractor=None, execution_id=None, resume_from_execution_id=None, cancel_event=None, measure_memory=False) -> PdfDocumentExtractionResult`
- `build_ocr_handoff_list(result: PdfDocumentExtractionResult) -> tuple[OcrPageHandoff, ...]`
- `load_pdf_extraction_config(path: Path) -> PdfExtractionConfig`
- Replaceable protocols ([extraction_interfaces.py](file:///workspaces/Workora/workora-engine/src/workora_engine/services/document_extraction/extraction_interfaces.py)):
  - `PdfDocumentLoader.open(path, config) -> PdfDocumentHandle`
  - `PdfDocumentHandle.{page_count, is_encrypted, library_name, library_version, extract_page(page_number, config), close()}`
  - `TableExtractor.extract_tables(*, page_number, blocks, words, rulings, config) -> tuple[TableCandidate, ...]`

## 2. Document-Level Output (`PdfDocumentExtractionResult`)

- Provenance: `schema_version`, `document_id`, `source_sha256`, `source_filename`, `job_id`, `execution_id`, `extraction_library`, `extraction_library_version`, `config_version`, `extracted_at`.
- Outcome: `status` (`EXTRACTED`, `EXTRACTED_WITH_WARNINGS`, `NO_NATIVE_TEXT`, `PARTIAL_EXTRACTION`, `EXTRACTION_FAILED`, `REVIEW_REQUIRED`), `total_pages`, `extracted_pages_count`.
- Routing tuples: `ocr_candidate_pages`, `mixed_review_pages`, `blank_pages`, `failed_pages`, `review_required_pages`, `resumed_from_checkpoint_pages`.
- Payload: `page_results: tuple[PageExtractionResult, ...]`, `warnings`, `errors`, `summary`, `duration_ms`, `peak_traced_memory_bytes`.
- `to_public_dict()` excludes `storage_key`, internal filesystem paths, and diagnostic exception text.

## 3. Page-Level Output (`PageExtractionResult`)

- Identity & geometry: `document_id`, `source_sha256`, `source_filename`, `page_number` (1-indexed), `width_pt`, `height_pt`, `rotation_deg`, `coord_origin`.
- Extracted structure: `extracted_text`, `text_blocks: tuple[TextBlock, ...]`, `words: tuple[WordToken, ...]`, `image_regions: tuple[ImageRegion, ...]`, `table_candidates: tuple[TableCandidate, ...]`.
- Quality & routing: `quality: PageQualityIndicators` (no invented confidence %), `status: PageExtractionStatus`, `recommendation: PageProcessingRecommendation`, `extraction_method` (`NATIVE_PDF_TEXT` | `NONE`), `reading_order_mode` (`SINGLE_COLUMN` | `MULTI_COLUMN` | `AMBIGUOUS_SOURCE_ORDER` | `EMPTY`), `warnings`, `errors`, `extracted_at`.

## 4. DEX-3 OCR Handoff Contract (`OcrPageHandoff`)

Emitted by `build_ocr_handoff_list(result)` for every page whose `recommendation` is `OCR_CANDIDATE` or `MIXED_CONTENT_REVIEW`:
- `document_id`, `source_sha256`, `page_number`, `recommendation`, `width_pt`, `height_pt`, `rotation_deg`, `existing_native_text_char_count`, `reason`.

## 5. Table Candidate Contract (`TableCandidateKind`)

- `EXTRACTED_TABLE`: `>= table_min_rows`, `>= table_min_cols`, `column_alignment_ratio >= 0.70` (or `>= 0.50` with intersecting ruling lines). Borderless 2-column prose (`avg_words_per_cell >= 4.0`) is excluded so prose layouts remain classified as `MULTI_COLUMN`.
- `POSSIBLE_TABLE`: `column_alignment_ratio >= 0.45` with uncertainty warning.
- `TABLE_LIKE_TEXT`: `0.25 <= column_alignment_ratio < 0.45`; emits `rows = ()` and warning so misleading empty grids are never presented as extracted tables.
- `UNSTRUCTURED`: discarded from `table_candidates` (raw `text_blocks` remain intact).
- Zero invoice business-field mapping (deferred to DEX-5).

## 6. Page Quality Statuses & Routing Rules

| Condition | `PageExtractionStatus` | `PageProcessingRecommendation` |
|---|---|---|
| Parser error on page | `EXTRACTION_FAILED` | `EXTRACTION_FAILED` |
| `char_count == 0` and `image_count > 0` | `NO_NATIVE_TEXT` | `OCR_CANDIDATE` |
| `char_count == 0` and `image_count == 0` | `NO_NATIVE_TEXT` | `BLANK_OR_EMPTY` |
| `replacement_char_ratio >= 0.05` or bad CID font | `REVIEW_REQUIRED` | `OCR_CANDIDATE` |
| `image_count > 0` and (`area_ratio >= 0.15` or low text) | `EXTRACTED_WITH_WARNINGS` | `MIXED_CONTENT_REVIEW` |
| `reading_order_ambiguous` or `control_char_ratio > 0.05` | `REVIEW_REQUIRED` | `NATIVE_TEXT_SUFFICIENT` |
| Warnings present (low text, repeated blocks, small logo, table note) | `EXTRACTED_WITH_WARNINGS` | `NATIVE_TEXT_SUFFICIENT` |
| Clean readable native text | `EXTRACTED` | `NATIVE_TEXT_SUFFICIENT` |
