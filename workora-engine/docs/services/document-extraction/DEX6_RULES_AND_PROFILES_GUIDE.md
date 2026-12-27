# DEX-6 — Validation Architecture, Rules, Profiles & Configuration Guide

---

## 1. Validation Architecture

```text
DEX-5 CanonicalInvoiceRecord (frozen, read-only)
   ├── dex6_rules_fields.py
   │     ├── validate_fields_and_evidence()      -> FieldValidationResult[] + evidence checks
   │     ├── validate_dates_and_references()     -> date/reference checks
   │     ├── validate_currency_and_signs()       -> currency/sign checks
   │     └── validate_cross_field_consistency()  -> cross-field/structure checks
   ├── dex6_rules_financial.py  (exact Decimal only)
   │     ├── validate_line_items()               -> LineItemValidationResult[] + order checks
   │     ├── validate_tax_consistency()          -> tax breakdown vs header checks
   │     └── validate_financial_totals()         -> subtotal, grand total, balance due checks
   └── dex6_integrity_and_scoring.py
         ├── detect_duplicate_indicators()       -> BATCH_ONLY DuplicateIndicator[]
         ├── build_exceptions()                  -> deterministic ValidationExceptionRecord[]
         └── assess_quality_and_review()         -> DocumentQualityAssessment + ReviewRecommendation
```

Orchestrated by `dex6_pipeline.py` (`validate_invoice_record`, `validate_documents_dex6`).

---

## 2. Field Validation Reference

Each field in `VendorInfoSection`, `BuyerInfoSection`, `InvoiceReferencesSection`, `InvoiceDatesSection`, `FinancialAmountsSection`, and `PaymentInfoSection` is checked for:
- **Required vs optional presence:** Controlled by `required_fields_by_doc_type` (default for `INVOICE`, `CREDIT_NOTE`, `DEBIT_NOTE`: `vendor_name`, `invoice_number`, `invoice_date`, `currency`, `total_amount`) plus conditional flags (`require_po_for_invoice`, `require_original_ref_for_credit_note`, `require_tax_amount_when_subtotal_and_total_differ`).
- **Missing vs unassessed:** Required missing -> `MISSING` (`CRITICAL` for `total_amount`, `HIGH` otherwise); optional absent -> `NOT_ASSESSED` (`INFO`).
- **Type & plausibility:** Finite `Decimal` for monetary fields, `date` for date fields, ISO-4217 membership in `supported_currencies` for `currency`, non-punctuation-only length >= 2 for identifiers.
- **Ambiguity & invalidity:** Propagates DEX-5 `AMBIGUOUS` / `INVALID` / `REVIEW_REQUIRED` and flags fields with >1 `alternative_candidates`.
- **Source evidence:** Non-default extracted fields lacking `source_page`, `source_element_id`, and `source_text` emit `VALID_WITH_WARNING` and a `SOURCE_EVIDENCE_MISSING` exception.
- **Sensitive masking:** Fields flagged `is_sensitive=True` retain masking in `to_public_dict()` (last 4 alphanumeric characters, snippet `[REDACTED_SENSITIVE_PAYMENT]`).

---

## 3. Financial Calculation Profiles (`FinancialCalculationProfile`)

| Field | Default | Meaning |
|---|---|---|
| `profile_id` | `"default_standard_v1"` | Recorded in `validation_run_id` and report |
| `tax_pricing_mode` | `AUTO` | `AUTO` reads DEX-5 `tax_inclusive_indicator` (falls back to `TAX_EXCLUSIVE`), or force `TAX_EXCLUSIVE` / `TAX_INCLUSIVE` |
| `discount_mode` | `BEFORE_TAX` | `BEFORE_TAX` vs `AFTER_TAX` discount subtraction order |
| `credit_sign_convention` | `AUTO` | `AUTO` accepts negative or positive credit notes; `NEGATIVE_ALLOWED` / `POSITIVE_BY_TYPE` flag opposite sign as `REVIEW_REQUIRED` without rewriting |
| `allow_missing_quantity_for_services` | `True` | Accepts quantity-free flat-fee service lines |
| `withholding_deducts_from_total` | `False` | Subtracts `abs(withholding_amount)` when enabled |
| `include_shipping_in_total` | `True` | Includes `shipping_amount` |
| `include_other_charges_in_total` | `True` | Includes `other_charges` |
| `include_rounding_in_total` | `True` | Includes `rounding_amount` |

