# RBI-11 — Baseline Assessment & Production Readiness Defect Register

**Milestone:** RBI-11 — Production Reliability, Security, Performance & Operational Recovery  
**Date:** 2026-12-27  
**Baseline:** `306 passed in 19.35s`, `mypy --strict` clean (`176` source files), `flake8` `0` findings, `bandit` `0 HIGH / 6 pre-existing MEDIUM (E3 B314) / 14 pre-existing LOW / 0 #nosec`.

---

## Structured Defect Register

| ID | Severity | Module | Issue | Root Cause | Status / Fix |
| --- | --- | --- | --- | --- | --- |
| `DEF-RBI11-001` | **HIGH** | `dashboard_registry.py:176` | Invalid section raises `ValueError` instead of `ProcessingError` | `DataError` paired with `CONFIGURATION_ERROR` (`PROCESSING`) | **Fixed** → `ProcessingError` + regression test |
| `DEF-RBI11-002` | **HIGH** | `report_service.py:156` | `CATALOGUE_ONLY` template raises `ValueError` instead of `ProcessingError` | `DataError` paired with `CONFIGURATION_ERROR` (`PROCESSING`) | **Fixed** → `ProcessingError` + regression test |
| `DEF-RBI11-003` | **HIGH** | `report_service.py:174` | Invalid customer config raises `ValueError` instead of `ProcessingError` | `DataError` paired with `CONFIGURATION_ERROR` (`PROCESSING`) | **Fixed** → `ProcessingError` + regression test |
| `DEF-RBI11-004` | **HIGH** | `dashboard_service.py:493` | Non-reconciliation validation failure raises `ValueError` | Ternary passed `CONFIGURATION_ERROR` into `DataError` | **Fixed** → explicit `ProcessingError` vs `DataError` + regression test |
| `DEF-RBI11-005` | **MEDIUM** | `operations/backup.py:62` | E10 metadata backup skipped `reports/` & `dashboards/` `manifest.json` | `_collect_metadata_files()` scanned only `outputs/` | **Fixed** (additive scan) + restore round-trip test |
| `DEF-RBI11-006` | **MEDIUM** | `template_registry.py`, `dashboard_registry.py`, `reconciliation_service.py`, `recurring_service.py` | Restart hydration from disk JSON not implemented | Persistence writes `0o600` JSON; constructor doesn't reload | **Open** (documented limitation) |
| `DEF-RBI11-007` | **MEDIUM** | `reconciliation_matching.py` | `1M` rows/side uses `1,348 MB` Python heap (`tracemalloc`) | Retains all `RecordMatchEntry` objects in RAM | **Open** (recommend disk-spilled writer) |
| `DEF-RBI11-008` | **MEDIUM** | `calc_service.py` | `1M` rows grouped uses `306 MB` Python heap (`tracemalloc`) | Per-group row lists held in memory | **Open** (recommend streaming / DuckDB) |
| `DEF-RBI11-009` | **LOW** | `report_renderers.py`, `report_pdf.py` | Minimal pure-stdlib OOXML/PDF styling (no auto-filter XML / Unicode fonts) | `openpyxl`/`reportlab` absent (`dependencies = []`) | **Open** |
| `DEF-RBI11-010` | **INFO** | `/workspaces/Workora/Workora/*` | `WORKORA-PRD-001` missing; `Workora - Product Idea.txt` matches `WORKORA-OPS-001` SHA-256 | Pre-existing source docs state | **Open** (docs untouched) |
