# DEX-4 — Test Catalogue & Benchmark Report

**Fixtures:** 100% synthetic documents — zero real customer data.

---

## 1. Automated Test Coverage

### `tests/unit/test_dex4_classifier_layout_tables.py`
- **Classification:** All 8 named categories (`INVOICE`, `CREDIT_NOTE`, `DEBIT_NOTE`, `RECEIPT`, `PURCHASE_ORDER`, `DELIVERY_NOTE`, `VENDOR_STATEMENT`, `OTHER_BUSINESS_DOCUMENT`), `UNKNOWN` refusal on single weak keyword (`"Subtotal: 50.00"`), conflicting strong titles (`INVOICE` + `PURCHASE_ORDER` → `REVIEW_REQUIRED`), `confidence is None`, ML-enabled-without-model guard (`CONFIGURATION_ERROR`).
- **Layout & Regions:** Repeated cross-page header (`PAGE_HEADER`), `BILLING_ADDRESS`, `SUBTOTAL_SECTION`, `BANK_DETAILS`, overlapping block (`UNKNOWN_REGION`, `uncertain=True`), `PAGE_NUMBER` detection.
- **Table Structure:** Header row detection, multi-line continuation row stitching (`row_span=2`), merged spanning cell (`col_span >= 2`, `merged=True`), malformed row retention (`malformed_row_count=1`), multi-page table continuation link with repeated header (`is_continuation=True`, `repeated_header=True`), `TABLE_LIKE_TEXT` rejected cleanly.
- **Config:** Strict JSON `load_dex4_config()` parses custom rules and rejects unknown keys.

### `tests/integration/test_dex4_pipeline_and_segmentation.py`
- **Multi-document mixed bundle (4p):** Invoice (2p w/ headerless continuation page + table) + blank separator page + Credit Note → `is_mixed_bundle=True`, `2` derived docs `(1, 2, 3)` and `(4,)`, `SPLIT_HIGH_EVIDENCE`, `BLANK_SEPARATOR`, deterministic `derived_document_id`s across repeated runs, zero extracted text in logs, zero internal paths in `to_public_dict()`.
- **Same-vendor two-invoice bundle:** Two consecutive invoices from `SAME VENDOR LTD` split cleanly on reference change (`INV-5001 -> INV-5002`) + page-1 reset (`2` derived docs `(1,)` and `(2,)`).
- **Ambiguous boundary & non-monotonic sequence:** `Page 3 of 3 -> Page 2 of 3` keeps single grouping, flags `AMBIGUOUS_REVIEW_REQUIRED` & `REVIEW_REQUIRED`.
- **OCR-derived DEX-3 layout + partial page failure + limits + batch:** Page 1 OCR (`LOCAL_OCR`, `PURCHASE_ORDER`), page 2 `/JBIG2Decode` failure (`LayoutStatus.FAILED`, overall `LayoutStatus.PARTIAL`), `max_pages=1` raises `RESOURCE_LIMIT_EXCEEDED`, `analyze_documents_batch(..., max_concurrency=2)`.

## 2. Recorded Synthetic Benchmarks (§13)

Executed via [bench_dex4.py](file:///home/codespace/.gemini/antigravity/brain/181467dd-ef3a-4f48-aee2-db3448d342b2/scratch/bench_dex4.py) (`Python 3.14.2`, after segmentation fix):

| Benchmark | Pages / Docs | Derived Docs / Tables | Runtime | Throughput | Peak Traced RAM | Output JSON |
|---|---|---|---|---|---|---|
| Single invoice (`1p`) | 1p | 1 derived doc | 21 ms | — | 136,064 B (~0.13 MiB) | 16,471 B |
| Mixed bundle (`20p`, 10×2p invoices) | 20p | **10 derived docs** | 44 ms | **454.5 pages/s** | 92,402 B (~0.09 MiB) | — |
| Batch (`100` docs, `max_concurrency=4`) | 100 docs | — | 578.8 ms | **172.8 docs/s** | 1,199,225 B (~1.14 MiB) | — |
| Table-heavy (`10p`, 1 table/page) | 10p | 10 tables | 38 ms | — | 101,790 B (~0.10 MiB) | — |

*Note: Benchmark isolates DEX-4 over already-extracted DEX-2 objects; end-to-end throughput including PDF parsing/OCR depends on host libraries and scan resolution.*

## 3. Commands

```bash
cd /workspaces/Workora/workora-engine
pytest -q tests/unit/test_dex4_classifier_layout_tables.py tests/integration/test_dex4_pipeline_and_segmentation.py
pytest -q
mypy --config-file pyproject.toml
flake8 --max-line-length=100 src tests
bandit -r src -q
```
