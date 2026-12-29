# WORKORA-PRIVACY-008 — Mandatory Tenant Context & Legacy Caller Migration Report

**Report Type:** Sanitised mandatory tenant context & legacy caller migration report (`P1.6`)  
**Date:** 2026-12-28  
**Reference Documents:** `WORKORA-PRIVACY-001.md` through `WORKORA-PRIVACY-007.md`  
**External Network / AI Activity:** None (synthetic tenants and synthetic data only)  
**Dependencies Added:** None  
**Git Commit / Push:** None  
**Release-Gate Decision:** **`CONDITIONAL PASS — RESTRICTED SINGLE-TENANT TESTING`**

---

## 1. Executive Summary

Milestone `P1.6` eliminated all direct unscoped storage instantiations across production CLI and ingestion entry points. All **9** storage/artifact CLI commands (including ephemeral ingestion without a workspace argument) and **both** ingestion default fallback paths now require a verified tenant execution context and fail closed immediately when missing or conflicting, with zero default or anonymous tenants created. A strict fail-closed factory method was added for tenant-scoped artifact registry creation.

Repository-wide bypass auditing confirmed **zero** remaining direct unscoped local-storage constructions outside the internal tenant-rooted wrapper and **zero** default-tenant strings across the entire source tree. However, **9** internal service modules (delivery service, two document-extraction packaging/reliability modules, and six reporting services) still invoke artifact registry methods without explicit context parameters; migrating those requires a coordinated public-interface update across those modules. Accordingly, the honest release-gate decision is **`CONDITIONAL PASS — RESTRICTED SINGLE-TENANT TESTING`**.

---

## 2. P1.5 Baseline (Re-Verified)

- Prior baseline from `WORKORA-PRIVACY-007.md`: `366 passed, 0 failed, 0 skipped`, lint exit `0`, strict type check clean across `193` source files, static security scan `0 High / 0 Medium / 14 Low`.
- Remaining items entering `P1.6`: eight CLI direct storage sites, one CLI unscoped artifact registry site, two ingestion fallback sites, and default unscoped registry construction patterns.

---

## 3. Complete Call-Site Inventory

| Location / Group | Count | Prior Behaviour | `P1.6` Migration Status |
| --- | --- | --- | --- |
| CLI storage/artifact commands | **9** commands (`8` direct storage + `1` ingest + `1` registry) | Direct unscoped local storage and registry | **MIGRATED** — all require verified tenant context and execute strictly inside the tenant namespace; missing context denies with exit `1`. |
| Shared ingestion default fallbacks | **2** fallback paths (workspace + ephemeral temp root) | Silent unscoped local storage creation | **MIGRATED** — both require verified tenant context and reject conflicting context vs storage owner; zero unscoped directories created on denial. |
| Tenant-scoped storage wrapper | **1** internal call | Internal backend rooted strictly at tenant directory | **VERIFIED** — sole remaining local-storage constructor in production source. |
| Strict artifact registry factory | **1** new factory | Optional context mode on default constructor | **ADDED** — strict tenant-scoped factory enforces mandatory context on every call. |
| Internal artifact-registry callers | **9** modules (`1` delivery + `2` document extraction + `6` reporting) | Call registry methods without explicit context parameter | **DEFERRED (`P1.7`)** — documented honestly; requires coordinated interface propagation across internal module constructors and methods (no silent default tenant introduced). |
| Test suites using storage/CLI/ingestion | **10** migrated test files (`21` previously failing cases) | Omitted tenant context | **MIGRATED** — updated to pass explicit synthetic test-fixture contexts only (zero production bypasses added). |

---

## 4. Mandatory Tenant-Context Design

