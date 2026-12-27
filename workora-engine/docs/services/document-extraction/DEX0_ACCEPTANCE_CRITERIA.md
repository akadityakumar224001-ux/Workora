# DEX-0 — Acceptance Criteria & Phase Gates

## 1. DEX-0 Milestone Acceptance Criteria (Current Milestone)

| # | Criterion | Status |
|---:|---|---|
| 1 | Existing shared core engine (E1–E11) reviewed & reusable modules mapped without duplication | Met (`DEX0_BASELINE_ASSESSMENT.md`) |
| 2 | Environment tool/package availability verified honestly (no assumed OCR binaries) | Met (verified zero PDF/OCR binaries/libs installed) |
| 3 | Complete 18-stage modular architecture, data flow, canonical `InvoiceDocument` model, and error/security/performance designs documented | Met (`DEX0_ARCHITECTURE.md`) |
| 4 | Document classification, hybrid native-vs-OCR strategy, confidence-vs-validation distinction, and human review model specified | Met |
| 5 | Base extraction vs. separately quoted Reconciliation Add-On boundary clearly defined | Met |
| 6 | Realistic technology comparison with licensing, commercial use, local execution, and external data-transfer analysis | Met (`DEX0_TECHNOLOGY_DECISIONS.md`) |
| 7 | Incremental `DEX-0`–`DEX-11` roadmap with objectives, dependencies, tests, risks, and deliverables | Met (`DEX0_IMPLEMENTATION_ROADMAP.md`) |
| 8 | Strict scope boundary respected: zero extraction code, zero installs, zero shared core edits | Met |

## 2. Entry Gate Before Starting DEX-1
1. User approval of `DEX0_ARCHITECTURE.md` and `DEX0_TECHNOLOGY_DECISIONS.md`.
2. Explicit approval to add/pin `Pillow` and `pypdf` for DEX-1 (and `pdfplumber`, `pypdfium2`, `pytesseract` + `tesseract-ocr` for DEX-2/DEX-3).
3. Confirmation of initial regional target defaults (e.g., default currencies, regional date order policy, tax-inclusive vs tax-exclusive credit-note conventions).
4. Confirmation of whether multi-invoice-in-one-PDF splitting belongs in initial DEX-4 MVP or a follow-up increment.

## 3. Target Exit Criteria for Future Production Service (DEX-11)
- All synthetic acceptance scenarios pass (digital PDFs, scanned PDFs, mixed PDFs, JPG/PNG/TIFF, multi-page tables, credit/debit notes, duplicates, conflicting totals, encrypted/corrupted/malicious PDFs).
- Native digital PDFs demonstrably skip OCR (`EXTRACTION_METHOD = NATIVE_PDF_TEXT`).
- `Decimal` arithmetic invariants verified with zero silent financial corrections.
- High OCR confidence never bypasses validation or hides failed arithmetic rules.
- Temporary rendered page images purged safely after execution; zero sensitive invoice content logged.
- Malware scanning integrated and license review completed before processing real customer documents.
- Measured bulk benchmark data (runtime, peak memory, per-page OCR latency) documented before any SLA or capacity promise.
