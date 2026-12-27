# DEX-7 — Implementation Report (`dex7.v1`)

**Milestone:** `DEX-7` — Human Review, Exception Resolution & Controlled Corrections
**Status:** **COMPLETE (backend workflow, RBAC guards, tamper-evident audit, controlled corrections & revalidation)**
**Scope Boundaries Preserved:** Backend engine only — zero customer portal, zero frontend UI, zero email notifications, zero accounting/PO/payment/statement reconciliation, zero autonomous AI corrections or approval, zero cloud deployment, zero billing, zero external runtime dependencies (`dependencies = []`).

---

## 1. Summary of Delivered Capabilities

1. **Review Case & Queue Management (`dex7_models.py`, `dex7_service.py`):**
   - Full lifecycle state machine (`OPEN`, `QUEUED`, `ASSIGNED`, `IN_PROGRESS`, `PENDING_SECOND_REVIEW`, `APPROVED`, `REJECTED`, `RETURNED_FOR_CORRECTION`, `CANCELLED`, `CLOSED`) enforced via `ALLOWED_CASE_TRANSITIONS`.
   - Duplicate active case prevention for identical `(tenant_id, derived_document_id, unresolved_exception_set)`.
   - Queue filtering (`status`, `document_type`, `min_priority`, `assigned_reviewer`, `unassigned_only`, `overdue_only`, `pending_second_review_only`), anti-starvation aging sort (`priority + age_hours * aging_boost_per_hour`), and bounded pagination (`max_queue_page_size`).
2. **Source Evidence Inspection (`dex7_models.py`, `dex7_service.py`):**
   - Read-only `SourceEvidenceView` preserving document/extraction links, page, bbox, native/OCR text, region, element ref, alternative candidates, validation status, and exception IDs. Sets `evidence_available=False` when missing — never fabricates coordinates. Masks sensitive fields (`vendor_bank_details`, bank numbers) in `to_public_dict()`.
3. **Field-Level Review & Controlled Corrections (`dex7_corrections.py`, `dex7_service.py`):**
   - All 6 correction types (`VALUE_CORRECTION`, `NORMALISATION_CORRECTION`, `FIELD_MARKED_MISSING`, `FIELD_MARKED_NOT_APPLICABLE`, `EXTRACTION_REJECTION`, `LINE_ITEM_CORRECTION`).
   - Strict allow-lists (`ALLOWED_HEADER_FIELDS`, `ALLOWED_LINE_FIELDS`), control-character rejection, ISO date validation, finite `Decimal` parsing, ISO currency membership check, and zero execution of submitted text.
   - Immutable `FieldCorrectionRecord` history applied strictly to a derived `CanonicalInvoiceRecord` copy (`dataclasses.replace`) — **original DEX-5 extraction and `raw_value` provenance are never modified**.
4. **Exception Resolution (`dex7_service.py`):**
   - Reuses `ExceptionStatus` and `ALLOWED_EXCEPTION_TRANSITIONS` from `workora_engine.exceptions.models` plus controlled reopen (`RESOLVED`/`WAIVED`/`REJECTED` -> `OPEN`) restricted to `REOPEN_CASE` role.
   - Mandatory reason/justification on all transitions; `CRITICAL` waivers require `WAIVE_CRITICAL` (`REVIEW_SUPERVISOR` / `ADMINISTRATOR`) and trigger mandatory second review.
   - Blocks marking correction-linked exceptions `RESOLVED` while revalidation is pending; never treats `ACKNOWLEDGED` as `RESOLVED`.
5. **Approval, Second Review & Release Separation (`dex7_service.py`):**
   - Decisions: `APPROVE`, `REJECT`, `RETURN_FOR_CORRECTION`, `REQUEST_SECOND_REVIEW`, `MARK_UNUSABLE`.
   - Unresolved `CRITICAL` exceptions and pending revalidation block approval.
   - Configurable second-review triggers: high-risk vendor/bank field edits, financial total edits (`>= second_review_amount_delta_threshold`), and critical exception waivers. Self second-review blocked (`allow_self_second_review=False`).
   - Separates `completion_outcome` (`REVIEW_COMPLETED_APPROVED`, `REVIEW_COMPLETED_WITH_WARNINGS`, `REVIEW_REJECTED`, `REVIEW_INCOMPLETE`, `REVIEW_BLOCKED`) from `release_eligibility` (`ELIGIBLE_FOR_RELEASE_GATE` vs `NOT_ELIGIBLE`). Approval never automatically implies customer delivery.
