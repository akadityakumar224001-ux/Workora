# DEX-9 — Test Catalogue & Performance Benchmarks

**Environment:** Python `3.14.2`, Linux offline sandbox, zero external runtime dependencies (`dependencies = []`).
**Scope Note:** Synthetic datasets only — do **not** interpret as production throughput SLAs.

---

## 1. Automated Test Coverage (`tests/integration/test_dex9_packaging_and_delivery.py`)

| Test Function | Scenarios Verified |
|---|---|
| `test_csv_formula_injection_bom_unicode_and_xlsx_sheet_splitting` | UTF-8-SIG BOM, leading-zero preservation (`0001`), formula-injection escaping (`'=CMD...`), commas/quotes/newlines/Unicode (`€`), multi-sheet XLSX auto-splitting (`Invoice Summary_1/_2/_3`), frozen header pane (`state="frozen"`), exact `<v>123.45</v>` numeric cell, empty sheet creation. |
| `test_consolidation_policies_currency_separation_credit_notes_and_dex8_e2e` | End-to-end `DEX-8 -> DEX-7 correction/2nd-review -> DEX-9` with clean `GBP`, clean `EUR`, corrected `GBP` (`199 -> 120`), negative `CREDIT_NOTE` (`-60.00`), rejected `virus.exe`, and duplicate input deduplication. Verifies separate `currency_totals` (`INVOICE:GBP=240.00`, `INVOICE:EUR=120.00`, `CREDIT_NOTE:GBP=-60.00`), excluded record traceability, all 4 formats + ZIP, immutable `v1`/`v2` versioning, idempotent reuse (`reused_existing=True`), cross-package retrieval rejection (`SecurityError`), corrupted artifact SHA-256 detection (`ProcessingError`), and `dex9.v1` JSONL envelope schema. |

---

## 2. Synthetic Benchmark (`bench_dex9.py`, `tracemalloc`)

Exports ALL 4 formats (`CSV`, `XLSX`, `JSON`, `JSONL`), data dictionary, README, manifest, integrity checks & deterministic ZIP into `LocalStorageBackend` + `ArtifactRegistry`:

| Invoices | Total Line Items | Runtime (ms) | Peak Traced Memory (B) | Artifacts Published | ZIP Size (B) |
|---:|---:|---:|---:|---:|---:|
| 25 | 250 | 678.39 | 3,514,741 | 9 | 76,626 |
| 100 | 1,000 | 1,779.07 | 12,533,094 | 9 | 237,575 |
| 200 | 4,000 | 4,749.25 | 31,627,969 | 9 | 569,714 |

---

## 3. Reproducible Commands

```bash
cd /workspaces/Workora/workora-engine
pytest -q && mypy --config-file pyproject.toml && flake8 --max-line-length=100 src tests
bandit -r src -q
```
