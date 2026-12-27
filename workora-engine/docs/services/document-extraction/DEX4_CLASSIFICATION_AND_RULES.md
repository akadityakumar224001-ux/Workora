# DEX-4 — Classification Taxonomy, Rules Guide & Segmentation Logic

**Rules Version:** `dex4.rules.v1`  
**Classifier:** `workora_deterministic_rule_classifier` v`1.0.0`  
**Optional ML Switch:** `enable_ml_classifier = False` (strictly disabled by default; requires explicit local `LocalMlClassifier` instance; zero external AI calls).

---

## 1. Supported Document Categories (9)

- `INVOICE`
- `CREDIT_NOTE` (suppresses generic `INVOICE` label spillover when `cn_title` hits without `inv_title`)
- `DEBIT_NOTE` (suppresses generic `INVOICE` label spillover when `dn_title` hits without `inv_title`)
- `RECEIPT`
- `PURCHASE_ORDER`
- `DELIVERY_NOTE`
- `VENDOR_STATEMENT`
- `OTHER_BUSINESS_DOCUMENT`
- `UNKNOWN` (never forced into a named category)

## 2. Rule Configuration Schema (`load_dex4_config`)

Strict JSON keys: `rules_version`, `layout_version`, `min_classification_score` (`3.0`), `min_strong_signals` (`1`), `conflict_margin` (`1.5`), `enable_ml_classifier` (`false`), `max_pages` (`200`), `max_elements_per_page` (`5000`), `max_tables_per_page` (`20`), `max_concurrency` (`4`), `header_band_ratio` (`0.14`), `footer_band_ratio` (`0.12`), `row_y_tolerance_pt` (`5.0`), `col_gap_min_pt` (`12.0`), `custom_rules`.

Each `custom_rules[]` entry accepts: `rule_id`, `category`, `pattern`, `signal_type`, `weight`, `is_strong`, `requires_top_band`, `case_sensitive`.

**Evidence & confidence policy:** `category_scores` holds raw heuristic rule-weight sums (counted at most once per rule to avoid repeated-word inflation), **never** calibrated probabilities. `ClassificationResult.confidence` is `None` for deterministic rules. Conflicting strong categories within `conflict_margin` yield `ClassificationStatus.REVIEW_REQUIRED`.

## 3. Multi-Document Segmentation Logic (`segmentation.py`)

Evaluates consecutive page pairs conservatively:
- **Split signals:** blank separator page, page-number reset (`-> 1`), structural doc-ref token change (`INV-001 -> INV-002`), strong category change, top-header vendor wording change (alphanumeric tokens excluding generic legal/doc terms `"ltd"`, `"inc"`, `"invoice"`, `"tax"`, etc.).
- **Continuity signals:** sequential page numbering (`1 -> 2`), matching reference token, consistent vendor header (suppressed when both ref/category changed AND page reset/blank separator fired so same-vendor multi-invoice bundles still split!), multi-page table continuation link, `"continued"` / `"page 2"` wording.
- **Decisions (`BoundaryDecisionKind`):**
  - `SPLIT_HIGH_EVIDENCE`: splits into a new `DerivedDocument` (`ddoc_<sha256[:32]>` deterministic ID).
  - `BLANK_SEPARATOR`: marks blank page while retaining it in lineage.
  - `AMBIGUOUS_REVIEW_REQUIRED`: preserves original grouping, records `alternative_candidates`, sets `review_required=True` (includes non-monotonic page sequences like `3 -> 2`).
  - `CONTINUATION`: keeps pages together.
- **Attachment detection:** flags trailing `OTHER_BUSINESS_DOCUMENT` / `UNKNOWN` pages matching `Terms and Conditions`, `Appendix`, `Attachment`, `Schedule`, or `Addendum` inside multi-document bundles (`is_attachment_candidate = True`).
