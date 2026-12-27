# DEX-5 — Baseline Assessment (Invoice Header, Field & Line-Item Extraction)

**Date:** 2026-12-27  
**Service Code:** `ServiceCode.DOCUMENT_EXTRACTION`  
**Milestone:** DEX-5 (Invoice Header, Field & Line-Item Extraction)

---

## 1. Verified Prerequisites (DEX-0 through DEX-4)

- **DEX-0:** Architecture aligns with `DEX0_ARCHITECTURE.md` §6 (`Canonical InvoiceDocument` + `ExtractedField` + `Decimal` money + zero invented confidence + no silent correction).
- **DEX-1:** Document ingestion, validation, SHA-256, `0o700`/`0o600` isolation, quarantine verified.
- **DEX-2:** Native PDF extraction, coordinates, table candidates, mixed-page routing verified.
- **DEX-3:** Hybrid routing, pure-stdlib preprocessing, replaceable `OcrEngine` adapters (note: live Tesseract/pypdfium2/Pillow still NOT installed offline).
- **DEX-4:** Frozen `dex4.v1` contract (`SourceDocumentAnalysis`, `DerivedDocument`, `PageLayoutResult`, `LayoutElement`, `LayoutRegion` ×20, `StructuredTable`) verified.
- **E5 `standardisation.py`:** Inspected (`standardise_text`, `_CURRENCY_SYMBOLS`, `_ISO_CURRENCIES`, `_AMBIGUOUS_SLASH_DATE_RE`). DEX-5 aligns with E5's exact `Decimal` & ambiguous-date refusal philosophy without importing private `_` symbols across packages, and extends parsing for parenthesised negatives, trailing minus/`CR`, named-month dates, ambiguous `"1,234"` numbers, and bank/payment masking.
- **Dependencies:** `pyproject.toml` remains `dependencies = []` (frozen stdlib `@dataclass` models; no `pydantic` installed).

## 2. Scope Boundary Check

DEX-5 implements **extraction and safe normalisation only** (`INVOICE`, `CREDIT_NOTE`, `DEBIT_NOTE`):
- Non-invoice categories remain in `non_invoice_summaries` (never forced into invoices).
- **NOT implemented in DEX-5:** financial arithmetic validation, tax calculation verification, invoice-to-PO/payment/statement reconciliation, human review UI, cloud deployment, email ingestion, external AI.
