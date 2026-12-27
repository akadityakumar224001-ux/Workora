# DEX-0 — PDF & Invoice Extraction Architecture Specification

**Service:** Service 02 — PDF & Invoice Extraction (`ServiceCode.DOCUMENT_EXTRACTION`)  
**Status:** Architecture & Planning Baseline (**not yet implemented**)  
**Aligned With:** `WORKORA-ENGINE-001` v1.0, `WORKORA-TECH-001` §5.2, `WORKORA-PRD-001`

---

## 1. Service Objective & Modes

Transform untrusted business documents into structured, validated, traceable business data across:
- **Formats:** Digital PDF, Scanned/Mixed PDF, JPG/JPEG, PNG, TIFF (single- and multi-page).
- **Workloads:** (A) one-time bulk submissions and (B) repeatable vendor/template workflows.
- **Languages/Regions:** Multi-language OCR where selected engine supports it; explicit regional date & currency handling (never silent guessing).
- **Customer boundary:** Customers never see or configure OCR engines, Python libraries, extraction models, or scripts.

## 2. Component Architecture & Package Layout (Target)

```text
src/workora_engine/services/document_extraction/
  ├── models.py                # Canonical InvoiceDocument, InvoiceLineItem, ExtractedField, PageResult
  ├── config.py                # Strict JSON config (limits, OCR policy, regional dates, validation rules)
  ├── interfaces.py            # Protocols: PdfTextExtractor, PdfRenderer, OcrEngine, TableExtractor, ExternalExtractor
  ├── ingestion_adapter.py     # PDF/JPG/PNG/TIFF magic-byte, encryption, page-count, pixel-bomb guards
  ├── splitting.py             # Multi-invoice-in-one-PDF boundary detection (DEX-4+)
  ├── classifier.py            # Evidence-based document classification (8 categories, no forced guess)
  ├── preprocessing.py         # Orientation detection, deskew, grayscale/contrast/DPI normalisation
  ├── pdf_native.py            # Native selectable-text + coordinate/table extraction adapter
  ├── ocr_adapter.py           # Replaceable local OCR adapter (Tesseract / RapidOCR-ONNX)
  ├── extraction/
  │   ├── layout.py            # Reading order, header/footer/table region segmentation
  │   ├── field_extractor.py   # Deterministic label/anchor/regex + layout heuristic extractor
  │   └── line_items.py        # Multi-page table stitching & line-item extraction
  ├── normalisation.py         # Reuses data_processing.standardisation (Decimal, ISO dates, currency)
  ├── validation.py            # Configurable invoice arithmetic, tax, credit/debit, cross-field rules
  ├── duplicates.py            # Adapter onto shared data_processing.deduplication
  ├── review.py                # Review statuses, human override audit trail (NO UI)
  ├── outputs.py               # Reuses writers.py (CSV, XLSX, JSON, headers ↔ line-items FK)
  └── pipeline.py              # DEX PipelineDefinition wired into shared processing.PipelineOrchestrator
```

## 3. 18-Stage Document Processing Pipeline & Reuse Matrix

```mermaid
flowchart TD
    S1["1. Document Ingestion"] --> S2["2. File Validation & Security"]
    S2 --> S3["3. Document Identification & Split"]
    S3 --> S4["4. Document Classification"]
    S4 --> S5{"Page Type?"}
    S5 -->|"Native text sufficient"| S6["5. Digital Text Extraction"]
    S5 -->|"Scanned / mixed page"| S7["7. Orientation & Image Prep"]
    S7 --> S8["6. OCR Extraction"]
    S6 --> S9["8. Layout & Table Detection"]
    S8 --> S9
    S9 --> S10["9. Field Extraction"]
    S9 --> S11["10. Line-Item Extraction"]
    S10 --> S12["11. Data Normalisation"]
    S11 --> S12
    S12 --> S13["12. Business-Rule Validation"]
    S13 --> S14["13. Confidence & Uncertainty Assessment"]
    S14 --> S15["14. Duplicate Document Detection"]
    S15 --> S16["15. Exception Generation"]
    S16 --> S17["16. Human Review Queue Model"]
    S17 --> S18["17. Output Generation"]
    S18 --> S19["18. Artifact Packaging & Delivery"]
```

