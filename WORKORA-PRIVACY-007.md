# WORKORA-PRIVACY-007 — Tenant-Scoped Storage, Artifact Isolation & Data Ownership Report

**Report Type:** Sanitised tenant storage isolation & artifact ownership implementation report (`P1.5`)  
**Date:** 2026-12-28  
**Reference Documents:** `WORKORA-PRIVACY-001.md` through `WORKORA-PRIVACY-006.md`  
**External Network / AI Activity:** None (synthetic tenants and synthetic data only)  
**Dependencies Added:** None  
**Git Commit / Push:** None  
**Release-Gate Decision:** **`CONDITIONAL PASS — RESTRICTED SINGLE-TENANT TESTING`**

---

## 1. Executive Summary

Milestone `P1.5` implemented a tenant-scoped storage wrapper, a verified tenant execution context, a persistent tenant-job ownership ledger, and tenant ownership enforcement across the central artifact and delivery-package registry to remediate `P14-003`. It also resolved `P14-004` by forwarding organisation and job context from the schema mapping service to the central privacy gateway, and clarified `P14-005` engine mode-helper contracts so passive defaults cannot be mistaken for active enforcement.

All 17 required cross-tenant adversarial scenarios passed against real storage, artifact registry, and three-engine execution paths (`366 passed, 0 failed, 0 skipped`, lint exit `0`, strict type check clean across `193` source files, static security scan `0 High / 0 Medium / 14 Low`). Because existing CLI and default service entry points still retain backwards-compatible unscoped instantiation paths until a caller-migration milestone enforces mandatory tenant contexts everywhere, the honest release-gate decision is **`CONDITIONAL PASS — RESTRICTED SINGLE-TENANT TESTING`**.

---

## 2. P1.4 Baseline (Re-Verified)

- Prior baseline from `WORKORA-PRIVACY-006.md`: `358 passed, 0 failed, 0 skipped`, lint exit `0`, strict type check clean across `191` source files, static security scan `0 High / 0 Medium / 14 Low`.
- Open findings entering `P1.5`: `P14-003` (shared local storage and artifact registry lacked tenant partitioning), `P14-004` (schema mapping service omitted job identifier to gateway), and `P14-005` (engine-level passive privacy-mode helpers).

---

## 3. Existing Storage Architecture Assessment

Inspection of all storage and artifact call sites identified:
- **176** references to storage and artifact operations across the three engines, shared ingestion, delivery, CLI, and operations modules.
- **CLI & Default Ingestion:** `LocalStorageBackend` is instantiated directly at **8** CLI call sites and **2** ingestion fallback sites without a verified tenant context.
- **Core Isolation Gap (`P14-003`):** Legacy keys were shaped around job, execution, and file identifiers only, allowing collisions if two tenants ever shared one storage root and reused identifiers. Artifact and package records carried no tenant ownership field or query filter.
- **Existing Strengths Preserved:** Atomic owner-only file writes, restricted directory modes, path traversal guards, symlink root refusal, and separate tenant-isolated stores for privacy policies, consents, audits, mapping profiles, and document review.

---

## 4. Tenant-Aware Storage Design

Implemented two focused, zero-new-dependency modules inside the storage layer:
- **Trusted Context & Ownership Ledger:**
  - Verified immutable tenant execution context validating tenant identifier, optional organisation identifier, non-empty actor identifier, and explicit server-verified flag. Missing, blank, whitespace-padded, unverified, traversal, separator, or null-byte identifiers fail closed with an access-violation security error.
  - Persistent thread-safe atomic job-ownership ledger binding tenant and job pairs alongside optional organisation identifiers. Conflicting organisation bindings and corrupted ledger files fail closed without deleting the corrupted file.
- **Tenant-Scoped Storage Wrapper:**
  - Namespaces every object strictly beneath a per-tenant root prefix before job, execution, stage, and file segments.
  - Enforces verified ownership and path safety on every input save/stream/retrieve, intermediate save/retrieve, output publish/retrieve, explicit replacement, single-object deletion, temporary execution cleanup, existence check, and reference generation.
  - Rejects foreign-tenant keys **and** legacy unscoped keys identically with an opaque access-denied error that never discloses another tenant's identifier, path, or contents.
  - Provides an isolated tenant-rooted backend view so all three existing deterministic engines execute completely isolated per tenant without altering 176 internal engine signatures.