Formulas use exact `Decimal` only:
- **Line subtotal:** `gross = qty * unit_price`; subtract `abs(discount_amount)` (or apply `discount_rate %`) -> compare to `line_subtotal` within `line_tolerance`.
- **Line total:** `after_disc` (+ `tax_amount` or `after_disc * tax_rate / 100` when `tax_pricing_mode != TAX_INCLUSIVE` and tax is present) -> compare to `line_total`.
- **Subtotal vs lines:** Runs only when currencies are homogeneous and all lines supply the chosen amount (`line_subtotal` preferred over `line_total`); otherwise `NOT_ASSESSED`.
- **Grand total:** Applies active profile terms; mismatch within `invoice_tolerance` -> `VALID_WITH_WARNING`; mismatch exceeding `max(1.00, invoice_tolerance * 10)` -> `CRITICAL`; smaller excess -> `HIGH`.
- **Payment balance:** When `total_amount`, `amount_paid`, and `balance_due` exist, checks `total_amount - amount_paid == balance_due`.

---

## 4. Rounding & Tolerance Guide (`RoundingPolicy`)

- **Allowed rounding methods:** `ROUND_HALF_UP` (default), `ROUND_HALF_EVEN`, `ROUND_DOWN`.
- **Currency decimals:** Default `2`; `JPY: 0`; `BHD/KWD/OMR/JOD: 3` (configurable).
- **Default tolerances:** `line_tolerance=0.01`, `invoice_tolerance=0.02`, `tax_tolerance=0.02`.
- **Zero-decimal currencies (`JPY`):** `effective_tolerance` raises sub-unit tolerances to `1` minor unit.
- **No silent rounding:** Only the engine's computed `expected_value` string is quantized for display; `actual_value` and `difference` remain exact unrounded `Decimal` values.

---

## 5. Tax Validation Rules

- Validates `tax_rate` in `0..100%` (both line-level and `TaxEntry`).
- If `tax_profile_configured=True` and `configured_tax_rates` is non-empty, flags unconfigured rates as `REVIEW_REQUIRED` (never claims legal invalidity).
- Verifies `taxable_base * tax_rate / 100 == tax_amount` within `tax_tolerance` when all three fields exist.
- Verifies `sum(tax_entries.tax_amount) == header.tax_amount` within `tax_tolerance` when present.
- Verifies `taxable_amount * tax_rate / 100 == header.tax_amount` when a single tax entry supplies `tax_rate`.
- **Important disclaimer:** Mathematical consistency is **not** proof of VAT/GST/sales-tax legal compliance.

---

## 6. Currency & Sign Handling Guide

- Validates `currency` against configurable `supported_currencies` (default 24 ISO-4217 codes).
- Missing currency -> `MISSING` (`HIGH`); ambiguous symbol -> `AMBIGUOUS` (`HIGH`); unsupported code -> `INVALID` (`HIGH`); `CONFIG_DEFAULT` -> `VALID_WITH_WARNING` (`LOW`).
- Mixed header vs line-item currencies -> `INVALID` (`CRITICAL`), line summation skipped, **zero FX conversion**.
- Standard `INVOICE` with negative `total_amount` -> `REVIEW_REQUIRED` (`MEDIUM`, `CLASSIFICATION_CONFLICT`). Credit notes follow `credit_sign_convention` without rewriting signs.

---

## 7. Configuration Reference (`load_dex6_config`)

Strict JSON only (rejects non-`.json` extensions, unknown keys, booleans/NaN/Inf in Decimal fields, invalid enums, negative weights, thresholds outside `0 <= warning <= pass <= 100`, `max_concurrency` outside `1..16`, and non-positive `validation_timeout_seconds`):

```json
{
  "config_version": "cust_v2",
  "tax_profile_configured": true,
  "configured_tax_rates": ["0", "5", "20"],
  "rounding_policy": {
    "rounding_method": "ROUND_HALF_EVEN",
    "default_currency_decimals": 2,
    "line_tolerance": "0.01",
    "invoice_tolerance": "0.05",
    "tax_tolerance": "0.02"
  },
  "calculation_profile": {
    "profile_id": "eu_excl",
    "tax_pricing_mode": "TAX_EXCLUSIVE",
    "discount_mode": "BEFORE_TAX",
    "credit_sign_convention": "AUTO"
  }
}
```
