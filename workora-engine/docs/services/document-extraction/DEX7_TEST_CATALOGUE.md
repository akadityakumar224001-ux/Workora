# DEX-7 — Test Catalogue

**Environment:** Python `3.14.2`, Linux offline sandbox, zero external runtime dependencies (`dependencies = []`).

---

## 1. Unit Tests — `tests/unit/test_dex7_review_models_and_security.py`

| Test Function | Scenarios Verified |
|---|---|
| `test_rbac_tenant_isolation_and_unverified_identity_rejected` | Rejects `verified_by_auth_layer=False` and empty `actor_id`; blocks cross-tenant IDOR (`REVIEWER` and `REVIEW_SUPERVISOR`); blocks unassigned case edit, critical waiver, and reassignment for `REVIEWER`; allows `ADMINISTRATOR` cross-tenant audit read. |
| `test_audit_log_hash_chain_integrity_and_tamper_detection` | SHA-256 chain verifies intact; tenant-scoped queries return isolated slices; `checkpoint_index`/`rollback_to` leaves chain valid; simulated field mutation breaks `verify_integrity()`. |
| `test_correction_validation_and_immutable_derived_record` | Rejects `__class__`, `"not-a-number"`, `"NaN"`, `"03/04/2026"`, `"ZZZ"`, and `"Bad\x00Name"`; verifies derived record applies `Decimal("120.00")` while original stays `Decimal("199.00")` and `raw_value` remains `"199.00"`. |

## 2. Integration, Security & Concurrency Tests — `tests/integration/test_dex7_review_workflow.py`

| Test Function | Scenarios Verified |
|---|---|
| `test_full_correction_revalidation_second_review_and_release_gate` | End-to-end flow: case creation & duplicate active case prevention, cross-tenant denial on case & audit, queue filtering/assignment/priority/open, masked `vendor_bank_details` evidence inspection, approval blocked by unresolved `CRITICAL`, idempotent `total_amount` correction (triggers second review), approval blocked while `pending_revalidation`, DEX-6 revalidation clears mismatch (`PASS`, 2 validation runs kept, original untouched), first approval routes to `PENDING_SECOND_REVIEW`, self second-review rejected, independent `SENIOR_REVIEWER` approves (`ELIGIBLE_FOR_RELEASE_GATE`), supervisor closes case, full hash-chained audit integrity verified (`>= 9` events). |
| `test_exception_waiver_reopen_optimistic_concurrency_and_rollback` | Simulated disk write failure (`_FailingOnceStore`) rolls back audit log cleanly; retry succeeds; `CRITICAL` waiver denied to `REVIEWER`, allowed to `REVIEW_SUPERVISOR` (enables second review); exception reopen denied to `REVIEWER`, allowed to `REVIEW_SUPERVISOR` (2 history entries); 2-thread concurrent update with same `expected_version` yields exactly `["ok", "stale"]` and preserves audit integrity. |

---

## 3. Reproducible Commands

```bash
cd /workspaces/Workora/workora-engine
pytest -q && mypy --config-file pyproject.toml && flake8 --max-line-length=100 src tests
bandit -r src -q
```
