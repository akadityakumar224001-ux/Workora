# WORKORA-ISM-003 — Customer Mapping Workbook Specification

**Template Version:** `ism.workbook.v1`  
**Format:** Pure-stdlib OOXML `.xlsx` (atomic `0o600` write)

## 1. Worksheets
1. **`Instructions`** — Purpose, definitions of `APPROVE` / `REJECT` / `CORRECT` / `NEEDS_CLARIFICATION`, return guidance, security notice, `mapping_request_id`, `schema_fingerprint`, `template_version`.
2. **`Mapping Review`** — 15 columns (`A`–`O`):
   - Locked reference metadata (`A`–`J`, `N`, `O`): `Mapping ID`, `Source Filename`, `Source Worksheet`, `Original Column Name`, `Suggested Canonical Field`, `Alternative Suggestions`, `Detected Data Type`, `Sample Values` (suppressed unless authorised & non-sensitive), `AI / Deterministic Explanation`, `Recommendation Status`, `Required / Optional`, `Reference Checksum`.
   - Unlocked editable columns (`K`–`M`): `Customer Decision` (list dropdown: `APPROVE,REJECT,CORRECT,NEEDS_CLARIFICATION`), `Corrected Canonical Field` (list dropdown referencing `'Canonical Field Definitions'!$A$2:$A$N`), `Customer Comments`.
   - Frozen header row, styled fills/borders, column widths, wrap text, `<sheetProtection>` (**UX guidance only — NOT a security boundary**).
3. **`Unmapped Columns`** — All unresolved source columns with reason and detected type.
4. **`Canonical Field Definitions`** — Target fields, business descriptions, expected types, required/optional flags, configured aliases.
5. **`Change Summary`** — Status counts (`AUTO_APPROVED`, `CUSTOMER_APPROVED`, `OPERATOR_APPROVED`, `REVIEW_REQUIRED`, `INCOMPATIBLE`, `REJECTED`, `UNMAPPED`), AI status, consolidation readiness, request metadata.
6. **`_Metadata` (`veryHidden`)** — Integrity key-value record (`mapping_request_id`, `schema_fingerprint`, `template_version`, `tenant_id`, `customer_ref`, `source_filename`, `worksheet_name`, `mapping_version`).

## 2. Safe Import Validation (`import_mapping_workbook`)
Every returned workbook undergoes:
1. Symlink & ZIP magic-byte verification (never trusts `.xlsx` extension alone).
2. Macro detection (`xl/vbaProject.bin` → quarantined `ACTIVE_CONTENT_DETECTED`).
3. Hardened E3 `inspect_excel()` check (blocks zip bombs, XXE, path traversal, corruption).
4. Required worksheet check (`_Metadata`, `Mapping Review`).
5. `_Metadata` validation (`mapping_request_id`, `template_version`, `schema_fingerprint`).
6. Per-row validation: unknown/duplicate/missing `mapping_id`, tampered reference columns or `reference_checksum`, invalid decision value, invalid canonical field on `CORRECT`, data-type incompatibility, `APPROVE` without suggestion.
7. Cross-row conflict detection (multiple approved columns claiming the same canonical field → `CONFLICTING_MAPPING`).
8. Formula-injection escaping preserved via E5 `sanitize_spreadsheet_cell()`. Formulas & macros are **never** executed.
