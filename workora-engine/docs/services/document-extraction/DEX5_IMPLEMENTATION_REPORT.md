# DEX-5 — Implementation Report (`dex5.v1`)

**Milestone:** `DEX-5` — Invoice Header, Field & Line-Item Extraction
**Status:** **COMPLETE (deterministic rules, templates & optional local protocol)**
**Scope Boundaries Preserved:** Zero financial arithmetic validation, zero tax calculation verification, zero invoice-to-PO/payment/statement reconciliation, zero UI, zero cloud/email/external AI calls, zero external runtime dependencies (`dependencies = []`).

---

## 1. Summary of Delivered Capabilities

DEX-5 transforms DEX-4 `SourceDocumentAnalysis` / `DerivedDocument` outputs into versioned canonical records (`dex5.v1`) for `INVOICE`, `CREDIT_NOTE`, and `DEBIT_NOTE` documents while routing non-invoice categories (e.g., `PURCHASE_ORDER`, `RECEIPT`, `DELIVERY_NOTE`, `VENDOR_STATEMENT`, `UNKNOWN`) to `non_invoice_summaries` without forcing them into invoice schemas.

1. **Canonical Versioned Data Model (`dex5_models.py`):**
   - `DocumentInfoSection`, `VendorInfoSection`, `BuyerInfoSection`, `InvoiceReferencesSection`, `InvoiceDatesSection`, `FinancialAmountsSection`, `TaxEntry[]`, `PaymentInfoSection`, `LineItemRecord[]`.
   - Exact `Decimal` for every money value, rate, and quantity — zero binary `float` arithmetic.
   - `FieldStatus` (`EXTRACTED`, `EXTRACTED_WITH_WARNING`, `MISSING`, `AMBIGUOUS`, `INVALID`, `REVIEW_REQUIRED`, `NOT_APPLICABLE`) and `ExtractionStatus` (`EXTRACTED`, `EXTRACTED_WITH_WARNINGS`, `PARTIAL`, `REVIEW_REQUIRED`, `NOT_APPLICABLE`, `FAILED`).
   - Masking of sensitive bank/IBAN/account fields in `to_public_dict()` (preserving last 4 alphanumeric characters and replacing `source_text` with `[REDACTED_SENSITIVE_PAYMENT]` and suppressing raw `alternative_candidates`).
2. **Safe Date, Decimal, Currency & Percentage Parsing (`dex5_parsing.py`):**
   - Refuses ambiguous numeric dates (e.g., `03/04/2026`) unless explicit `date_order` (`DMY` / `MDY`) is configured or scoped via `VendorTemplate`.
   - Refuses ambiguous thousands/decimal numbers (e.g., `1,234`) unless `number_locale` (`DOT_DECIMAL` / `COMMA_DECIMAL`) is configured or scoped via `VendorTemplate`.
   - Handles European formats (`€1.234,56`), parenthesised negatives (`(250.75)`), trailing minus (`100.25-`), preserves extra decimal digits (`99.995` — zero silent rounding), and flags ambiguous currency symbols (`$`, `¥`, `Rs.`) instead of silently assuming a currency or performing FX conversion.
3. **Header, Party, Reference, Date, Financial & Payment Extraction (`dex5_header_extractors.py`):**
   - Every field is wrapped in `ExtractedField[T]` carrying `raw_value`, normalised `value`, `source_text`, `source_page`, `source_bbox`, `source_region`, `source_element_id`, `extraction_method`, `rule_version`, `confidence=None` (never fabricated for deterministic rules), `uncertainty_reason`, and `alternative_candidates`.
   - Heading/metadata guards prevent non-amount headings (`TAX INVOICE`, `VAT No:`, `Tax Point Date:`, `Total Qty`) from matching `tax_amount` or `total_amount` while still retaining genuine invalid amount lines (e.g., `Total: TBD`) as `INVALID`.
   - Conflicting candidates (e.g., two different `Grand Total` lines) yield `AMBIGUOUS` with `alternative_candidates` preserved and `review_required=True`.
   - `CREDIT_NOTE` / `DEBIT_NOTE` preserve `sign_context` (`CREDIT`, `DEBIT`, `STANDARD`).
4. **Multi-Page Line-Item Extraction (`dex5_line_items.py`):**
   - Consumes DEX-4 `StructuredTable`s and `table_continuations`.
   - Supports arbitrary column order, configurable `DEFAULT_COLUMN_ALIASES`, scoped `VendorTemplate.column_aliases`, missing optional columns (never invents missing `unit_price` or `quantity`), repeated multi-page header deduplication, summary-row filtering (`Subtotal`, `Grand Total`, `Total Due`, `Tax Total`, `Total:`), non-contiguous page gap warnings, deterministic `li_<sha256[:24]>` IDs, and verbatim retention of malformed/unmapped rows flagged `review_required=True`.
5. **Orchestration, Config & Scoped Templates (`dex5_pipeline.py`):**
   - `load_dex5_config()` strictly validates `.json` config files and rejects unknown keys or invalid enums/bounds with `ProcessingError(ErrorCode.CONFIGURATION_ERROR)`.
   - Deterministic `ext_<sha256[:24]>` extraction IDs derived from `(source_sha256, derived_document_id, rules_version)`.
   - Optional `LocalInvoiceExtractor` protocol guarded behind `enable_ml_extractor=False` (disabled by default).
   - Zero sensitive payment/financial values emitted in routine logs.

---

## 2. Files Created & Modified