---

## 5. Artifact Registry Ownership Enforcement

Updated artifact and package records and the central registry:
- Added explicit optional `tenant_id` ownership metadata to both artifact and package records while preserving deserialisation of legacy unscoped files for safe quarantine.
- Added strict fail-closed `require_tenant_context` enforcement mode so unscoped registry calls are rejected outright when enabled.
- Verified tenant ownership and tenant-scoped storage-key prefixes across registration, duplicate-ID conflict detection (opaque denial for cross-tenant collisions), retrieval, listing, replacement/superseding, deletion, package publication, version numbering, and customer-safe download preparation.
- Added customer-safe artifact projection omitting internal storage keys and paths from external-facing metadata.
- Legacy unscoped records (`tenant_id` absent) are never assigned a default tenant and never returned to any tenant query; they are exposed only through operator-facing quarantine ID inspection helpers.

---

## 6. Trusted Identity Validation

- Contexts lacking explicit verification flags fail closed immediately at construction and on every scoped call.
- Tenant identifiers reject empty strings, whitespace padding, path traversal segments, slashes, backslashes, and null bytes.
- Organisation-to-tenant consistency is checked on job-ownership binding and remains enforced inside the central privacy policy engine.
- Conflicting ownership information fails closed across both the ownership ledger and artifact registry.

---

## 7. Temporary-File Isolation

- Temporary execution directories live strictly inside each tenant's own namespace before job and execution identifiers.
- Concurrent writes by two tenants reusing identical job, execution, and file identifiers stay completely separate.
- One tenant's temporary cleanup removes strictly its own files and leaves the other tenant's resources intact.
- All three engines executed cleanly against isolated tenant-rooted storage backends with zero cross-tenant metadata directory creation.

---

## 8. Legacy-Record Handling and Migration Strategy

- **No Silent Assignment:** Legacy storage keys and unscoped artifact/package records are never assigned to a default or arbitrary tenant.
- **No Automatic Exposure:** Tenant-scoped storage reads deny legacy unscoped keys; tenant-scoped artifact queries exclude records lacking tenant ownership.
- **Non-Destructive Quarantine:** Existing records stay untouched on disk. Operator-only inspection methods list quarantined legacy artifact and package IDs pending explicit ownership verification.
- **Migration Limitation:** Automated migration cannot proceed safely without an authoritative external mapping from each legacy job/artifact ID to its verified owning tenant. Formal operator approval and ownership records are required before any migration runs.

---

## 9. `P14-004` and `P14-005` Assessment

- **`P14-004` — FIXED AND VERIFIED:** Added optional organisation and job identifiers to the schema mapping request entry point and forwarded them to the central privacy gateway. Verified via automated test that a strict job-level private policy now blocks AI execution for that job while permitting a separate job under the same opt-in organisation.
- **`P14-005` — CLARIFIED (LOW, DEFERRED):** Updated documentation on the document-extraction and reporting mode helpers to state explicitly that they resolve mode metadata only and do **not** replace mandatory central gateway enforcement if future AI-capable steps are added. No unnecessary AI logic was introduced.

---

## 10. Adversarial Test Results

Dedicated `P1.5` integration suite verified **all 17 required scenarios** plus `P14-004`:

| Scenario Group | Classification | Verified Outcome |
| --- | --- | --- |
| Cross-tenant read / overwrite / delete (`1`–`3`) | **VERIFIED** | All denied with opaque access-violation error; zero path or data leakage. |
| Artifact retrieve / list / register / replace / delete / download (`4`–`6`) | **VERIFIED** | All cross-tenant operations denied; duplicate foreign ID denied opaquely; download metadata omits internal storage key. |
| Forged / missing / invalid tenant context (`7`–`8`) | **VERIFIED** | Unverified, blank, whitespace-padded, traversal, and separator tenant contexts all rejected. |
| Shared job ID & identical filenames across tenants (`9`–`10`) | **VERIFIED** | Separate keys and contents preserved for both tenants across input and output paths. |
| Concurrent writes & concurrent cleanup (`11`–`12`) | **VERIFIED** | Barrier-synchronised multi-tenant writes stayed isolated; Tenant A cleanup left Tenant B files intact. |
| Symlink & path traversal (`13`) | **VERIFIED** | Symlinked root and traversal keys rejected. |
| Legacy unscoped records (`14`) | **VERIFIED** | Legacy storage key denied; legacy artifact quarantined and hidden from tenant queries. |
| Ownership ledger corruption & org conflict (`15`–`16`) | **VERIFIED** | Conflicting organisation binding rejected; corrupted ledger preserved untouched and failed closed. |
| Three-engine isolated execution (`17`) | **VERIFIED** | Data Processing, PDF & Invoice Extraction, and Reports & BI each ran strictly inside isolated tenant namespaces. |
| `P14-004` job-context forwarding | **VERIFIED** | Strict job-level private policy blocked AI through the mapping service wrapper. |

