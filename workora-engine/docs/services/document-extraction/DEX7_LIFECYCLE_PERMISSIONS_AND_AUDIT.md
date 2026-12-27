# DEX-7 — Case Lifecycle, Queue Architecture, Permission Matrix & Audit Taxonomy

---

## 1. Review Case Lifecycle (`ReviewCaseStatus`)

| From | Allowed Transitions |
|---|---|
| `OPEN` | `QUEUED`, `ASSIGNED`, `CANCELLED` |
| `QUEUED` | `ASSIGNED`, `CANCELLED` |
| `ASSIGNED` | `ASSIGNED` (reassignment), `IN_PROGRESS`, `QUEUED`, `CANCELLED` |
| `IN_PROGRESS` | `ASSIGNED`, `PENDING_SECOND_REVIEW`, `APPROVED`, `REJECTED`, `RETURNED_FOR_CORRECTION`, `CANCELLED` |
| `PENDING_SECOND_REVIEW` | `ASSIGNED`, `APPROVED`, `REJECTED`, `RETURNED_FOR_CORRECTION` |
| `RETURNED_FOR_CORRECTION` | `ASSIGNED`, `IN_PROGRESS`, `CANCELLED` |
| `APPROVED` | `CLOSED`, `IN_PROGRESS` (reopen) |
| `REJECTED` | `CLOSED`, `IN_PROGRESS` (reopen) |
| `CANCELLED` | `CLOSED` |
| `CLOSED` | `IN_PROGRESS` (reopen) |

Illegal transitions raise `ProcessingError(ErrorCode.INVALID_STATE_TRANSITION)`.

---

## 2. Review Queue Architecture (`list_queue`)

- Filters: `status`, `document_type`, `min_priority`, `assigned_reviewer`, `unassigned_only`, `overdue_only`, `pending_second_review_only`.
- Tenant isolation: non-`ADMINISTRATOR` roles see only their `tenant_id`; `REVIEWER` sees only cases where `assigned_reviewer == actor.actor_id`.
- Anti-starvation sort: `effective_priority = case.priority + age_hours * aging_boost_per_hour` (default `0.5`/hour), tie-broken deterministically by `review_case_id`.
- Pagination: `offset >= 0`, `1 <= limit <= max_queue_page_size` (default `200`, max `1000`).

---

## 3. Role & Permission Matrix (`ROLE_PERMISSIONS`)

| Permission | `REVIEWER` | `SENIOR_REVIEWER` | `REVIEW_SUPERVISOR` | `ADMINISTRATOR` |
|---|:-:|:-:|:-:|:-:|
| `VIEW_ASSIGNED` | Yes (own only) | Yes | Yes | Yes |
| `VIEW_ALL` | No | Yes | Yes | Yes |
| `INSPECT_EVIDENCE` | Yes (own only) | Yes | Yes | Yes |
| `SUBMIT_CORRECTION` | Yes (own only) | Yes | Yes | Yes |
| `RESOLVE_EXCEPTION` | Yes (own only) | Yes | Yes | Yes |
| `WAIVE_NON_CRITICAL` | Yes (own only) | Yes | Yes | Yes |
| `WAIVE_CRITICAL` | No | No | Yes | Yes |
| `SUBMIT_DECISION` | Yes (own only) | Yes | Yes | Yes |
| `SECOND_REVIEW` | No | Yes (non-self) | Yes (non-self) | Yes (non-self) |
| `ASSIGN_CASE` | No | No | Yes | Yes |
| `CHANGE_PRIORITY` | No | No | Yes | Yes |
| `REOPEN_CASE` | No | No | Yes | Yes |
| `VIEW_AUDIT` | No | No | Yes (tenant) | Yes (all) |
| `MANAGE_CONFIG` | No | No | No | Yes |

Host authentication integrates via `IdentityProvider.resolve_reviewer(auth_token) -> AuthenticatedReviewer`. Any unverified principal (`verified_by_auth_layer=False`) or cross-tenant access attempt raises `SecurityError(ErrorCode.ACCESS_VIOLATION)`.

---

## 4. Approval & Second-Review Rules

- **Blocked approval conditions:** pending correction revalidation (`pending_revalidation=True`) or any unresolved `CRITICAL` exception (`status` not in `{RESOLVED, WAIVED, REJECTED}`).
- **Second-review triggers** (configurable in `ReviewConfig`):
  - Modification to `HIGH_RISK_VENDOR_FIELDS` (`vendor_name`, `vendor_legal_name`, `vendor_tax_id`, `bank_account_number`, `bank_identifier`).
  - Modification to `HIGH_RISK_TOTAL_FIELDS` (`total_amount`, `subtotal`, `tax_amount`) where `abs(new - prev) >= second_review_amount_delta_threshold` (or `prev is None`).
  - Waiver of a `CRITICAL` exception.
- **Separation of duties:** `allow_self_second_review=False` by default — the second reviewer's `actor_id` cannot match the preceding decision's `actor_id`.
- **Separate release gate:** `completion_outcome` (`REVIEW_COMPLETED_APPROVED`, `REVIEW_COMPLETED_WITH_WARNINGS`, `REVIEW_REJECTED`, `REVIEW_INCOMPLETE`, `REVIEW_BLOCKED`) is distinct from `release_eligibility` (`ELIGIBLE_FOR_RELEASE_GATE` vs `NOT_ELIGIBLE`). Customer delivery requires a separate downstream step.

---

## 5. Append-Only Audit Event Taxonomy (`AuditAction`)

Events: `CASE_CREATED`, `CASE_QUEUED`, `CASE_ASSIGNED`, `CASE_REASSIGNED`, `CASE_OPENED`, `CASE_PRIORITY_CHANGED`, `FIELD_CONFIRMED`, `FIELD_REVIEWED`, `VALUE_CORRECTED`, `EXCEPTION_ACKNOWLEDGED`, `EXCEPTION_RESOLVED`, `EXCEPTION_WAIVED`, `EXCEPTION_REJECTED`, `EXCEPTION_REOPENED`, `REVIEW_APPROVED`, `REVIEW_REJECTED`, `SECOND_REVIEW_REQUESTED`, `RETURNED_FOR_CORRECTION`, `REVALIDATION_COMPLETED`, `CASE_REOPENED`, `CASE_CLOSED`.

Every record links `prev_hash` -> SHA-256 `entry_hash` over canonical JSON (`verify_integrity()` detects any mutation). No update or delete methods are exposed. Only internal `checkpoint_index()` / `rollback_to()` exist for atomic rollback on persistence failure.
