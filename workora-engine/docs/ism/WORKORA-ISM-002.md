# WORKORA-ISM-002 — Mapping Decision & Approval Specification

## 1. Decision Statuses (`IsmDecisionStatus`)
- `AUTO_APPROVED` — Unambiguous match permitted by `IsmApprovalPolicy` (exact, normalised, configured alias, or compatible approved profile).
- `REVIEW_REQUIRED` — Requires explicit customer or operator confirmation (synonyms, AI recommendations, protected conflicts, duplicate claims, financial/customer-specific fields under strict policy).
- `UNMAPPED` — No compatible canonical field matched (preserved separately in E5).
- `INCOMPATIBLE` — Source inferred data type conflicts with canonical `expected_type`.
- `CUSTOMER_APPROVED` — Explicitly approved or corrected by a customer actor via workbook import or `record_decision()`.
- `OPERATOR_APPROVED` — Explicitly approved or corrected by a Workora operator via `record_decision()`.
- `REJECTED` — Explicitly rejected (retained unmapped; never silently dropped).

Only `AUTO_APPROVED`, `CUSTOMER_APPROVED`, and `OPERATOR_APPROVED` (`APPROVED_DECISION_STATUSES`) may enter E5 consolidation.

## 2. Deterministic Matching Precedence
1. Compatible previously `APPROVED` reusable `MappingProfile` (when drift is `NO_CHANGE` or `MINOR_CHANGE`).
2. `EXACT` canonical name match.
3. `NORMALISED` canonical name match.
4. `CONFIGURED_ALIAS` match.
5. `TOKEN_SIMILARITY` / synonym candidate match (always `REVIEW_REQUIRED` unless `allow_auto_approve_synonyms=True`).
6. Optional `SEMANTIC_SIMILARITY` from `AiMappingProvider` (only fills unmatched columns, never overrides strong deterministic matches, **always `REVIEW_REQUIRED`**).

## 3. Protected Semantic Concept Guards
Opposing concepts are blocked from silent equivalence (`check_ism_protected_conflict`):
- `gross` vs `net`
- `invoice` / `inv` / `billing` / `bill` vs `order` / `po`
- `customer` / `cust` / `client` vs `account` / `acct` / `iban`
- `taxable` / `subtotal` vs `total` / `grand`
- `debit` / `dr` vs `credit` / `cr`
- `tax` / `vat` / `gst` vs `subtotal` / `net` / `gross` / `total`
- `invoice` vs `payment` / `paid` / `settlement` / `due`
- `id` / `identifier` / `code` / `number` vs `name` / `holder` / `title` / `label`
- `quantity` / `qty` / `units` vs `price` / `rate` / `cost` / `amount` / `value` / `total`

## 4. AI Governance Rules
- `allow_auto_approve_ai=False` default — AI recommendations never silently approve mappings.
- Strict schema validation (`validate_ai_response`) rejects unknown source columns, hallucinated canonical fields, out-of-range scores, duplicate source columns, and invalid types.
- Provider timeouts or exceptions gracefully fall back to deterministic processing (`UNAVAILABLE_FALLBACK` / `INVALID_RESPONSE_FALLBACK`).

## 5. Audit Trail
Every initial system decision, workbook import decision, and operator/customer action appends an immutable `MappingAuditEvent` recording `audit_id`, `mapping_id`, `timestamp`, `actor_kind`, `actor_ref`, `previous_field`, `new_field`, `previous_status`, `new_status`, `mapping_version`, and `reason`.
