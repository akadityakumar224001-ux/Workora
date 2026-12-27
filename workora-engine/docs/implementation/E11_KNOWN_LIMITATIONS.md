# Workora Core Engine — E11 Known Limitations & Outstanding Defects

## 1. Functional & Architectural Limitations
- **Parquet disabled:** `OutputFormat.PARQUET` is explicitly rejected pending approved `pyarrow`/`polars`.
- **Excel limits:** XLSX exports enforce Excel's `1,048,576`-row sheet limit (including header); large outputs should use CSV (or Parquet once added). Formula cells do not recalculate inside Workora; uncached formulas are flagged.
- **In-memory stages:** E5 consolidation streams CSV chunks, whereas E6 deduplication/reconciliation, E7 quality assessment (`Sequence[SourceRecord]`, `UNIQUE` key sets), and E8/E9 manifest loading hold per-dataset structures in memory. Full 1M-row end-to-end E3→E9 execution is **not** guaranteed within small RAM budgets; streaming `1M` rows is currently verified for E3 ingestion (`0.38 MiB`) and E4 sampled profiling (`7.92 MiB`).
- **Mid-pipeline crash recovery:** concrete E1–E7 `run_data_processing_pipeline` jobs store lightweight checkpoint summaries rather than full serialised `IngestionResult`/`DatasetSchema` objects; after a crash mid-run, restart from Stage 1 (only custom `PipelineOrchestrator` stages resume mid-pipeline).
- **Local storage & metadata:** `LocalMetadataStore` and `ArtifactRegistry` use atomic JSON files rather than ACID SQLite/PostgreSQL. Concrete E3–E7/E9 adapters still use `LocalStorageBackend` (`resolve_internal_path`, `os.replace`) rather than pure cloud object storage.
- **Metadata-only backups:** `backup-metadata` backs up `metadata/`, `registry/`, manifests, and checkpoint metadata — **not** raw `inputs/` or delivered data blobs (`deliveries/`).
- **No OS hard memory cap:** memory limits rely on cooperative `tracemalloc` checks rather than cgroups/ulimits.
- **No live multi-process worker / queue:** single-process threading (`BoundedSemaphore`) only.

## 2. Unresolved External / Environment Defects
| Severity | Item | Impact |
|---|---|---|
| P2 | Missing `defusedxml` (`B314`/`B405` Bandit findings on E3 guarded stdlib XML) | Mitigated by `BoundedXmlStream`, but `defusedxml` should replace stdlib parsing before production |
| P2 | Missing `setuptools` in offline sandbox venv | `pip install` cannot build wheel offline without cached `setuptools`; verified via `PYTHONPATH=src` in clean venv |
| P2 | Missing malware scanner & `pip-audit` | Untrusted file malware defense and dependency CVE automation are absent |
| P2 | Missing `ruff`, `pyright`, `hypothesis`, `pyarrow`, `polars`, `openpyxl`, `PyYAML` | Cannot run Ruff/Hypothesis/Parquet/YAML in current environment |
| P3 | `WORKORA-OPS-001` file in `Workora/` duplicates `Workora - Product Idea.txt` | Real internal operating model document missing |
| P3 | Live OS `SIGTERM` subprocess test not executed | `ShutdownCoordinator` unit-tested directly rather than via killed subprocess |
| P3 | `DELIVERY_MANIFEST.json` embeds `created_at` | Two ZIP builds at different timestamps match on `content_tree_sha256` and entry DOS timestamps (`2020-01-01`), not manifest bytes |
