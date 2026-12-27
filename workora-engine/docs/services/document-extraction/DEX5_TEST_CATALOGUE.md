# DEX-5 — Test Catalogue & Benchmark Report

**Environment:** Python `3.14.2`, Linux offline sandbox, zero external runtime dependencies (`dependencies = []`).
**Scope Note:** All tests and benchmarks use synthetic PDFs and in-memory structures. Real-world vendor extraction accuracy has **not** been measured on a labelled corpus.

---

## 1. Automated Test Coverage

### Unit Tests — `tests/unit/test_dex5_parsing_and_line_items.py`
| Test Function | What It Verifies |
|---|---|
| `test_date_and_decimal_safety_refuse_ambiguity` | ISO (`2026-03-14`), named-month (`15 Jan 2026`, `January 15, 2026`), unambiguous numeric (`25/03/2026`); `03/04/2026` refused as `AMBIGUOUS` unless `DMY`/`MDY` configured; `€1.234,56`, `(250.75)`, `100.25-`, `GBP 99.995` (no rounding); `1,234` refused as `AMBIGUOUS` unless `DOT_DECIMAL`/`COMMA_DECIMAL` configured. |
| `test_line_items_custom_order_missing_cols_multipage_dedup_and_malformed` | Reordered headers (`Line Total`, `Particulars`, `Qty`, `Disc %`), missing `unit_price` left `None`, negative rebate `-20.00`, multi-line description, malformed single-cell row retained with `review_required=True`, continuation-page repeated header & `Subtotal` summary row excluded (exact count `4`), page-2 lineage preserved. |
| `test_dex5_config_loader_and_vendor_template_validation` | Valid JSON config loading with `vendor_templates` and `column_aliases`, unknown key rejected with `ProcessingError`, empty `VendorTemplate` identifiers rejected with `ProcessingError`. |

### Integration Tests — `tests/integration/test_dex5_extraction_pipeline.py`
| Test Function | What It Verifies |
|---|---|
| `test_full_invoice_extraction_decimal_masking_and_zero_sensitive_logs` | Full `DEX-1 -> DEX-2 -> DEX-4 -> DEX-5` pipeline: vendor/buyer/ship-to/tax ID, invoice & PO numbers, ISO dates, `GBP` currency, `subtotal` (`251.00`), `tax_amount` (`50.20`, confirming `TAX INVOICE` title is ignored), `total_amount` (`301.20`), payment terms, exact `Decimal` line item, `confidence=None`, IBAN & account number masked in `to_public_dict()` (last 4 preserved), zero IBAN/account/amount leakage in INFO logs, deterministic repeat IDs (`extraction_id`, `line_item_id`). |
| `test_mixed_bundle_credit_note_non_invoice_and_vendor_template_isolation` | 3-page bundle (`CREDIT NOTE` for `ACME GMBH`, `PURCHASE ORDER` for `OTHER CORP`, `TAX INVOICE` for `Unrelated Co`): `extracted_invoice_count == 2`, `skipped_non_invoice_count == 1`; credit note uses scoped `tpl_acme_de` (`DMY`, `COMMA_DECIMAL`, `EUR`, `sign_context="CREDIT"`, `-100.50`); purchase order stays in `non_invoice_summaries`; unrelated invoice does **not** inherit template (`invoice_date` `AMBIGUOUS`, `currency` `MISSING`, conflicting `500.00` vs `600.00` `total_amount` `AMBIGUOUS` with `2` `alternative_candidates`, `ExtractionStatus.REVIEW_REQUIRED`). |

---

## 2. Synthetic Benchmark (`bench_dex5.py`)

Measured via Python `tracemalloc` over end-to-end synthetic PDF bundles (latest verified post-fix run):

| Scenario | Invoices Extracted | Line Items | Runtime (ms) | Throughput (inv/s) | Peak Traced Memory (B) | Output JSON (B) |
|---|---:|---:|---:|---:|---:|---:|
| `single_inv_5rows` | 1 | 5 | 21.58 | 46.3 | 155,705 | 23,804 |
| `single_inv_25rows` | 1 | 25 | 43.09 | 23.2 | 38,483 | 35,307 |
| `bundle_20inv_5rows` | 20 | 100 | 135.13 | 148.0 | 259,854 | 464,289 |

> [!NOTE]
> `peak_traced_bytes` reflects `tracemalloc` Python allocations during DEX-5 execution only, not total OS RSS or upstream PDF parsing memory.

---

## 3. Reproducible Commands

```bash
cd /workspaces/Workora/workora-engine
pytest -q
mypy --config-file pyproject.toml
flake8 --max-line-length=100 src tests
bandit -r src -q
```
