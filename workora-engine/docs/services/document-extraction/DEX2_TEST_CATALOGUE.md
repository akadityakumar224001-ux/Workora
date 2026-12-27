# DEX-2 — Test Catalogue & Benchmark Results

**Fixtures:** 100% synthetic PDF generators in [pdf_extraction_builders.py](file:///workspaces/Workora/workora-engine/tests/fixtures/pdf_extraction_builders.py) — zero real customer invoices.

---

## 1. DEX-2 §13 Scenario Coverage Matrix

| Scenario | Description | Test File & Function | Verified Outcome |
|---|---|---|---|
| **A** | Basic digital PDF (`FlateDecode`) | `test_pdf_extraction_dex2.py::test_scenarios_a_b_e_...` | Exact text extracted, `EXTRACTED` |
| **B** | Multi-page digital PDF (3 pages) | `test_pdf_extraction_dex2.py::test_scenarios_a_b_e_...` | Ordered `[1, 2, 3]`, provenance & SHA-256 preserved |
| **C** | Multi-column PDF | `test_pdf_extraction_dex2.py::test_scenarios_c_d_...` | `MULTI_COLUMN` mode, left col before right col |
| **D** | PDF with table & ruling lines | `test_pdf_extraction_dex2.py::test_scenarios_c_d_...` | `EXTRACTED_TABLE`, `3x5`, `has_ruling_lines=True` |
| **E** | Headers and footers | `test_pdf_extraction_dex2.py::test_scenarios_a_b_e_...` | `HEADER`, `BODY`, `FOOTER` regions assigned |
| **F** | Rotated text (`Tm` 90°) | `test_pdf_extraction_dex2.py::test_scenarios_f_g_h_i_j_k_o_...` | `rotated_block_count == 1` |
| **G** | Mixed text and large image | `test_pdf_extraction_dex2.py::test_scenarios_f_g_h_i_j_k_o_...` | `MIXED_CONTENT_REVIEW`, in DEX-3 handoff |
| **H** | Scanned-image-only PDF | `test_pdf_extraction_dex2.py::test_scenarios_f_g_h_i_j_k_o_...` | `NO_NATIVE_TEXT`, `OCR_CANDIDATE` |
| **I** | Blank PDF page | `test_pdf_extraction_dex2.py::test_scenarios_f_g_h_i_j_k_o_...` | `NO_NATIVE_TEXT`, `BLANK_OR_EMPTY` |
| **J** | Unusual font encoding (`/Identity-H` no CMap) + valid `/ToUnicode` | `test_pdf_extraction_dex2.py` | Missing CMap → `\ufffd`, `REVIEW_REQUIRED`, `OCR_CANDIDATE`; valid CMap decodes `"INVWX"` |
| **K** | Unusual/ambiguous reading order | `test_pdf_extraction_dex2.py::test_scenarios_f_g_h_i_j_k_o_...` | `AMBIGUOUS_SOURCE_ORDER`, source order & coords retained |
| **L** | Corrupted PDF | `test_pdf_extraction_dex2.py::test_scenarios_l_m_p_...` | `CORRUPTED_FILE` |
| **M** | Encrypted PDF | `test_pdf_extraction_dex2.py::test_scenarios_l_m_p_...` | `PDF_ENCRYPTED` |
| **N** | Large PDF (25 pages, compressed) | `test_pdf_extraction_dex2.py::test_scenario_n_...` | `EXTRACTED`, checkpoint resume verified, repeatable |
| **O** | Repeated text blocks | `test_pdf_extraction_dex2.py::test_scenarios_f_g_h_i_j_k_o_...` | `repeated_block_ratio >= 0.50`, warning emitted |
| **P** | Partial page extraction failure (`/JBIG2Decode` page 2) | `test_pdf_extraction_dex2.py::test_scenarios_l_m_p_...` | `PARTIAL_EXTRACTION`, `failed_pages=(2,)`, pages 1 & 3 preserved |

### Additional Verified Cases
- `FlateDecode` decompression bomb capped cleanly (`RESOURCE_LIMIT_EXCEEDED`).
- Sparse table-like text classified as `TABLE_LIKE_TEXT` with `rows == ()` (no misleading grid).
- Low text density alone is `EXTRACTED_WITH_WARNINGS` / `NATIVE_TEXT_SUFFICIENT` (not failure).
- Small embedded logo (`area_ratio = 0.004`) alongside dense text stays `EXTRACTED` / `NATIVE_TEXT_SUFFICIENT`.
- DEX-1 non-PDF rejected (`UNSUPPORTED_FORMAT`); tampered staged PDF caught (`HASH_MISMATCH`); `cancel_event` stops cleanly (`PROCESS_INTERRUPTED`).
- Zero extracted invoice text in logs; zero internal `storage_key`/absolute path in `to_public_dict()`.
- Strict JSON `load_pdf_extraction_config()` rejects unknown keys.

---

## 2. Recorded Synthetic Benchmarks (§14)

Executed via [bench_dex2.py](file:///home/codespace/.gemini/antigravity/brain/181467dd-ef3a-4f48-aee2-db3448d342b2/scratch/bench_dex2.py) (`Python 3.14.2`, `enable_page_checkpoints=False`, `tracemalloc` measured peak allocations):

| Benchmark | PDF Size | Pages | Failed | Runtime | Pages/s | Peak Traced RAM | Output JSON | Tables |
|---|---|---|---|---|---|---|---|---|
| Single-page digital | 754 B | 1 | 0 | 6.48 ms | 154.3 | 278,981 B (~0.27 MiB) | 4,037 B | 0 |
| Multi-page digital (10p) | 3,870 B | 10 | 0 | 22.32 ms | 448.1 | 219,582 B (~0.21 MiB) | 36,213 B | 0 |
| Large digital (50p, 1,250 rows) | 24,586 B | 50 | 0 | 1,969.81 ms | 25.4 | 3,536,699 B (~3.37 MiB) | 3,101,134 B | 0 |
| Many blocks (200 blocks, 1p) | 1,450 B | 1 | 0 | 139.84 ms | 7.2 | 494,955 B (~0.47 MiB) | 168,387 B | 1 |
| Tables (5p × 20 rows) | 3,936 B | 5 | 0 | 284.43 ms | 17.6 | 511,782 B (~0.49 MiB) | 340,644 B | 5 |
| Mixed content (9p: 3 mixed / 3 scan / 3 native) | 4,492 B | 9 | 0 | 22.13 ms | 406.7 | 210,868 B (~0.20 MiB) | 22,341 B | 0 |

*Note: Synthetic local measurements only — real-world multi-megabyte PDFs parsed by `pdfplumber`/`pypdf` will differ in latency and memory footprint.*

---

## 3. Commands

```bash
cd /workspaces/Workora/workora-engine
pytest -q tests/unit/test_pdf_layout_tables_quality.py tests/integration/test_pdf_extraction_dex2.py
pytest -q
mypy --config-file pyproject.toml
flake8 --max-line-length=100 src tests
bandit -r src -q
```
