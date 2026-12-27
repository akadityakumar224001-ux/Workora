# DEX-6 — Implementation Report (`dex6.v1`)

**Milestone:** `DEX-6` — Extraction Validation, Financial Consistency & Exception Detection
**Status:** **COMPLETE (deterministic exact-`Decimal` validation, batch-scoped duplicate indicators)**
**Scope Boundaries Preserved:** Zero invoice-to-PO/goods-receipt/payment/statement reconciliation, zero external accounting integrations, zero human review UI, zero customer UI, zero cloud/email/payment execution, zero legal or tax compliance certification, zero external runtime dependencies (`dependencies = []`).

---

## 1. Summary of Delivered Capabilities

DEX-6 independently validates immutable DEX-5 `CanonicalInvoiceRecord` objects (`dex5.v1`) without modifying any extracted value, producing versioned `DocumentValidationReport` (`dex6.v1`) and `Dex6BatchValidationResult` outputs covering:

1. **Field-Level & Evidence Validation (`dex6_rules_fields.py`):** Required and conditional fields per `document_type`, empty-string/type checks, finite `Decimal` checks, date type checks, ISO-4217 currency membership, suspicious punctuation-only ID checks, ambiguity/conflict candidate propagation, and traceable source evidence checks (`source_page` / `source_element_id` / `source_text`). Sensitive payment fields mask raw/normalised values and redact evidence snippets in `to_public_dict()`.
2. **Date, Reference, Currency, Sign & Cross-Field Validation (`dex6_rules_fields.py`):** Plausibility bounds, `due_date < invoice_date` (flagged `REVIEW_REQUIRED` by default or `VALID_WITH_WARNING` if `allow_due_before_invoice_date=True`, never auto-rejected silently), advance delivery/service info warnings, `document_reference == invoice_number` check, missing/ambiguous/unsupported/mixed currencies (zero FX conversion; mixed currencies -> `CRITICAL`), credit-note sign conventions (`AUTO`, `NEGATIVE_ALLOWED`, `POSITIVE_BY_TYPE` without rewriting values), vendor tax ID without vendor name, identical vendor/buyer role warning, zero-page structure errors, and upstream error propagation.
3. **Exact-`Decimal` Financial, Tax & Line-Item Validation (`dex6_rules_financial.py`):** Zero binary `float` anywhere in financial calculations. Line-item `qty * unit_price` (with `discount_amount` or `discount_rate` and tax), legitimate quantity-free flat-fee/service lines, duplicate-row retention warnings, rate bounds (`0..100%`), line-order anomaly checks, multi-rate tax entry math and `sum(tax_entries)` vs header `tax_amount`, `subtotal` vs line sum, `grand_total` under configurable `FinancialCalculationProfile` (`TAX_EXCLUSIVE`, `TAX_INCLUSIVE`, `AUTO`; `BEFORE_TAX` / `AFTER_TAX`; shipping, other charges, rounding, withholding), `taxable_amount + tax_amount == total_amount` under tax-inclusive pricing, and `total_amount - amount_paid == balance_due`.
4. **Batch-Scoped Duplicate Indicators, Exceptions, Quality Scoring & Review Advisor (`dex6_integrity_and_scoring.py`):** Distinguishes `EXACT_DUPLICATE_DOCUMENT`, `DUPLICATE_REFERENCE`, `POSSIBLE_DUPLICATE_DOCUMENT`, `SIMILAR_DOCUMENT`, `AMBIGUOUS_DUPLICATE`, and `NOT_DUPLICATE` strictly within `scope="BATCH_ONLY"`. Reuses `ExceptionStatus` from `workora_engine.exceptions.models` (never auto-resolves). Produces transparent 7-dimension quality scoring (`NOT_ASSESSED != VALID`; `CRITICAL` always forces `FAILED`) and advisory `ReviewRecommendation`.
5. **Orchestration & Strict Config (`dex6_pipeline.py`):** `load_dex6_config()` validates JSON configs strictly (no arbitrary code execution; rejects unknown keys/bad decimals/invalid enums). `validate_documents_dex6()` enforces `None` input guards, bounded `ThreadPoolExecutor` concurrency (`1..16`), optional timeout handling, and per-record error isolation preserving completed sibling reports.

---

## 2. Files Created & Modified

### Created Source Modules (`src/workora_engine/services/document_extraction/`)
- `dex6_models.py` — Versioned enums, `RoundingPolicy`, `FinancialCalculationProfile`, `Dex6Config`, and immutable result contracts.
- `dex6_rules_fields.py` — Field, evidence, date/reference, currency/sign, and cross-field validators.
- `dex6_rules_financial.py` — Exact-`Decimal` line-item, tax consistency, invoice totals, and payment balance validators.
- `dex6_integrity_and_scoring.py` — `BATCH_ONLY` duplicate indicators, exception builder, 7-dimension quality scoring, and human-review advisor.
- `dex6_pipeline.py` — `load_dex6_config`, `validate_invoice_record`, `validate_documents_dex6`.

