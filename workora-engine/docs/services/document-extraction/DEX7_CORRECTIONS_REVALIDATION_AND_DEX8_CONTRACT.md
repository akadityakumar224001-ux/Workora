# DEX-7 — Corrections, Revalidation, Concurrency & DEX-8 Contract

---

## 1. Controlled Correction Model (`FieldCorrectionRecord`)

Original DEX-5 `CanonicalInvoiceRecord` objects are frozen and **never mutated**. Every edit creates a separate immutable `FieldCorrectionRecord` storing:
- `correction_id` (deterministic `cor_<sha256[:24]>` from `(case_id, idempotency_key, target_ref)`), `review_case_id`, `document_id`, `target_ref`.
- `original_extracted_value`, `previous_normalised_value`, `corrected_value`, `corrected_normalised_value`.
- `reviewer_id`, `recorded_at`, `reason`, `source_evidence_ref`, `correction_type`, `schema_version`, `idempotency_key`, `is_sensitive`.

Supported `CorrectionType` values: `VALUE_CORRECTION`, `NORMALISATION_CORRECTION`, `FIELD_MARKED_MISSING`, `FIELD_MARKED_NOT_APPLICABLE`, `EXTRACTION_REJECTION`, `LINE_ITEM_CORRECTION` (`<line_item_id>:<field_name>`).

Validation enforces strict allow-lists (`ALLOWED_HEADER_FIELDS`, `ALLOWED_LINE_FIELDS`), rejects control characters, caps strings at 500 chars, requires ISO `YYYY-MM-DD` for dates, finite `Decimal` for numeric fields, and membership in `supported_currencies` for currency fields.

---

## 2. Exception Resolution Workflow

Reuses `ExceptionStatus` and `ALLOWED_EXCEPTION_TRANSITIONS` from `workora_engine.exceptions.models`:
- Non-empty `reason` is mandatory for every transition.
- `ACKNOWLEDGED` never satisfies `RESOLVED`.
- `RESOLVED` linked to a correction is blocked while `pending_revalidation=True`.
- `WAIVED` on `CRITICAL` requires `WAIVE_CRITICAL` (`REVIEW_SUPERVISOR` / `ADMINISTRATOR`) and enables `second_review_required`.
- Reopening (`RESOLVED`/`WAIVED`/`REJECTED` -> `OPEN`) requires `REOPEN_CASE` (`REVIEW_SUPERVISOR` / `ADMINISTRATOR`) and appends full history.

---

## 3. Revalidation Behaviour (`revalidate_after_corrections`)

1. Builds a **new** immutable `CanonicalInvoiceRecord` via `dataclasses.replace(...)` preserving original `raw_value` and `source_*` provenance.
2. Runs DEX-6 `validate_invoice_record(...)` cleanly without mutating previous `DocumentValidationReport`s.
3. Appends a `RevalidationLink` recording `validation_run_id`, `previous_validation_run_id`, `included_correction_ids`, `resolved_exception_ids`, `new_exception_ids`, and `unchanged_exception_ids`.
4. Automatically transitions newly cleared exceptions (excluding already `RESOLVED`/`WAIVED` entries) to `RESOLVED` with audit trail entries and clears `pending_revalidation`.

---

## 4. Concurrency, Idempotency & Transactional Rollback

- **Thread safety:** `threading.RLock` serialises all `HumanReviewService` state transitions and `AppendOnlyAuditLog` appends.
- **Optimistic concurrency:** Mutating methods accept `expected_version`; mismatches raise `ProcessingError(ErrorCode.INVALID_STATE_TRANSITION)`.
- **Idempotency:** `submit_correction` and `submit_decision` cache `(case_id, "<op>:<idempotency_key>")` so retries return the original result without creating duplicate records or audit events.
- **Transactional commit:** `_commit_locked()` invokes `ReviewStateStore.save_case(new_case)` before updating in-memory state; any exception rolls back `AppendOnlyAuditLog` to the pre-operation checkpoint and restores the prior case snapshot.

---

## 5. DEX-8 Integration Contract

DEX-8 (Batch Processing, Multi-Document Orchestration & Processing Recovery) integrates via:
- `HumanReviewService.create_case_from_validation(original_record, dex6_report, actor=..., job_id=..., execution_id=...)`
- `get_case(case_id, actor=...)` -> check `status`, `completion_outcome`, and `release_eligibility` (`ELIGIBLE_FOR_RELEASE_GATE` vs `NOT_ELIGIBLE`).
- `get_derived_record(...)` and `get_validation_history(...)` for downstream approved outputs while preserving `get_original_record(...)` intact.
- `audit_log.verify_integrity()` and `get_audit_history(...)` for execution auditability.