- Runtime enforcement requires a verified immutable tenant execution context carrying validated tenant identity, optional validated organisation identity, non-empty actor identity, and explicit verification flag.
- Missing, blank, whitespace-padded, unverified, traversal, separator, or null-byte contexts fail closed at runtime with opaque access-violation errors.
- Zero default, fallback, or anonymous tenant identifiers exist anywhere in the engine codebase.
- Context consistency between caller-supplied identity and storage backend ownership is validated before staging inputs.
- Persistent ownership ledger revalidates tenant and organisation bindings across restarts, retries, and checkpoint reads.

---

## 5. CLI Migration

- **Status:** **`VERIFIED`**
- Migrated all **9** storage/artifact commands (`ingest`, `consolidate`, `deduplicate`, `reconcile`, `assess-quality`, `run-pipeline`, `package-delivery`, `recover-scan`, and `cleanup-orphans`).
- When invoked without a verified tenant context, every command exits non-zero with a generic access-denied JSON error that omits workspace paths, customer identifiers, and secrets, and creates no workspace directory on disk.
- Ephemeral `ingest` (without a workspace argument) still requires a verified tenant context and stages strictly inside a temporary tenant-scoped directory cleaned up on exit.
- `package-delivery` isolates both file storage and the registry beneath the tenant's own directory root.

---

## 6. Ingestion Migration

- **Status:** **`VERIFIED`**
- Eliminated both unscoped fallback paths (explicit workspace and ephemeral temp directory).
- Missing tenant context without an explicit storage backend raises an access-violation error immediately before creating directories or reading input files.
- Conflicting tenant context passed alongside a tenant-scoped storage backend fails closed.
- Verified CSV, Excel, malformed, duplicate, oversized, zip-bomb, XXE, and spoofed-signature suites all pass under mandatory tenant context.

---

## 7. Artifact Registry Migration

- **Status:** **`PARTIALLY VERIFIED`**
- Added a strict tenant-scoped registry factory enforcing mandatory verified context across every operation and rejecting unverified contexts at open time.
- CLI `package-delivery` isolates its registry beneath the tenant's own root directory.
- **Why Partial:** Changing the default registry constructor globally to reject missing context would break **9** existing internal service modules (`delivery`, `document extraction`, and `reporting`) that invoke registry methods without passing context parameters. Per milestone rules against uncontrolled interface redesign, those 9 modules remain queued for coordinated context propagation in `P1.7`.

---

## 8. Three-Engine Context Propagation

- **Data Processing & Consolidation:** **`PARTIALLY VERIFIED`** — CLI ingestion, consolidation, deduplication, reconciliation, quality assessment, and pipeline commands run strictly inside tenant-rooted storage and metadata directories; internal delivery service still relies on caller-isolated registry roots pending `P1.7`.
- **PDF & Invoice Extraction:** **`PARTIALLY VERIFIED`** — Tenant-rooted execution verified end-to-end and review layer enforces verified principal and tenant/role guards; packaging and reliability modules still invoke registry methods without context parameters pending `P1.7`.
- **Reports & Business Intelligence:** **`PARTIALLY VERIFIED`** — Tenant-rooted execution verified end-to-end; six reporting modules still call registry methods without explicit context parameters pending `P1.7`.
- **Retry & Checkpoint Recovery:** **`VERIFIED`** — Restarted ownership ledger revalidates tenant and organisation binding; foreign-tenant checkpoint access fails closed.

---

## 9. Legacy Compatibility Handling

- Zero silent fallback to unscoped local storage remains in production CLI or ingestion code.
- Legacy unscoped artifact and package records remain untouched and invisible to tenant-scoped queries; operator-only quarantine inspection lists IDs without auto-assigning a default tenant.
- Safe migration of historical unscoped data still requires an external verified ownership mapping and explicit approval.

---

## 10. Repository-Wide Bypass Audit

