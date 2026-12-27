# DEX-11 — Milestone Audit & End-to-End Pipeline Architecture

**Date:** 2026-12-27
**Environment:** Python `3.14.2`, Linux offline sandbox, `workora-engine 0.1.0` (`dependencies = []`)

---

## 1. Milestone-by-Milestone Status (Verified in Source & Tests)

| Milestone | Classification | Key Modules | Notes |
|---|---|---|---|
| **DEX-0** | Documentation only | `DEX0_*.md` | Architecture, tech decisions, roadmap, acceptance criteria. |
| **DEX-1** | **Implemented and tested** | `models.py`, `config.py`, `validators.py`, `metadata_store.py`, `ingestion.py` | Zero-dep PDF/JPG/PNG/TIFF validation, SHA-256, quarantine, duplicate detection. (`pypdf`/`Pillow` & AV scanning not installed.) |
| **DEX-2** | **Implemented and tested** | `extraction_models.py`, `extraction_interfaces.py`, `stdlib_pdf_parser.py`, `layout.py`, `tables.py`, `quality.py`, `pdf_native.py` | Native PDF parser, coords, reading order, table candidates, mixed-page routing. (`/ObjStm` & complex vendor PDFs need `pypdf`/`pdfplumber`.) |
| **DEX-3** | **Blocked / Partially implemented** | `ocr_models.py`, `ocr_interfaces.py`, `preprocessing.py`, `ocr_adapters.py`, `ocr_quality.py`, `ocr_pipeline.py` | Pure-stdlib preprocessing & adapters complete; **live OCR blocked offline** (`tesseract`, `tessdata`, `pypdfium2`, `Pillow` absent). |
| **DEX-4** | **Implemented and tested** | `dex4_models.py`, `classifier.py`, `layout_analysis.py`, `table_structure.py`, `segmentation.py`, `dex4_pipeline.py` | 9 categories, 20 region types, multi-invoice segmentation, multi-page tables. **DEX-11 fixed `inv_title` spillover bug (`DEF-001`).** |
| **DEX-5** | **Implemented and tested** | `dex5_models.py`, `dex5_parsing.py`, `dex5_header_extractors.py`, `dex5_line_items.py`, `dex5_pipeline.py` | `dex5.v1`, exact `Decimal`, safe date/number/currency refusal, line-item dedup, scoped `VendorTemplate`, masking. |
| **DEX-6** | **Implemented and tested** | `dex6_models.py`, `dex6_rules_fields.py`, `dex6_rules_financial.py`, `dex6_integrity_and_scoring.py`, `dex6_pipeline.py` | `dex6.v1`, exact-`Decimal` math/tax/balance profiles, `BATCH_ONLY` duplicates, 7-dim scoring (`CRITICAL`->`FAILED`). |
| **DEX-7** | **Implemented and tested** | `dex7_models.py`, `dex7_security_and_audit.py`, `dex7_corrections.py`, `dex7_service.py` | `dex7.v1`, RBAC + tenant IDOR guard, SHA-256 hash-chained audit, immutable corrections, revalidation, 2nd review, rollback. |
| **DEX-8** | **Implemented and tested** | `dex8_models.py`, `dex8_checkpoints.py`, `dex8_orchestrator.py` | `dex8.v1`, partial acceptance, OCR semaphore, E8 retry reuse, SHA-256 checkpoints, resume, cancellation. |
| **DEX-9** | **Implemented and tested** | `dex9_models.py`, `dex9_consolidation.py`, `dex9_writers.py`, `dex9_packager.py` | `dex9.v1` / `dex9.manifest.v1`, CSV/XLSX/JSON/JSONL + ZIP, 4 release policies, E9 `ArtifactRegistry`. (Parquet deferred.) |
| **DEX-10** | **Implemented and tested** | `dex10_reliability.py` (+ reused E10 `operations/`) | Log sanitisation, diagnosis, live checkpoint/artifact inspector, orphan cleanup, local metrics, shutdown guard, 13 runbooks. |
| **DEX-11** | **Implemented and tested** | `tests/e2e/test_dex_acceptance.py` | Scenarios A–F end-to-end acceptance, contract validation, defect register, honest readiness assessment. |

---

## 2. Actual End-to-End Data Flow

```text
Document Bytes / Stream
  -> DEX-1 ingest_document_stream (LocalStorageBackend 0o700/0o600, SHA-256, DUPLICATE_CONTENT)
  -> DEX-2 extract_pdf_document   (or DEX-3 process_document_hybrid when OCR binaries installed)
  -> DEX-4 analyze_document_dex4  (classification, regions, tables, segmentation -> DerivedDocument)
  -> DEX-5 extract_documents_dex5 (dex5.v1 CanonicalInvoiceRecord, exact Decimal, ExtractedField[T])
  -> DEX-6 validate_documents_dex6 (dex6.v1 DocumentValidationReport, BATCH_ONLY dupes, 7-dim score)
  -> DEX-7 HumanReviewService     (dex7.v1 ReviewCase, RBAC, hash-chained audit, derived revalidation)
  -> DEX-8 Dex8BatchOrchestrator  (dex8.v1 partial batch, E8 retries, dex8cp_* checkpoints, cancel/resume)
  -> DEX-9 package_and_publish_dex9 (dex9.v1 CSV/XLSX/JSON/JSONL + ZIP + ArtifactRegistry v1/v2)
  -> DEX-10 dex10_reliability     (diagnostics, live SHA-256 audit, orphan cleanup, metrics, shutdown)
```

---

## 3. Supported Formats, Document Types, Languages & CLI State

- **Document formats:** `PDF`, `JPG`/`JPEG`, `PNG`, `TIFF`/`TIF` (content-signature validated).
- **Document categories classified (DEX-4):** `INVOICE`, `CREDIT_NOTE`, `DEBIT_NOTE`, `RECEIPT`, `PURCHASE_ORDER`, `DELIVERY_NOTE`, `VENDOR_STATEMENT`, `OTHER_BUSINESS_DOCUMENT`, `UNKNOWN`.
- **Invoice extraction categories (DEX-5):** `INVOICE`, `CREDIT_NOTE`, `DEBIT_NOTE`.
- **Tested OCR languages:** **None live** (sandbox lacks `tesseract` + `tessdata`; English/multilingual paths verified via mocks only in DEX-3).
- **Output formats (DEX-9):** `CSV`, `XLSX` (multi-sheet + auto-split), `JSON`, `JSONL`, deterministic `ZIP`. **Parquet:** Not implemented (`pyarrow` absent).
- **CLI (`workora-engine`):** 16 working subcommands cover shared engine + Service 1 (`DATA_PROCESSING`) + health/recovery/backup (`diagnose`, `recover-scan`, `cleanup-orphans`, `backup-metadata`, `restore-metadata`). **No DEX-specific CLI subcommand (`extract-documents`) exists yet** (`DEF-004`).

---

## 4. Installation Verification (`pyproject.toml`)

- `requires-python = ">=3.12"`, `dependencies = []` (zero required runtime dependencies).
- Tested on `Python 3.14.2` with `PYTHONPATH=src python3 -m workora_engine --help` (exit 0).
- Optional host packages currently present: `defusedxml` (`True`, undeclared). Absent: `pypdf`, `pdfplumber`, `pypdfium2`, `PIL`, `pydantic`, `pyarrow`, `tesseract`, `pdftoppm`, `ruff`, `hypothesis`, `pip-audit`.
