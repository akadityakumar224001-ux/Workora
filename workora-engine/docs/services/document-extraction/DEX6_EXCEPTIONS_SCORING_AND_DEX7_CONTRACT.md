# DEX-6 — Exceptions, Quality Scoring, Review Advisor & DEX-7 Contract

---

## 1. Status Distinction (Mandatory Semantics)

| Term | Stage | Meaning |
|---|---|---|
| **Extracted** | DEX-5 | Candidate text/value read from document with source bbox/page/element provenance |
| **Normalised** | DEX-5 | Parsed `str` / ISO `date` / exact `Decimal` stored separately from `raw_value` |
| **Validated** | DEX-6 | Passed deterministic internal consistency/presence/arithmetic rules (`VALID` / `VALID_WITH_WARNING`) |
| **Invalid** | DEX-6 | Failed deterministic rule (`INVALID`, e.g., bad type, unsupported currency, math mismatch) |
| **Ambiguous** | DEX-5 / DEX-6 | Multiple conflicting candidates or ambiguous date/number/currency (`AMBIGUOUS`) |
| **Unassessed** | DEX-6 | Insufficient inputs or optional absent field (`NOT_ASSESSED` — **never** treated as `VALID`) |
| **Requires Human Review** | DEX-6 -> DEX-7 | Flagged via `ReviewRecommendation` (`REVIEW_RECOMMENDED` / `REVIEW_REQUIRED` / `DOCUMENT_UNUSABLE`) |

---

## 2. Exception Taxonomy (`Dex6ExceptionCategory`)

Reuses shared `ExceptionStatus` from `workora_engine.exceptions.models` (`OPEN`, `REVIEW_REQUIRED`, `ACKNOWLEDGED`, `RESOLVED`, `WAIVED`, `REJECTED`). DEX-6 emits only `OPEN` or `REVIEW_REQUIRED` — **never** `RESOLVED`.

Categories: `REQUIRED_FIELD_MISSING`, `INVALID_FIELD`, `AMBIGUOUS_EXTRACTION`, `FINANCIAL_MISMATCH`, `TAX_MISMATCH`, `LINE_ITEM_MISMATCH`, `CURRENCY_CONFLICT`, `DATE_CONFLICT`, `REFERENCE_CONFLICT`, `DUPLICATE_INDICATOR`, `SOURCE_EVIDENCE_MISSING`, `DOCUMENT_STRUCTURE_ERROR`, `CLASSIFICATION_CONFLICT`, `VALIDATION_NOT_POSSIBLE`.

Severities: `INFO`, `LOW`, `MEDIUM`, `HIGH`, `CRITICAL`.

Each `ValidationExceptionRecord` carries deterministic `exception_id` (`exc_<sha256[:24]>`), `document_id`, `derived_document_id`, `field_or_line_ref`, `category`, `severity`, `description`, `expected_value`, `actual_value`, `difference`, `source_evidence`, `rule_id`, `recommended_action`, `status`, and `is_sensitive` (masked automatically in `to_public_dict()`).

---

## 3. Duplicate Indicators (`scope="BATCH_ONLY"`)

| Indicator | Trigger Condition (within batch / `extra_reference_records` only) |
|---|---|
| `EXACT_DUPLICATE_DOCUMENT` | Identical `source_sha256` across distinct `document_id`s |
| `DUPLICATE_REFERENCE` | Same normalised `vendor_name` AND `invoice_number` |
| `AMBIGUOUS_DUPLICATE` | Matching `invoice_number` with missing `vendor_name` on at least one record |
| `POSSIBLE_DUPLICATE_DOCUMENT` | Same vendor, `total_amount` within `duplicate_amount_tolerance`, currency, and `invoice_date` (different invoice numbers) |
| `SIMILAR_DOCUMENT` | Same vendor plus matching `(total_amount, currency)` or identical line-item fingerprint |
| `NOT_DUPLICATE` | No match found within batch (different known vendor sharing an invoice number is **not** flagged duplicate) |

---

## 4. Quality Scoring Methodology (`DocumentQualityAssessment`)

7 dimensions and default weights:
`field_completeness` (`0.20`), `extraction_reliability` (`0.15`), `financial_consistency` (`0.25`), `tax_consistency` (`0.10`), `line_item_completeness` (`0.10`), `document_integrity` (`0.10`), `source_evidence_coverage` (`0.10`).

Exact formula:
- `dimension_score = (passed_checks / assessed_checks) * 100.0` when `assessed_checks >= min_coverage_checks`; otherwise `None` (recorded in `unassessed_dimensions` and excluded from overall score).
- `overall_score = sum(dim_score * norm_weight)` across sufficiently covered dimensions only (`weights_normalised` exported).
- `overall_status` precedence:
  1. Any `CRITICAL` exception -> **`FAILED`** (regardless of overall score!).
  2. Zero sufficiently covered dimensions (`overall_score is None`) -> **`NOT_ASSESSED`**.
  3. Any `HIGH` exception or `overall_score < warning_score_threshold` (`80.0`) -> **`REVIEW_REQUIRED`**.
  4. Any `LOW`/`MEDIUM` exception or `overall_score < pass_score_threshold` (`95.0`) -> **`PASS_WITH_WARNINGS`**.
  5. Otherwise -> **`PASS`**.

---

## 5. Human Review Recommendations (`ReviewRecommendation`)

Advisory only — DEX-6 never builds a UI or approves commercial actions:
- `DOCUMENT_UNUSABLE`: critical `DOCUMENT_STRUCTURE_ERROR` (e.g., zero source pages).
- `REVIEW_REQUIRED`: any `CRITICAL` or `HIGH` exception, `overall_status == REVIEW_REQUIRED`, or `overall_status == NOT_ASSESSED`.
- `REVIEW_RECOMMENDED`: `LOW`/`MEDIUM` warnings or `PASS_WITH_WARNINGS`.
- `NO_REVIEW_REQUIRED`: clean `PASS` with zero exceptions.

---

## 6. DEX-7 Integration Contract (`DocumentValidationReport`)

DEX-7 (Human Review, Exception Resolution & Controlled Corrections) consumes `DocumentValidationReport` (`validation_version="dex6.v1"`) alongside the immutable DEX-5 `CanonicalInvoiceRecord`:
- Link records via `(document_id, derived_document_id, extraction_id, validation_run_id)`.
- Record operator resolutions, waivers, and controlled value overrides in DEX-7's own audit trail without mutating DEX-5 `raw_value` or DEX-6 `ValidationExceptionRecord` history.
- Use `to_public_dict()` for any API/log/export surface requiring masked sensitive payment fields.
- Honor `duplicate_scope == "BATCH_ONLY"` so reviewers know cross-history duplicates require an external/persistent registry.