| Category | Live Search Result | Classification |
| --- | --- | --- |
| Direct unscoped local-storage construction in production source | **0** callers outside internal tenant wrapper | **Secure / Migrated** |
| Internal local-storage construction inside tenant wrapper | **1** (strictly rooted at tenant directory) | **Secure internal implementation** |
| Default/anonymous/fallback tenant definitions in production source | **0** occurrences | **Clean** |
| CLI storage/artifact registry construction | **1** (isolated inside tenant root directory) | **Partially Verified** (root-isolated; context parameter pending `P1.7`) |
| Internal artifact-registry method callers omitting context | **9** modules (`delivery`, `document extraction`, `reporting`) | **Production execution path pending `P1.7` interface migration** |
| Unscoped storage/registry constructors inside automated tests | Test-only fixtures (synthetic data) | **Secure test fixtures** |

---

## 11. Adversarial Test Results

Dedicated `P1.6` integration suite verified mandatory-context enforcement:

| Test Group | Classification | Result |
| --- | --- | --- |
| Missing/conflicting context on ingestion (ephemeral + workspace) | **VERIFIED** | Fails closed; zero unscoped directories created. |
| All 9 storage/artifact CLI commands without tenant context | **VERIFIED** | All 9 exit `1` with opaque access-violation JSON error; zero path leakage; zero workspace created. |
| Strict artifact registry factory & legacy quarantine | **VERIFIED** | Unverified context rejected; unscoped calls fail closed; legacy record hidden; concurrent registrations isolated. |
| Restart, retry, and org-mismatch ownership revalidation | **VERIFIED** | Reloaded ownership ledger preserved binding; mismatched org and foreign tenant denied checkpoint access. |

---

## 12. Full Regression & Static Check Results

| Check | `P1.5` Baseline | `P1.6` Final Result | Notes |
| --- | --- | --- | --- |
| Full automated test suite | `366 passed, 0 failed, 0 skipped` | **`370 passed, 0 failed, 0 skipped`** (`30.33s`) | `+4` new `P1.6` test functions covering all required scenarios; zero weakened or skipped tests. |
| Style / lint check (modified CLI, ingestion, registry, and `P1.6` test files) | Exit `0` | **Exit `0`** (`0` findings) | Verified at configured line-length limit. |
| Strict static type check | `193` source files, `0` issues | **`193` source files, `0` issues** | Exit `0`. |
| Static security scan | `0 High, 0 Medium, 14 Low` | **`0 High, 0 Medium, 14 Low`** | Unchanged; zero new findings; zero inline suppressions. |

---

## 13. Remaining Limitations

1. **Pending `P1.7` Internal Registry Context Propagation:** The 9 internal service modules (`delivery/service.py`, `dex9_packager.py`, `dex10_reliability.py`, and 6 reporting services) still invoke artifact registry methods without explicit context parameters, so the default constructor cannot yet switch globally to mandatory context mode without breaking those modules.
2. **Shell CLI Context Wiring:** Programmatic host callers pass verified context into the CLI entry point; shell-invoked CLI executions without a trusted host context source fail closed by design.
3. **Prior Open Platform Items:** Legacy data migration mapping, local-only audit anchoring, in-process daemon worker threads (no subprocess hard kill), incomplete regex PII detection, lack of cryptographic caller RBAC, malware scanning, managed-key encryption at rest, CI dependency vulnerability scanning, live-provider contract testing, and legal/compliance review remain outstanding.

---

## 14. Release-Gate Decision

**Decision: `B. CONDITIONAL PASS — RESTRICTED SINGLE-TENANT TESTING`**

**Rationale:** Zero direct unscoped local-storage constructions remain outside the internal tenant wrapper, all 9 CLI storage/artifact commands and both ingestion fallbacks fail closed without a verified tenant context, zero default/anonymous tenants exist, and all **370** automated tests pass with `0 High / 0 Medium` static security findings. Because **9** internal service modules still call artifact registry methods without explicit context parameters (preventing flipping the default registry constructor globally to mandatory mode without a coordinated interface update), **`A. PASS`** is honestly deferred until `P1.7` completes that final propagation.

*(Not production security certification or regulatory compliance. Stopped after creating and verifying `WORKORA-PRIVACY-008.md`; no commit/push performed and `P1.7` not started.)*
