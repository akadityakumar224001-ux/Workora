# DEX-6 — Test Catalogue & Performance Report

**Environment:** Python `3.14.2`, Linux offline sandbox, zero external runtime dependencies (`dependencies = []`).
**Scope Note:** All tests and benchmarks use synthetic records and PDFs. Quality scores and runtime numbers do **not** represent real-world vendor accuracy, legal tax compliance, or production SLA guarantees.

---

## 1. Automated Test Coverage

### Unit Tests — `tests/unit/test_dex6_financial_and_rules.py`
| Test Function | Scenarios Verified |
|---|---|
| `test_field_validation_missing_ambiguous_evidence_and_masking` | Missing required `total_amount` (`CRITICAL`), optional `vendor_address` (`NOT_ASSESSED`), conflicting `alternative_candidates` (`AMBIGUOUS`), missing source evidence (`VALID_WITH_WARNING` + exception), `CRITICAL` overrides overall score -> `FAILED` / `REVIEW_REQUIRED`, IBAN masked in `to_public_dict()`. |
| `test_financial_arithmetic_profiles_tax_precision_and_balances` | Exact large `Decimal` (`9999999999999.99 + 0.01 + 10.00 + 2.50 - 0.01 = 10000000000012.49`) + partial payment (`balance_due=12.49`); rounding tolerance (`0.01 <= 0.02` -> `VALID_WITH_WARNING`); large mismatch (`199.00` vs `120.00` -> `CRITICAL` / `FAILED`); tax-inclusive pricing + `taxable_amount + tax_amount == total_amount`; discount `AFTER_TAX` + `withholding_deducts_from_total`; multi-rate tax mismatch vs header; payment balance mismatch. |
| `test_line_items_currency_dates_and_credit_note_signs` | Flat-fee service line allowed; duplicate extracted row flagged & retained; wrong line total flagged; `tax_rate=150` rejected; mixed currencies -> `CRITICAL` (zero FX); unsupported currency `ZZZ`; credit note negative accepted (`AUTO`) vs flagged (`POSITIVE_BY_TYPE`) without mutation; `due_date < invoice_date` (`REVIEW_REQUIRED` default vs `VALID_WITH_WARNING` when allowed); advance delivery date info warning; ambiguous date & reference mismatch. |

### Integration Tests — `tests/integration/test_dex6_validation_pipeline.py`
| Test Function | Scenarios Verified |
|---|---|
| `test_end_to_end_dex1_to_dex6_immutability_and_zero_sensitive_logs` | Full `DEX-1 -> DEX-2 -> DEX-4 -> DEX-5 -> DEX-6` run: `PASS` / `NO_REVIEW_REQUIRED`, DEX-5 JSON snapshot identical before/after, `duplicate_scope == "BATCH_ONLY"`, zero IBAN/total amount leakage in INFO logs, deterministic repeat `validation_run_id`. |
| `test_duplicate_indicators_all_categories_scoped_batch_only` | `EXACT_DUPLICATE_DOCUMENT`, `DUPLICATE_REFERENCE`, `POSSIBLE_DUPLICATE_DOCUMENT`, `SIMILAR_DOCUMENT`, `AMBIGUOUS_DUPLICATE` (vendor-less `INV-1`), and different known vendor sharing `INV-1` NOT flagged against `d1`. |
| `test_config_loader_reliability_and_large_line_item_collection` | Strict JSON loader (`ROUND_HALF_EVEN`, `configured_tax_rates`, `TAX_EXCLUSIVE`), unknown key rejection, `None` input rejection (`ProcessingError`), and `1,500`-line invoice exact `Decimal` validation (`PASS`). |

---

## 2. Synthetic Benchmark (`bench_dex6.py`)

Measured with Python `tracemalloc` over synthetic `CanonicalInvoiceRecord` batches:

| Scenario | Documents | Lines/Doc | Workers | Runtime (ms) | Docs/sec | Peak Traced Memory (B) | System Errors |
|---|---:|---:|---:|---:|---:|---:|---:|
| `single_100lines` | 1 | 100 | 1 | 51.54 | 19.4 | 115,597 | 0 |
| `single_1500lines` | 1 | 1,500 | 1 | 891.98 | 1.1 | 1,506,320 | 0 |
| `batch_50docs_10lines_seq` | 50 | 10 | 1 | 1,111.09 | 45.0 | 1,336,656 | 0 |
| `batch_50docs_10lines_par4` | 50 | 10 | 4 | 1,134.24 | 44.1 | 1,433,697 | 0 |

> [!NOTE]
> `batch_50docs_10lines_par4` was slightly slower than sequential execution (`1,134.24 ms` vs `1,111.09 ms`) because validation is pure-Python CPU-bound (`Decimal` arithmetic and pairwise batch duplicate checks) subject to GIL contention. Defaulting to `max_concurrency=1` for pure CPU-bound batches avoids unnecessary thread overhead.

---

## 3. Reproducible Commands

```bash
cd /workspaces/Workora/workora-engine
pytest -q && mypy --config-file pyproject.toml && flake8 --max-line-length=100 src tests
bandit -r src -q
```
