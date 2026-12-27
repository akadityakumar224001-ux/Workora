# DEX-5 — Field Extraction, Line Items, Dates/Currency & Templates Guide

---

## 1. Configuration Reference (`Dex5Config`)

Load from strict JSON via `load_dex5_config(Path("dex5.json"))` (unknown keys, invalid extensions, invalid enums, or out-of-range caps raise `ProcessingError(ErrorCode.CONFIGURATION_ERROR)`).

| Field | Default | Allowed Values / Bounds | Purpose |
|---|---|---|---|
| `schema_version` | `"dex5.v1"` | string | Canonical output schema tag |
| `rules_version` | `"dex5.rules.v1"` | string | Included in deterministic `extraction_id` seed |
| `date_order` | `"AUTO_UNAMBIGUOUS"` | `"AUTO_UNAMBIGUOUS"`, `"DMY"`, `"MDY"`, `"YMD"` | Controls numeric date disambiguation |
| `number_locale` | `"AUTO_UNAMBIGUOUS"` | `"AUTO_UNAMBIGUOUS"`, `"DOT_DECIMAL"`, `"COMMA_DECIMAL"` | Controls ambiguous separator parsing (e.g., `1,234`) |
| `configured_currency` | `None` | ISO code or `None` | Fallback only when document has no explicit currency (flagged `EXTRACTED_WITH_WARNING`) |
| `mask_sensitive_payment_fields` | `True` | `bool` | Default masking intent on sensitive payment fields |
| `enable_ml_extractor` | `False` | `bool` | Opt-in gate for `LocalInvoiceExtractor` protocol (off by default) |
| `max_line_items` | `2000` | `> 0` | Caps emitted line items per invoice with explicit truncation warning |
| `max_concurrency` | `4` | `1..16` | Bounded concurrency configuration |
| `vendor_templates` | `()` | `tuple[VendorTemplate, ...]` | Scoped vendor-specific overrides |
| `column_aliases` | `DEFAULT_COLUMN_ALIASES` | `dict[str, tuple[str, ...]]` | Line-item table header synonym mapping |

---

## 2. Scoped `VendorTemplate` Rules

`VendorTemplate` overrides apply **only** when `re.search(vendor_match_pattern, sample_text, re.IGNORECASE)` matches within the first 20 `LayoutElement`s of the derived document — unrelated vendors are never affected:

```json
{
  "date_order": "AUTO_UNAMBIGUOUS",
  "number_locale": "AUTO_UNAMBIGUOUS",
  "vendor_templates": [
    {
      "template_id": "tpl_acme_de",
      "vendor_match_pattern": "^Supplier:\\s*ACME GMBH",
      "version": "1.0.0",
      "date_order": "DMY",
      "number_locale": "COMMA_DECIMAL",
      "default_currency": "EUR",
      "column_aliases": {
        "description": ["leistung", "position"]
      }
    }
  ]
}
```

> [!TIP]
> Anchor `vendor_match_pattern` (e.g., `^Supplier:\s*...`) so a vendor's name appearing inside a buyer block or reference text on an unrelated invoice does not accidentally trigger that template.

---

## 3. Safe Date, Number & Currency Rules (`dex5_parsing.py`)

### Dates (`parse_safe_date`)
- **Unambiguous & extracted immediately:** ISO `YYYY-MM-DD`, named-month `15 Jan 2026` / `January 15, 2026`, or numeric dates where one part exceeds `12` (`25/03/2026`).
- **Ambiguous (`03/04/2026`):** Returns `(None, FieldStatus.AMBIGUOUS, reason)` when `date_order="AUTO_UNAMBIGUOUS"`. When `DMY` or `MDY` is explicitly configured (globally or via `VendorTemplate`), resolves with `FieldStatus.EXTRACTED_WITH_WARNING`.
- **Invalid calendar dates (`2026-02-30`):** Returns `(None, FieldStatus.INVALID, reason)` while preserving `raw_value`.

### Monetary Numbers (`parse_safe_decimal`)
- Exact `Decimal` only (zero binary `float`).
- Zero silent rounding (`GBP 99.995` stays `Decimal("99.995")`).
- Supports negative notations: leading `-`, trailing `-`, trailing `CR`, and parentheses `(250.75)`.
- Both `.` and `,` present (e.g., `€1.234,56` vs `$1,234.56`): last separator unambiguously identifies decimal point.
- Single `,` followed by exactly 3 digits (e.g., `1,234`): refused as `FieldStatus.AMBIGUOUS` under `AUTO_UNAMBIGUOUS`; resolved only with `DOT_DECIMAL` (`1234`) or `COMMA_DECIMAL` (`1.234`).

### Currencies (`detect_currency_in_text`)
- Unambiguous symbols (`€` -> `EUR`, `£` -> `GBP`, `₹` -> `INR`) and explicit ISO codes (`USD`, `EUR`, `GBP`, `INR`, `JPY`, `CNY`, `CAD`, `AUD`, `CHF`, `SGD`, `AED`, `SAR`, `NZD`, `ZAR`, `SEK`, `NOK`, `DKK`, `MXN`, `BRL`, `HKD`).
- Ambiguous symbols (`$`, `¥`, `Rs.`) emit warnings/ambiguity rather than silently claiming a single national currency unless accompanied by an ISO code.
- **No currency found and no configured default:** `currency` remains `MISSING` with a warning.
- **No FX conversion** is performed anywhere in DEX-5.

---

## 4. Header Extraction & Provenance (`dex5_header_extractors.py`)

- Every extracted value retains `source_text`, `source_page`, `source_bbox`, `source_region`, `source_element_id`, and `rule_id`.
- **Heading guards:** Lines starting with `TAX INVOICE`, `VAT No`/`ID`/`Reg`/`Number`, `Tax ID`/`No`/`Reg`/`Number`/`Point Date` are skipped before amount matching. Patterns without `:`/`#` and without any digit in the captured tail are ignored so prose labels do not shadow real numeric lines. `total_amount` skips `subtotal`, `line total`, `total tax/vat/gst/discount/pages/items/qty/quantity/hours/units`.
- **Conflict retention:** Multiple distinct values extracted for the same field emit `FieldStatus.AMBIGUOUS`, `value=None`, `review_required=True`, and keep every match in `alternative_candidates`.

---

## 5. Line-Item Extraction (`dex5_line_items.py`)

1. Header column mapping runs in two passes: **exact normalised alias match**, then **longest-alias substring match**, ensuring specific headers like `tax %` are not captured by `tax`.
2. Arbitrary column order and missing optional columns are supported natively (missing `unit_price` or `quantity` stays `None` — never back-calculated).
3. Multi-page continuations reuse the parent table's `col_map` and deduplicate repeated header rows embedded inside `data_rows`.
4. Summary rows beginning with `subtotal`, `sub-total`, `grand total`, `total due`, `tax total`, or `total:` are skipped from line items.
5. Malformed rows (`row.is_malformed=True`) or tables lacking recognised headers are **retained verbatim** with `review_required=True` and explicit warnings.
6. Non-contiguous page numbers inside a single derived document trigger a page-gap warning.