6. **RBAC, Tenant Isolation & Tamper-Evident Audit (`dex7_security_and_audit.py`):**
   - Server-verified `AuthenticatedReviewer` (`verified_by_auth_layer=True` enforced) + `IdentityProvider` protocol (no parallel auth server).
   - 4 roles (`REVIEWER`, `SENIOR_REVIEWER`, `REVIEW_SUPERVISOR`, `ADMINISTRATOR`) mapped to 14 granular `ReviewPermission`s. Cross-tenant IDOR access blocked for non-administrators.
   - Thread-safe, SHA-256 hash-chained `AppendOnlyAuditLog` with no update/delete methods, tenant-scoped queries, integrity verification (`verify_integrity()`), and transactional rollback on persistence failures.
7. **Concurrency, Idempotency & Recovery (`dex7_service.py`):**
   - `threading.RLock` + optimistic concurrency (`expected_version`) rejecting stale updates cleanly.
   - Idempotency keys on `submit_correction` and `submit_decision` preventing duplicate records on retries.
   - Pluggable `ReviewStateStore` hook invoked inside transactional commit; simulated disk failure verified to roll back both case state and audit log cleanly.

---

## 2. Files Created & Modified

### Created Source Modules (`src/workora_engine/services/document_extraction/`)
- `dex7_models.py`
- `dex7_security_and_audit.py`
- `dex7_corrections.py`
- `dex7_service.py`

### Modified Source Files
- `src/workora_engine/services/document_extraction/__init__.py` (exported DEX-7 public API).

### Created Tests
- `tests/unit/test_dex7_review_models_and_security.py`
- `tests/integration/test_dex7_review_workflow.py`

### Created / Updated Documentation (`docs/services/document-extraction/`)
- `DEX7_BASELINE_ASSESSMENT.md`
- `DEX7_IMPLEMENTATION_REPORT.md`
- `DEX7_LIFECYCLE_PERMISSIONS_AND_AUDIT.md`
- `DEX7_CORRECTIONS_REVALIDATION_AND_DEX8_CONTRACT.md`
- `DEX7_TEST_CATALOGUE.md`
- Updated `DEX0_IMPLEMENTATION_ROADMAP.md` (marked DEX-7 complete).

---

## 3. Defects Fixed During DEX-7 Verification

1. Removed dead ternary branch (`if False`) and simplified `get_case` permission selection in `dex7_service.py`.
2. Wired `second_review_amount_delta_threshold` into financial-total second-review trigger in `dex7_service.py`.
3. Included read-only masked `vendor_bank_details` in `_build_evidence_map` (keeping it out of `ALLOWED_HEADER_FIELDS`).
4. Fixed `mypy --strict` typing (`ev_ref: str | None`) in `dex7_service.py`.
5. Removed unused `Sequence` import and resolved `flake8` E501/E203 findings.

---

## 4. Security, Privacy & QA Verification

- **Grep audit:** `0` `assert`, `0` `eval(`, `0` `exec(` across `dex7_*.py`.
- **`bandit -r src -q`:** `0` High, `6` Medium (pre-existing E3 `B314`), `13` Low (identical to DEX-6 baseline — **0 new DEX-7 findings**), `0` `#nosec`, `42,875` LOC.
- **Original `Workora/` source docs:** All 6 SHA-256 checksums unchanged.
- **`pytest -q`:** `230 passed in 16.08s` (0 failures, 0 warnings; baseline before DEX-7 was `225 passed`).
- **`mypy --config-file pyproject.toml`:** `Success: no issues found in 118 source files` (`strict = true`).
- **`flake8 --max-line-length=100 src tests`:** `0` findings (exit 0).

---

## 5. Known Limitations & DEX-8 Readiness

- **Not production-ready:** Backend workflow validated strictly with in-memory stores and synthetic records in an offline sandbox; no persistent SQL/object database or real OIDC/SSO `IdentityProvider` is attached yet.
- **Line-item evidence entries:** `_build_evidence_map` exposes header fields plus read-only `vendor_bank_details`; per-line-item `SourceEvidenceView` lookup is referenced via `LineItemRecord.source_row_id` during corrections.
- **Revalidation scope:** `revalidate_after_corrections` reruns full DEX-6 validation over the derived record (fast and deterministic; single-record cost is modest, avoiding stale partial diffs). Duplicate peer records default to `()` during single-case revalidation unless passed explicitly.
- **Upstream DEX-3 offline blocker remains:** `tesseract`, `tessdata`, `pypdfium2`, and `Pillow` remain absent.
- **DEX-8 readiness:** Clean, thread-safe, idempotent `HumanReviewService`, immutable derived `CanonicalInvoiceRecord`, versioned `RevalidationLink`, and separate `release_eligibility` gate are ready for **DEX-8** (Batch Processing, Multi-Document Orchestration & Processing Recovery).