### Created Source Modules (`src/workora_engine/services/document_extraction/`)
- `dex5_models.py` — Versioned canonical invoice model (`dex5.v1`), `ExtractedField[T]`, `VendorTemplate`, `Dex5Config`, `Dex5ExtractionManifest`, `Dex5BatchExtractionResult`.
- `dex5_parsing.py` — Exact-`Decimal`, date, percentage, and currency parsers refusing ambiguity.
- `dex5_header_extractors.py` — References, dates, vendor/buyer, financial totals, multi-rate tax entries, and payment-info extractors.
- `dex5_line_items.py` — Multi-page line-item extractor over DEX-4 tables.
- `dex5_pipeline.py` — `load_dex5_config`, `extract_invoice_record`, `extract_documents_dex5`, `LocalInvoiceExtractor` protocol.

### Modified Source Files
- `src/workora_engine/services/document_extraction/__init__.py` — Exported DEX-5 public types and functions.

### Created Tests
- `tests/unit/test_dex5_parsing_and_line_items.py`
- `tests/integration/test_dex5_extraction_pipeline.py`

### Created / Updated Documentation (`docs/services/document-extraction/`)
- `DEX5_BASELINE_ASSESSMENT.md`
- `DEX5_IMPLEMENTATION_REPORT.md`
- `DEX5_CANONICAL_SCHEMA_AND_DEX6_CONTRACT.md`
- `DEX5_EXTRACTION_AND_TEMPLATES_GUIDE.md`
- `DEX5_TEST_CATALOGUE.md`
- Updated `DEX0_IMPLEMENTATION_ROADMAP.md` (marked DEX-5 complete).

---

## 3. Defects Found & Fixed During DEX-5 Verification

1. **`parse_safe_date` ISO return shape (`dex5_parsing.py`):** Extra parentheses wrapped `(FieldStatus.EXTRACTED, None)` into a 2-tuple instead of a flat 3-tuple, causing `ValueError` unpacking failures during extraction. Fixed and covered by unit & integration tests.
2. **False-positive heading match on `tax_amount` (`dex5_header_extractors.py`):** Optional `[:#]?` allowed `"TAX INVOICE"` to match `tax_amount` with `raw_value="INVOICE"`, masking the real `"VAT @ 20%: GBP 50.20"` line. Added heading exclusions (`tax invoice`, `vat no/id/reg/number`, `tax id/no/reg/number/point date`, `total pages/items/qty/quantity/hours/units`) and required either `:`/`#` or a digit in the captured tail.
3. **Python 3.14 `DeprecationWarning` (`dex5_header_extractors.py`):** Passed `maxsplit=1, flags=re.I` as keyword arguments to `re.split`.
4. **`mypy --strict` typing (`dex5_pipeline.py`):** Annotated `all_header_fields` as `tuple[ExtractedField[Any], ...]`.
5. **`flake8` line-length wraps (`dex5_header_extractors.py`):** Wrapped lines exceeding 100 characters.

---

## 4. Known Limitations & Honest Assessment

- **No accuracy claim or production-readiness claim:** Verified exclusively on synthetic PDFs and unit fixtures in an offline sandbox. Real-world vendor invoice diversity has not been benchmarked against a labelled corpus.
- **Template matching scope:** `_select_vendor_template` scans the regex `vendor_match_pattern` against the first 20 `LayoutElement`s of the derived document; overly broad patterns could match a buyer name or reference note. Deployments should anchor vendor patterns (e.g., `^Vendor:\s*ACME GMBH`).
- **Heuristic vendor fallback:** When no explicit `Vendor:`/`Supplier:` label is present, the first non-title/non-bank/non-buyer `HEADER` element is returned with `FieldStatus.REVIEW_REQUIRED`.
- **Single-pass regex & layout rules:** Complex rotated tables, multi-column invoice metadata blocks, and multi-line vendor/buyer postal addresses remain partial (e.g., `vendor_legal_name`, `vendor_address`, `vendor_country`, `buyer_legal_name`, `buyer_tax_id`, `buyer_address` emit `MISSING` until specialised extractors or templates are added).
- **Upstream DEX-3 offline blocker remains:** Live OCR (`tesseract`, `tessdata`, `pypdfium2`, `Pillow`) is still absent in this sandbox; DEX-5 consumes whatever `LayoutElement`s DEX-4 produces (native text or OCR-backed once those binaries are installed).
- **No arithmetic/tax validation:** Deliberately deferred to **DEX-6** (e.g., `subtotal + tax_amount == total_amount`, `quantity * unit_price == line_total`, currency consistency checks, and tax-rate cross-checks).

---

## 5. Verification Summary

- **`pytest -q`:** `219 passed in 11.01s` (0 warnings; baseline before DEX-5 was `214 passed`).
- **`mypy --config-file pyproject.toml`:** `Success: no issues found in 109 source files` (`strict = true`).
- **`flake8 --max-line-length=100 src tests`:** `0` findings (exit 0).
- **`bandit -r src -q`:** `0` High, `6` Medium (pre-existing E3 `B314`), `11` Low (`7` pre-existing + `4` DEX-3 `B404`/`B603`), `0` `#nosec`, **0 new DEX-5 findings** (`37,342` LOC; pre-wrap pass with identical AST/security surface).
- **Original `Workora/` source docs:** All 6 SHA-256 checksums unchanged.
- **DEX-5 synthetic benchmark (`bench_dex5.py`):** See [DEX5_TEST_CATALOGUE.md](DEX5_TEST_CATALOGUE.md).

---

## 6. Readiness for DEX-6

DEX-5 delivers a clean, deterministic, exact-`Decimal` canonical contract (`dex5.v1`) ready for **DEX-6** (Normalisation & Configurable Business-Rule Validation). DEX-6 can directly consume `CanonicalInvoiceRecord` objects, check `FieldStatus` before arithmetic checks, never treat `MISSING`/`AMBIGUOUS` values as zero, and emit validation findings independently from extraction provenance.
