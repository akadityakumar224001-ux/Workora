# DEX-11 — End-to-End Acceptance & Production-Readiness Report

**Date:** 2026-12-27
**Service:** Workora Service 2 — PDF & Invoice Extraction (`DEX-0` through `DEX-11`)
**Production-Readiness Classification:** **`B. DEVELOPMENT READY`** *(NOT `PILOT READY` or `PRODUCTION CANDIDATE`)*

---

## 1. Executive Summary

All 12 milestones of **PDF & Invoice Extraction** (`DEX-0`–`DEX-11`) are implemented in pure Python 3.14 stdlib (`dependencies = []`) reusing the shared Workora core (`E1`–`E11`). The complete zero-mock acceptance suite (`tests/e2e/test_dex_acceptance.py`) validated Scenarios A–F end to end, catching and fixing a genuine **HIGH** classification defect (`DEF-001` in `classifier.py`).

**Honest classification rationale (`DEVELOPMENT READY`):**
- **Cannot yet be `PILOT READY`:** Live OCR binaries (`tesseract`, `tessdata`, `pypdfium2`, `Pillow`) are absent offline (`DEF-002`); zero real-world labelled vendor invoices have been measured for extraction accuracy (`DEF-009`); pure-stdlib PDF parser lacks `/ObjStm`/Type3 coverage (`DEF-008`); DEX-7/DEX-8 batch registries remain in memory (`DEF-003`).
- **Ready for next engineering phase:** Modular contracts (`dex5.v1`, `dex6.v1`, `dex7.v1`, `dex8.v1`, `dex9.v1`, `dex9.manifest.v1`) are stable, strictly typed (`mypy --strict`), lint-clean (`flake8`), security-scanned (`bandit` 0 High), and backed by reproducible synthetic tests and benchmarks.

---

## 2. End-to-End Acceptance Scenarios (`tests/e2e/test_dex_acceptance.py`)

| Scenario | Scope | Outcome |
|---|---|---|
| **A — Simple 20-Invoice Batch** | 20 multi-vendor PDFs -> DEX-8 -> DEX-9 (CSV/XLSX/JSON/JSONL/ZIP); `2400.00 GBP`, schema tags, ZIP `testzip()`. | **Passed** |
| **B — Mixed Quality 30-Doc Batch** | 18 clean + 4 missing total + 2 duplicate SHA-256 + 6 invalid/malicious (`exe`, empty, corrupt, traversal ×2, fake `jpg`); `19` completed, `4` review, `7` rejected/duplicate. | **Passed** |
| **C — Complex Batch** | Multi-page `GBP`, `EUR`, negative `CREDIT_NOTE`, `DEBIT_NOTE`; strict currency separation (`120.00 GBP`, `120.00 EUR`, `-60.00 GBP`, `36.00 GBP`), doc types preserved (caught & fixed `DEF-001`!). | **Passed** |
| **D — Human Correction** | Wrong total (`199 -> 120`) + ambiguous date (`03/04/2026`) -> DEX-7 correction -> revalidation (`PASS`) -> 2nd review -> DEX-9 `CORRECTED` export; original DEX-5 untouched; audit chain intact. | **Passed** |
| **E — Interruption & Recovery** | Batch cancelled -> `CANCELLED` -> `resume=True` completes `2/2` cleanly without duplicates. | **Passed** |
| **F — Delivery Integrity Failure** | Published artifact tampered -> diagnostic reports `package_integrity_passed=False` -> retrieval blocked -> `v2` published cleanly while `v1` remains immutable in registry. | **Passed** |

---

## 3. Extraction Accuracy, OCR & Language Coverage

- **Labelled real-world corpus tested:** **None** (synthetic ground-truth PDFs only — no real-world accuracy percentage is claimed).
- **Live OCR tested languages:** **None** (mock adapters only in DEX-3 due to missing `tesseract` + `tessdata`).

---

## 4. Measured Performance Summary (Synthetic Workloads, Offline Linux Sandbox)

*(Carried forward from verified milestone benchmarks — no synthetic number invented.)*
- **DEX-1 ingestion:** single PDF `32.22 ms`, `12 MiB` PDF `72.83 ms` (`1.14 MiB` peak), bulk 50 par4 `1,538 ms` (`32.5 docs/s`), SHA-256 `875.7 MiB/s`.
- **DEX-2 native PDF:** 1p `6.48 ms`, 10p `22.32 ms`, 50p `1,969.81 ms` (`3.37 MiB` peak).
- **DEX-4 layout & segmentation:** 20p/10-invoice bundle `44 ms` (`454.5 p/s`), 100-doc par4 `578.8 ms` (`172.8 docs/s`).
- **DEX-5 extraction:** 20 invoices / 100 line items `135.13 ms` (`148.0 inv/s`, `259,854 B` peak).
- **DEX-6 validation:** 1,500-line invoice `891.98 ms`; 50 docs × 10 lines `1,111.09 ms` seq vs `1,134.24 ms` par4.
- **DEX-8 batch orchestration:** 10 docs `891.08 ms` (`673.3 docs/min`), 50 docs seq `3,985.39 ms` (`752.7 docs/min`), 100 docs par4 `7,795.60 ms` (`769.7 docs/min`, `3.9 MB` peak).
- **DEX-9 packaging (CSV+XLSX+JSON+JSONL+ZIP):** 200 invoices / 4,000 lines `4,749.25 ms` (`31.6 MB` peak, `569,714 B` ZIP).

---

## 5. Security, QA & Defect Summary

- **Security scan (`bandit -r src -q`):** `0` High, `6` Medium (pre-existing E3 `B314`), `14` Low (`13` pre-existing + `1` benign DEX-9 `B406`), `0` `#nosec`, `46,920` LOC.
- **Verified controls:** Path traversal rejection, content-signature detection, zero macro/script/code execution, formula-injection escaping (CSV/XLSX), leading-zero preservation, masked bank/tax IDs in `to_public_dict()` and default exports, CRLF log-injection sanitisation, tenant IDOR rejection, tamper-evident SHA-256 audit chain, SHA-256 checkpoints & artifact retrieval verification, `0o700`/`0o600` local storage permissions, zero external AI calls.
- **Defect register:** See [DEX11_DEFECT_REGISTER.md](DEX11_DEFECT_REGISTER.md) (`1` HIGH fixed, `1` HIGH offline OCR blocker, `6` MEDIUM, `2` LOW).
- **`pytest -q`:** `243 passed in 14.27s` (0 failed, 0 skipped, 0 warnings; baseline before DEX-11 was `238 passed`).
- **`mypy --config-file pyproject.toml`:** `Success: no issues found in 126 source files` (`strict = true`).
- **`flake8 --max-line-length=100 src tests`:** `0` findings (exit 0).

---

## 6. Recommended Next Development Phase

1. **Before running a customer pilot on Service 2:** Provision approved host dependencies (`tesseract-ocr` + `tessdata`, `pypdfium2`, `Pillow`, `pypdf`, `pdfplumber`), evaluate extraction accuracy on an authorised labelled multi-vendor invoice corpus, attach persistent `MetadataStore`/SQL adapters for DEX-7/DEX-8, extend E10 backup glob for `dex8cp_*`, and add the `extract-documents` CLI wrapper.
2. **Wait for explicit approval** before starting Service 3 (**Reports & Business Intelligence**) or the customer-facing platform.