### Modified Source Files
- `src/workora_engine/services/document_extraction/__init__.py` — Exported DEX-6 public types and functions.

### Created Tests
- `tests/unit/test_dex6_financial_and_rules.py`
- `tests/integration/test_dex6_validation_pipeline.py`

### Created / Updated Documentation (`docs/services/document-extraction/`)
- `DEX6_BASELINE_ASSESSMENT.md`
- `DEX6_IMPLEMENTATION_REPORT.md`
- `DEX6_RULES_AND_PROFILES_GUIDE.md`
- `DEX6_EXCEPTIONS_SCORING_AND_DEX7_CONTRACT.md`
- `DEX6_TEST_CATALOGUE_AND_PERFORMANCE.md`
- Updated `DEX0_IMPLEMENTATION_ROADMAP.md` (marked DEX-6 complete).

---

## 3. Defects Found & Fixed During DEX-6 Verification

1. Removed stray placeholder line (`_ID_BAD_RE`) in `dex6_rules_fields.py`.
2. Replaced all `assert` type-narrowing statements in `dex6_rules_financial.py` with explicit local variables and `is not None` checks (zero `assert` statements in `src/`).
3. Fixed missing `metadata_store=DocumentMetadataStore()` argument in `test_end_to_end_dex1_to_dex6_immutability_and_zero_sensitive_logs`.
4. Refined `d4` duplicate assertion in `test_duplicate_indicators_all_categories_scoped_batch_only` to verify `(matched != "d1")` for different known vendor while also confirming `(AMBIGUOUS_DUPLICATE, "d7")` against the vendor-less record sharing `INV-1`.
5. Removed unused `TaxPricingMode` import and wrapped `flake8` E501 lines across DEX-6 modules and tests.

---

## 4. Security & Privacy Review

- **Zero code execution:** Extracted strings and JSON configs are never passed to `eval`/`exec`; `load_dex6_config()` rejects unknown keys and non-finite `Decimal`s.
- **Zero sensitive log leakage:** Verified in `test_end_to_end_dex1_to_dex6_immutability_and_zero_sensitive_logs` that neither IBAN (`GB29NWBK60161331926819`) nor total amount (`301.20`) appears in INFO logs or `to_public_dict()`.
- **Static security scan (`bandit -r src -q`):** `0` High, `6` Medium (pre-existing E3 `B314`), `13` Low (`11` pre-existing + `2` benign `B105` enum literals `PASS` / `PASS_WITH_WARNINGS` in `dex6_models.py`, mirroring `core/status.py:46-47`), `0` `#nosec`, `40,598` LOC.
- **Zero `assert` / zero financial `float`:** Verified via grep audit across `dex6_*.py` (the only two `float()` calls are strictly `dimension_weights` scoring weights).
- **Immutability:** Verified via pre/post JSON snapshots that DEX-5 `CanonicalInvoiceRecord` outputs are unchanged after DEX-6 runs.

---

## 5. Known Limitations & Honest Assessment

- **Not production-ready or legally certified:** Validated exclusively against synthetic records and PDFs in an offline sandbox. Quality scores are internal deterministic metrics only — not legal tax compliance, accounting accuracy, or fraud guarantees.
- **Batch-only duplicate detection:** `duplicate_scope` is strictly `"BATCH_ONLY"` (no persistent historical customer database).
- **No Pydantic:** Pure Python 3.14 stdlib `@dataclass(frozen=True, slots=True)` + `StrEnum` is used to honour `dependencies = []`.
- **Single-profile global calculation assumption:** Mixed invoice conventions inside a single batch (e.g., some vendors tax-inclusive without text indicator, others after-tax discount) require separate caller-supplied `Dex6Config` profiles per invoice/vendor batch.
- **GIL contention with `ThreadPoolExecutor`:** In `bench_dex6.py`, `50` docs × `10` lines ran slightly faster sequentially (`1,111.09 ms`) than with `4` threads (`1,134.24 ms`). Prefer `max_concurrency=1` for pure CPU-bound validation unless I/O-bound wrappers are introduced.
- **Upstream DEX-3 offline blocker remains:** `tesseract`, `tessdata`, `pypdfium2`, and `Pillow` are absent in this sandbox.

---

## 6. Verification & DEX-7 Readiness

- **`pytest -q`:** `225 passed in 11.50s` (baseline before DEX-6 was `219 passed`).
- **`mypy --config-file pyproject.toml`:** `Success: no issues found in 114 source files` (`strict = true`).
- **`flake8 --max-line-length=100 src tests`:** `0` findings (exit 0).
- **Original `Workora/` source docs:** All 6 SHA-256 checksums unchanged.
- **DEX-7 readiness:** Every `DocumentValidationReport` emits deterministic `ValidationExceptionRecord`s (reusing shared `ExceptionStatus`), immutable `FieldValidationResult`s preserving raw vs normalised values, `DocumentQualityAssessment`, and advisory `ReviewRecommendation` — ready for **DEX-7** (Human Review, Exception Resolution & Controlled Corrections) without mutating DEX-5 or DEX-6 outputs.
