# DEX-6 — Baseline Verification & Pre-Implementation Assessment

**Date:** 2026-12-27
**Milestone:** `DEX-6` — Extraction Validation, Financial Consistency & Exception Detection

---

## 1. Verified Prerequisite Milestones

| Milestone | Status Verified in Code & Tests | Key Notes |
|---|---|---|
| E1–E11 Shared Core & Service 1 | Verified | `core/status.py`, `core/exceptions.py`, `core/logging.py`, `exceptions/models.py` (`ExceptionStatus`), `validation/scoring.py` (coverage-aware scoring pattern). |
| DEX-0 Architecture | Verified | `docs/services/document-extraction/DEX0_*.md` present and roadmap updated through DEX-5. |
| DEX-1 Document Ingestion | Verified | `ingestion.py`, `validators.py`, `metadata_store.py`, `models.py`, `config.py`. |
| DEX-2 Native PDF Extraction | Verified | `stdlib_pdf_parser.py`, `layout.py`, `tables.py`, `quality.py`, `pdf_native.py`. |
| DEX-3 OCR & Preprocessing | Verified (offline blocker remains) | Pure-stdlib preprocessing and adapters tested; `tesseract`, `tessdata`, `pypdfium2`, and `Pillow` remain unavailable in this sandbox. |
| DEX-4 Classification & Layout | Verified | `classifier.py`, `layout_analysis.py`, `table_structure.py`, `segmentation.py`, `dex4_pipeline.py`. |
| DEX-5 Invoice Extraction (`dex5.v1`) | Verified | `dex5_models.py`, `dex5_parsing.py`, `dex5_header_extractors.py`, `dex5_line_items.py`, `dex5_pipeline.py`. Immutable `CanonicalInvoiceRecord` with exact `Decimal`, `ExtractedField[T]` provenance, `confidence=None`, and payment masking. |

---

## 2. Baseline Test & Static Analysis State

- **`pytest -q`:** `219 passed in 11.01s` (0 failures, 0 warnings).
- **`mypy --config-file pyproject.toml`:** `Success: no issues found in 109 source files` (`strict = true`).
- **`flake8 --max-line-length=100 src tests`:** `0` findings.
- **`bandit -r src -q`:** `0` High, `6` Medium (pre-existing E3 `B314`), `11` Low (`7` pre-existing + `4` DEX-3 `B404`/`B603`), `0` `#nosec`.
- **Git status:** Untracked `workora-engine/`, `Workora/`, `WORKORA-ENGINE-IMPLEMENTATION-PLAN.md`, `.vscode/`. All 6 original `Workora/` source document SHA-256 checksums unchanged.

---

## 3. Reusable Shared Capabilities & Architectural Conventions

- **Runtime model convention:** The repository uses zero external runtime dependencies (`dependencies = []`) and pure Python 3.14 stdlib `@dataclass(frozen=True, slots=True)` + `StrEnum` models. **Pydantic is not installed** in this environment; DEX-6 follows the exact repository convention instead of introducing an unapproved dependency.
- **Reused shared enums/utilities:**
  - `ExceptionStatus` from `workora_engine.exceptions.models` (`OPEN`, `REVIEW_REQUIRED`, `ACKNOWLEDGED`, `RESOLVED`, `WAIVED`, `REJECTED`).
  - `ErrorCode`, `ProcessingError`, `DataError` from `workora_engine.core.exceptions`.
  - `LogContext`, `get_logger`, `redact_sensitive_data` from `workora_engine.core.logging`.
  - `utc_now` from `workora_engine.core.models`.
  - Transparent coverage-aware scoring safeguards aligned with `workora_engine.validation.scoring` (separate `NOT_ASSESSED` from `VALID`, `CRITICAL` always overrides overall score).
- **Existing `DEX-5` contract compatibility:** `CanonicalInvoiceRecord` uses `frozen=True, slots=True`, guaranteeing DEX-6 cannot mutate extracted values in place. DEX-6 produces an independent versioned `DocumentValidationReport` (`dex6.v1`) referencing `extraction_id` and `derived_document_id`.

---

## 4. Gaps & Known Risks Addressed in DEX-6

1. **No extraction-level financial validation existed:** DEX-5 intentionally avoided arithmetic, tax, cross-field, date-sequence, currency-consistency, and document duplicate checks.
2. **Sensitive data risk:** Validation diagnostics and exception records must never expose raw bank account / IBAN values in routine logs or `to_public_dict()` outputs.
3. **No global historical store:** Duplicate detection in DEX-6 is strictly scoped to the provided batch / explicit in-memory reference records (`scope="BATCH_ONLY"`), never claiming global historical deduplication.
4. **No country-specific tax compliance database:** Tax checks evaluate internal mathematical consistency (`taxable_base * tax_rate / 100` vs `tax_amount`, `sum(tax_entries)` vs header `tax_amount`) and never claim legal tax compliance.
5. **No unapproved dependencies:** Implemented using pure Python stdlib (`decimal`, `datetime`, `hashlib`, `concurrent.futures`, `json`, `re`).

---

## 5. Planned DEX-6 Modules

- `dex6_models.py` — Versioned enums, rounding/calculation profiles, `Dex6Config`, and immutable validation result contracts.
- `dex6_rules_fields.py` — Field-level, evidence, date/reference, currency/sign, and cross-field validators.
- `dex6_rules_financial.py` — Exact-`Decimal` line-item, tax consistency, invoice subtotal/grand-total, and payment-balance validators.
- `dex6_integrity_and_scoring.py` — Scoped duplicate indicators, exception generation, 7-dimension quality assessment, and human-review recommendations.
- `dex6_pipeline.py` — Strict JSON config loader, single-document validator, and bounded-concurrency batch orchestrator.