---

## 11. Security Findings and Remediation

| ID | Severity | Status | Notes |
| --- | --- | --- | --- |
| `P14-003` (shared storage & registry boundary) | **HIGH** | **FIXED AT SHARED BOUNDARY / CALLER MIGRATION PENDING** | `TenantScopedStorageBackend`, `TenantExecutionContext`, `TenantJobOwnershipStore`, and strict `ArtifactRegistry` enforce tenant ownership. Backwards-compatible default CLI/service entry points still require migration to mandatory tenant context before shared multi-tenant production hosting. |
| `P14-004` | **LOW** | **FIXED AND VERIFIED** | Mapping service forwards optional organisation and job identifiers to the central gateway. |
| `P14-005` | **LOW** | **OPEN — DOCUMENTED** | Engine mode helpers explicitly marked passive metadata resolvers; must become mandatory gates if AI is added to those engines. |

---

## 12. Full Regression & Static Check Results

| Check | `P1.4` Baseline | `P1.5` Result | Notes |
| --- | --- | --- | --- |
| Full automated test suite | `358 passed, 0 failed, 0 skipped` | **`366 passed, 0 failed, 0 skipped`** (`19.68s`) | `+8` new `P1.5` tests (zero weakened or skipped tests). Updated one `P1.4` assertion that previously asserted the missing `tenant_id` attribute. |
| Dedicated `P1.5` suite (post formatting cleanup) | N/A | **`8 passed, 0 failed, 0 skipped`** (`1.06s`) | Clean re-run after minor line-wrapping edit. |
| Style / lint check (all 8 created/modified files) | Exit `0` | **Exit `0`** (`0` findings) | Verified at configured line-length limit. |
| Strict static type check | `191` source files, `0` issues | **`193` source files, `0` issues** | Exit `0` (`+2` new strictly typed storage modules). |
| Static security scan | `0 High, 0 Medium, 14 Low` | **`0 High, 0 Medium, 14 Low`** | Unchanged; zero new findings; zero inline suppressions. |

---

## 13. Remaining Risks

1. **Unmigrated Direct Callers:** CLI commands and default ingestion/registry constructors still allow unscoped `LocalStorageBackend` / default `ArtifactRegistry` usage for single-tenant backwards compatibility; shared multi-tenant deployments must migrate callers to mandatory verified tenant contexts.
2. **Legacy Data Ownership Mapping:** Existing unscoped records remain quarantined until verified ownership metadata is supplied and approved.
3. **Prior Open Platform Limitations:** Local-only audit anchoring (no external tamper prevention), in-process daemon worker threads (no subprocess hard kill), incomplete regex PII detection, lack of cryptographic caller RBAC, malware scanning, managed-key encryption at rest, CI dependency vulnerability scanning, live-provider testing, and legal/compliance review remain outstanding.

---

## 14. Release-Gate Recommendation

**Decision: `B. CONDITIONAL PASS — RESTRICTED SINGLE-TENANT TESTING`**

**Rationale:** The tenant-scoped storage wrapper, verified context contract, ownership ledger, and strict artifact-registry ownership controls pass all 17 adversarial cross-tenant isolation tests across all three engines with zero regressions and zero High/Medium static findings. However, because existing CLI and default service constructors still retain unscoped backwards-compatible defaults (pending caller migration) and legacy data migration requires external ownership approval, shared multi-tenant hosting must wait until mandatory tenant context propagation replaces all default unscoped paths.

*(Not production security certification or regulatory compliance. Stopped after creating and verifying `WORKORA-PRIVACY-007.md`; no commit/push performed and no follow-on milestone started.)*
