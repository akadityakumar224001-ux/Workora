# DEX-8 — Benchmarks, Test Catalogue & DEX-9 Integration Contract

**Environment:** Python `3.14.2`, Linux offline sandbox, zero external runtime dependencies (`dependencies = []`).
**Important Caveat:** Synthetic single-page native PDFs without live OCR — do **not** extrapolate these figures as production throughput SLAs.

---

## 1. Automated Test Coverage (`tests/integration/test_dex8_batch_orchestration.py`)

| Test Function | Scenarios Verified |
|---|---|
| `test_partial_batch_acceptance_review_cases_artifacts_and_isolation` | Mixed batch (`good.pdf`, `mismatch.pdf`, `bad.exe`, `../../traversal.pdf`): partial acceptance (`2/4`), idempotent duplicate batch submission, cross-customer `SecurityError`, automatic DEX-7 review case creation for `mismatch.pdf`, atomic `batch_manifest.json`/`batch_summary.json`/`failed_documents_report.json` (only failed/rejected docs), `percent_complete == 100.0`, dry-run temp cleanup (`deleted_count == 0`). |
| `test_failure_isolation_selective_retry_and_checkpoint_resume` | `ok.pdf` completes, `transient.pdf` retries once on `STORAGE_UNAVAILABLE` and succeeds (`retry_count == 1`, `len(sleep_calls) == 1`), `permanent.pdf` fails immediately on `PDF_PARSE_ERROR` (`attempts == 1`, zero retries); `resume=True` skips already-completed docs (`ok.pdf` attempt count unchanged) and finishes `permanent.pdf` (`BatchStatus.COMPLETED`). |
| `test_checkpoint_integrity_tamper_drift_and_cancellation` | Valid checkpoint verifies; `stage_version` drift and payload JSON tampering invalidate checkpoint; pre-run cancellation transitions to `CANCELLED` and skips execution; `max_batch_documents=2` raises `ProcessingError`; `SKIP_DUPLICATE` rejects identical SHA-256 duplicate file cleanly. |

---

## 2. Synthetic Benchmark (`bench_dex8.py`, `tracemalloc`)

| Documents | Workers | Batch Status | Completed | Failed | Rejected | Total (ms) | Docs/min | Avg ms/doc | Peak Traced Memory (B) |
|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|
| 10 | 1 | `COMPLETED` | 10 | 0 | 0 | 891.08 | 673.3 | 89.11 | 735,623 |
| 50 | 1 | `COMPLETED` | 50 | 0 | 0 | 3,985.39 | 752.7 | 79.71 | 1,734,457 |
| 50 | 4 | `COMPLETED` | 50 | 0 | 0 | 4,151.42 | 722.6 | 83.03 | 2,393,583 |
| 100 | 4 | `COMPLETED` | 100 | 0 | 0 | 7,795.60 | 769.7 | 77.96 | 3,899,314 |

> [!NOTE]
> Peak memory scales smoothly (`~3.9 MB` traced for `100` docs). At `50` docs, `1` worker (`3,985 ms`) slightly outperformed `4` workers (`4,151 ms`) due to Python GIL contention across pure-CPU parsing/validation stages.

---

## 3. DEX-9 Integration Contract

DEX-9 (Structured Output Generation, Consolidation & Delivery Packaging) consumes:
- `Dex8BatchRecord` (`batch_id`, `job_id`, `execution_id`, `batch_status`, `quality_summary`, `documents`)
- Published per-document atomic outputs: `outputs/<job_id>/<execution_id>/doc_<document_id>_json`
- Batch reports: `summary_output_key`, `failed_report_key`, `manifest_output_key`
- In-memory validation results via `orch.get_validation_output(batch_id, document_id, customer_id=...)`
- Never package `FAILED` or `REJECTED` documents as successful deliverables; link every consolidated row back to `(batch_id, document_id, extraction_id, validation_run_id)`.

---

## 4. Reproducible Commands

```bash
cd /workspaces/Workora/workora-engine
pytest -q && mypy --config-file pyproject.toml && flake8 --max-line-length=100 src tests
bandit -r src -q
```