| Stage | Ownership | Shared Module Reused |
|---|---|---|
| 1. Document ingestion | Shared + DEX adapter | `storage/local.py`, `ingestion/hashing.py` |
| 2. File validation | DEX extension of E3 | `ingestion/detector.py` (add TIFF + allow PDF/PNG/JPG/TIFF) |
| 3. Identification & split | DEX-specific | `core/models.py` (`FileId` → child `document_id`) |
| 4. Classification | DEX-specific | Rule framework pattern from `validation/` |
| 5. Digital text extraction | DEX-specific | `PdfTextExtractor` protocol |
| 6. OCR | DEX-specific | `OcrEngine` protocol (local default) |
| 7. Orientation & image prep | DEX-specific | Ephemeral `tmp/<job>/<exec>/pages/` |
| 8. Layout & table detection | DEX-specific | `TableExtractor` protocol |
| 9. Field extraction | DEX-specific | `ExtractedField` evidence model |
| 10. Line-item extraction | DEX-specific | Multi-page table continuation |
| 11. Normalisation | Shared reuse | `services/data_processing/standardisation.py` |
| 12. Business validation | DEX rules + shared engine | `validation/` (`Decimal` math, explicit tolerances) |
| 13. Confidence & uncertainty | DEX-specific | Heuristic/engine provenance (no invented probabilities) |
| 14. Duplicate detection | Shared reuse via adapter | `services/data_processing/deduplication.py` |
| 15. Exception generation | Shared reuse | `exceptions/models.py`, `exceptions/manager.py` |
| 16. Human review data model | DEX-specific (no UI) | Mirrors `ManualOverrideRecord` audit pattern |
| 17. Output generation | Shared reuse | `services/data_processing/writers.py` |
| 18. Packaging & delivery | Shared reuse | `delivery/service.py` + DEX `DeliveryFolderRule`s |

## 4. Document Identification, Multi-Document PDFs & Classification

- **Supported initial categories (`DocumentCategory`):** `INVOICE`, `CREDIT_NOTE`, `DEBIT_NOTE`, `RECEIPT`, `PURCHASE_ORDER`, `DELIVERY_NOTE`, `OTHER_BUSINESS_DOCUMENT`, `UNKNOWN`.
- **Multi-invoice PDFs:** `splitting.py` assigns logical `document_id`s per page range (`source_file_id` + `page_range=(start, end)`) using configurable boundary cues (page 1 markers, vendor/invoice-number changes, "Page 1 of N"). Ambiguous splits route to `REVIEW_REQUIRED` rather than merging unrelated invoices.
- **Evidence-based rules:** configurable weighted keyword/anchor/structural rules (e.g., tax ID, "Credit Note", "PO Number", subtotal/tax/total anchors). Each `ClassificationResult` records `category`, `evidence_items[]`, `rule_ids[]`, `signal_score` (explicitly NOT a calibrated probability), and `review_required`.
- **No forced classification:** documents below configured threshold or matching conflicting categories remain `UNKNOWN` / `REVIEW_REQUIRED`. No unrestricted AI agent is used.

## 5. Hybrid Extraction & Page-Level Strategy

1. Inspect each page independently (`page_number`, 1-indexed):
   - Extract native PDF text + character count + printable/garbage ratio (detect broken ToUnicode/encoding CID gibberish!).
   - If native text passes quality gates → `EXTRACTION_METHOD = NATIVE_PDF_TEXT` (skip OCR entirely!).
   - If image-only, empty, or corrupted encoding → render page at configured DPI (default `300 DPI`, capped pixels) → preprocess (orientation `0/90/180/270`, deskew, grayscale/contrast) → run `OcrEngine` → `EXTRACTION_METHOD = LOCAL_OCR`.
   - Mixed PDFs track extraction method **per page** (`PageExtractionResult`).
2. **Optional external/ML extractor (`ExternalExtractor` protocol):** strictly disabled by default; requires explicit customer authorisation, per-job opt-in config flag, and vendor privacy review before any document leaves local execution.
3. **Failure detection:** empty text, unreadable scans, password-protected PDFs, corrupted cross-reference tables, and unusual reading order produce explicit exceptions (`EXTRACTION_EMPTY`, `PDF_ENCRYPTED`, `LOW_SCAN_QUALITY`) — never fabricated field values.

## 6. Canonical Invoice Data Model

All monetary amounts use Python `Decimal` (zero binary `float`). Every extractable field uses `ExtractedField[T]` storing raw text separately from normalised value:

- **`ExtractedField`:** `raw_text`, `normalised_value`, `source_page`, `bbox` (optional `(x0, y0, x1, y1)`), `evidence_snippet_safe` (masked/length-capped), `extraction_method` (`NATIVE_PDF_TEXT` | `LOCAL_OCR` | `OPTIONAL_ML` | `HUMAN_OVERRIDE`), `engine_confidence: float | None` (`None` when provider does not supply meaningful confidence — never invented!), `confidence_basis` (e.g., `"ocr_mean_word_conf"` vs `"rule_anchor_match"`), `validation_status`, `review_status`.
- **`InvoiceDocument` (header entity, PK `document_id`):**
  - *Document:* `document_id`, `document_type`, `invoice_number`, `invoice_date`, `due_date`, `purchase_order_ref`, `currency`, `source_file_id`, `source_filename`, `source_sha256`, `page_range`.
  - *Vendor:* `vendor_name`, `vendor_address`, `vendor_tax_id`, `vendor_registration`, `vendor_contact`.
  - *Buyer:* `buyer_name`, `buyer_address`, `buyer_tax_id`, `customer_reference`.
  - *Financials (`Decimal | None`):* `subtotal`, `discount`, `taxable_amount`, `tax_amount`, `tax_breakdown: tuple[TaxBreakdownLine, ...]` (supports multi-rate GST/VAT/sales tax), `shipping_and_other_charges`, `total_amount`, `amount_paid`, `balance_due`.
  - *Metadata:* `payment_terms`, `payment_details_safe` (masked unless explicitly authorised), `notes`, `warnings`, `review_status`, `config_version`, `extraction_methods_used`.
- **`InvoiceLineItem` (child entity, FK `document_id` + PK `line_item_id`):**
  `line_index`, `description`, `item_code`, `quantity`, `unit`, `unit_price`, `discount`, `tax_rate`, `tax_amount`, `line_total`, `source_page`, `bbox`, `raw_row_text`, `extraction_method`, `validation_status`.

All fields except internal provenance (`document_id`, `source_file_id`, `source_sha256`, `page_range`) are optional; missing required-by-policy fields trigger explicit validation exceptions instead of halting unrelated documents.

## 7. Confidence vs. Validation vs. Correctness

Three strictly separate concepts stored independently on every field and document:
1. **Extraction confidence:** signal from OCR/anchor extractor (e.g., OCR word confidence `0–100`, or `None` for native text where OCR confidence does not apply). High confidence can still read `"1000.00"` when the true figure is `"100.00"` or misassign `Due Date` as `Invoice Date`.
2. **Validation success:** deterministic pass/fail of format & arithmetic rules (`Decimal` checks).
3. **Business correctness:** whether extracted data accurately matches real-world commercial facts (requires human review or separately quoted reconciliation against PO/GRN/bank records).

## 8. Validation Rules & Exception Handling

Configurable rules (zero `eval`/`exec`, reusing `validation/` + `Decimal` arithmetic + explicit tolerances, e.g., `rounding_tolerance = Decimal("0.02")`):
- Mandatory policy fields (`invoice_number`, `invoice_date`, `vendor_name`, `total_amount`, `currency`).
- Regional date rules (never guess `03/04/2026` without configured `date_order`).
- Currency ISO validation & consistency across header/lines.
- Arithmetic: `sum(line_total) == subtotal`, `subtotal - discount + tax + shipping == total_amount`, `tax_rate * taxable_amount == tax_amount`, `quantity * unit_price - discount == line_total`.
- Credit/debit note sign handling (credit notes may carry negative or positive-typed totals depending on vendor convention — explicit policy required).
- Multi-rate tax breakdowns & rounding differences.
- **No silent correction:** original extracted text is preserved; failed rules generate `DataQualityException` with `source_page` and `document_id`.

## 9. Duplicate Document Detection

Reuses `services/data_processing/deduplication.py` with document-level rules:
- **Exact binary duplicate:** identical `source_sha256` (different filenames detected automatically).
- **Exact content duplicate:** normalised text hash matches (re-scanned / re-saved PDF).
- **Business-key duplicate:** `(normalised vendor_name or vendor_tax_id, invoice_number)`.
- **Conflicting duplicate:** same vendor + invoice number with different total/date/currency → `CONFLICTING_DUPLICATE`.
- **Amended invoices & credit notes:** linked via `references_invoice_number` and flagged `REVIEW_REQUIRED` / distinct type rather than silently treated as duplicates.
- Documents are **never auto-deleted**.

## 10. Human Review Data Model & Statuses (No UI in DEX-0)

Document lifecycle statuses (`DocumentStatus`):
`EXTRACTED` → `VALIDATED` | `REVIEW_REQUIRED` → `REVIEWED` → `APPROVED` | `REJECTED` (plus `FAILED` on unrecoverable extraction failure).
- Integrates cleanly with core `JobStatus` (`COMPLETED_WITH_WARNINGS` when `REVIEW_REQUIRED` docs exist, `FAILED` only on pipeline/mandatory failures).
- `HumanReviewAction` records: `document_id`, `field_path`, `original_value`, `corrected_value`, `action` (`CONFIRM`/`CORRECT`/`REJECT`/`WAIVE`), `reviewer_id`, `reason`, `timestamp`, `source_page`, `evidence_ref`.

## 11. Commercial Boundary — Extraction vs. Reconciliation Add-On

| Capability | Base `DOCUMENT_EXTRACTION` | Separately Quoted Reconciliation Add-On |
|---|---|---|
| Extract headers & line items from PDF/images | **Included** | Reuses base output |
| Internal arithmetic & tax validation | **Included** | — |
| Duplicate submitted document detection | **Included** | — |
| Exceptions, review queue & invoice register | **Included** | — |
| Invoice vs. Purchase Order (2-way) | Out of scope | **Add-on** (reuses E6 `reconciliation.py`) |
| Invoice vs. Goods Receipt + PO (3-way) | Out of scope | **Add-on** |
| Invoice vs. payment / bank / vendor statement | Out of scope | **Add-on** |

The integration contract between them is the canonical `InvoiceDocument` / `InvoiceLineItem` JSON + CSV output (convertible directly into E6 `SourceRecord`s without re-running OCR).

## 12. Output & Delivery Design

Reuses E5 `writers.py` and E9 `delivery/` with DEX-specific `DeliveryFolderRule`s:
- `01_PRIMARY_OUTPUTS/`: `invoice_register.csv` / `.xlsx` (1 row per `document_id`), `invoice_line_items.csv` / `.xlsx` (1 row per `line_item_id`, FK `document_id`), `invoices_canonical.json` (nested header + items + field evidence).
- `02_QUALITY_REPORTS/`: `extraction_quality_summary.json`, `document_validation_report.csv`, `confidence_coverage_report.csv`.
- `03_DUPLICATES/`: `duplicate_documents_report.csv`.
- `04_EXCEPTIONS/`: `exception_register.csv` / `.xlsx`, `review_required_documents.csv`.
- `05_AUDIT_AND_LINEAGE/`: `document_provenance.csv` (file → page range → extraction method → config version), `pipeline_manifest.json`, `DELIVERY_MANIFEST.json`.

## 13. Security, Privacy & Ephemeral Page Controls

- Magic-byte verification only (extend `detector.py` for PDF/PNG/JPG/TIFF; reject spoofed extensions, ELF/PE/Mach-O, embedded scripts).
- Reject password-protected PDFs cleanly (`PASSWORD_PROTECTED_FILE` / `PDF_ENCRYPTED`). Never attempt password cracking.
- Never execute PDF JavaScript (`/JS`, `/JavaScript`, `/OpenAction`, `/Launch`, `/EmbeddedFile` scripts). Detect and flag/reject suspicious active-content PDFs.
- Image decompression-bomb protection (`max_image_pixels`, e.g. `50 MP`, max DPI `400`, max PDF pages per file e.g. `200`, max single file size e.g. `50 MiB`).
- Rendered page images written strictly inside isolated `0700` `tmp/<job>/<exec>/pages/` (`0600` files) and purged immediately after document completion (unless diagnostic retention explicitly authorised).
- Never log raw OCR text, vendor bank details, tax IDs, or full invoice contents. Redact bank/IBAN/account fields via `core/logging.py`.
- Zero external OCR/LLM transmission without explicit per-customer opt-in.
- Pre-production requirement: integrate malware scanning before ingesting real customer PDFs/images.

## 14. Performance, Scalability & Recovery

- **Per-document & per-page streaming:** never load all rendered page images across a 500-document batch into memory simultaneously; process one page at a time and release image buffers immediately.
- **Selective OCR:** native digital PDFs bypass rendering & OCR completely (orders of magnitude faster and lower RAM).
- **Bounded concurrency:** configure separate `max_concurrent_ocr_workers` (CPU-heavy, conservative default `1–2`) so memory cannot spike.
- **Partial-failure isolation:** one corrupted/encrypted PDF produces a document-level `FAILED`/`REJECTED` record and exception without aborting the remaining 499 valid invoices.
- **Checkpointing boundary:** checkpoint per completed `document_id` (serialized `InvoiceDocument` JSON + SHA-256) so large bulk runs resume safely after interruption without re-running OCR on finished documents.
- **Benchmarking plan (prior to capacity claims):** measure native-text PDFs (10, 100, 1,000 docs), scanned 300-DPI PNG/PDFs (10, 50, 200 pages), mixed multi-page tables, and peak RSS per worker.

## 15. Known Architectural Limitations

- Handwriting, severely degraded faxes, stamps obscuring totals, and arbitrary unstructured non-tabular invoices are assessment-dependent and default to `REVIEW_REQUIRED`.
- No OCR engine achieves 100% accuracy; human review remains essential for exceptions and low-confidence financial fields.
- Zero PDF/OCR packages are installed in the current environment yet (see `DEX0_TECHNOLOGY_DECISIONS.md`).
