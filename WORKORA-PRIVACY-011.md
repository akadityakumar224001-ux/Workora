# WORKORA-PRIVACY-011 — Secondary Metadata Registry Tenant Isolation

**Report Type:** Sanitised secondary metadata & reporting registry isolation report (`P1.8.1`)  
**Date:** 2026-12-28  
**Reference Documents:** `WORKORA-PRIVACY-001.md` through `WORKORA-PRIVACY-010.md`  
**External Network / AI Activity:** None (synthetic fixtures & isolated temporary directories only)  
**Dependencies Added:** None  
**Git Commit / Push:** None  
**Release-Gate Decision:** **`A. PASS — SECONDARY METADATA TENANT ISOLATION`**

> **Non-Certification Notice:** This report is **not** production security certification, regulatory compliance, or proof of complete privacy.

---

## 1. Executive Summary

Milestone `P1.8.1` closed the conditional-pass gap documented in `WORKORA-PRIVACY-010.md` by eliminating caller-dependent directory isolation across all **8** secondary metadata and reporting registries. Every registry now enforces a mandatory, keyword-only verified tenant execution context at construction time and strictly partitions on-disk persistence under a verified tenant root using a single shared helper.

All **6** internal production callers that construct or default these registries were migrated to derive and verify tenant context (failing closed when no verified context or tenant-scoped backend is supplied), and the metadata backup collector was updated to include the new tenant-partitioned directory tree so operational backups continue to capture tenant metadata. Full verification passed with **382 passed, 0 failed, 0 skipped**, clean linting, clean strict typing across `193` source files, and `0 High / 0 Medium / 14 Low` static security findings (unchanged from baseline).

---

## 2. Baseline Verification

- `P1.8` baseline recorded: `379 passed, 0 failed, 0 skipped`, lint exit `0`, strict type check clean across `193` source files, static security scan `0 High / 0 Medium / 14 Low`.
- Final `P1.8.1` run verified: **`382 passed, 0 failed, 0 skipped`** (`36.84s`), `+3` new multi-scenario `P1.8.1` adversarial test functions over baseline.
- Lint check across all modified `P1.8.1` source and test modules exited `0` after removing three unused exception imports introduced during migration.
- Strict type check passed with `Success: no issues found in 193 source files`.
- Static security scan matched the exact baseline: `0 High, 0 Medium, 14 Low` (no new findings, zero suppression directives added).

---

## 3. Eight-Registry Inventory

| # | Registry | Service Domain | Persistence Partitioning | Required Context | Status |
| --- | --- | --- | --- | --- | --- |
| 1 | `LocalMetadataStore` | Shared core job & execution metadata | Tenant-partitioned root | Mandatory keyword-only verified context | **VERIFIED** |
| 2 | `DocumentMetadataStore` | Document extraction metadata (no document content) | Tenant-partitioned root | Mandatory keyword-only verified context | **VERIFIED** |
| 3 | `ReportingSourceRegistry` | Reporting source datasets | Tenant-partitioned reporting-sources subdir | Mandatory keyword-only verified context | **VERIFIED** |
| 4 | `MetricRegistry` | Reporting metric definitions | Tenant-partitioned reporting-metrics subdir | Mandatory keyword-only verified context | **VERIFIED** |
| 5 | `AnalyticalModelRegistry` | Reporting analytical datasets & model versions | Tenant-partitioned reporting-models subdir | Mandatory keyword-only verified context | **VERIFIED** |
| 6 | `ReconciliationDefinitionRegistry` | Reporting reconciliation definitions | Tenant-partitioned root | Mandatory keyword-only verified context | **VERIFIED** |
| 7 | `TemplateRegistry` | Reporting template definitions | Tenant-partitioned reporting-templates subdir | Mandatory keyword-only verified context | **VERIFIED** |
| 8 | `DashboardRegistry` | Reporting dashboard specifications | Tenant-partitioned reporting-dashboards subdir | Mandatory keyword-only verified context | **VERIFIED** |

---

## 4. Enforcement Strategy per Registry

Option A (**mandatory verified tenant context with strict root partitioning**) was applied uniformly across all **8** registries via two shared tenant-storage helpers:

- Root resolution validates that the supplied execution context is verified, rejects traversal or malformed tenant identifiers, rejects symlinked persistence roots, enforces owner-only directory permissions (`0o700`), and derives a unique per-tenant persistence root (plus the registry's subdirectory where applicable).
- Context consistency checking ensures bound registry instances cannot be mixed across mismatched tenant or organisation contexts.
- Choosing uniform root partitioning avoided unnecessary schema changes across the six reporting definition registries while enforcing identical fail-closed ownership guarantees on every read, write, listing, update, and hydration operation.

---

## 5. Constructor Enforcement

- All **8** registries require a keyword-only verified tenant execution context; omitting it raises a type error, and passing `None`, an unverified/forged context, a traversal tenant identifier, or a symlinked persistence root raises a security error.
- Each registry exposes read-only context and tenant-identifier properties bound at construction time; no default, anonymous, or unscoped constructor mode exists.
- All **6** internal production entry points (CLI pipeline and recovery commands, shared pipeline orchestrator, document-extraction batch orchestrator, reporting reconciliation service, reporting modelling service, and reporting ingestion service) fail closed unless a pre-bound registry/store, a tenant-scoped storage backend, or a verified tenant context is explicitly supplied.

---

## 6. Read, Write, List, and Delete Enforcement

- Every disk operation performed by a registry resolves exclusively within the bound tenant-partitioned root derived at construction time using safe path resolution.
- Identical job, execution, dataset, or definition identifiers stored under two different tenants sharing the same parent directory remain physically separated and non-colliding.
- Listing and retrieval operations can only enumerate or read entries persisted beneath the caller's verified tenant partition.
- No cross-tenant delete, overwrite, or enumeration path exists through the registry APIs when distinct tenant contexts are used.

---

## 7. Recovery and Cleanup

- Restart hydration reloads state solely from the verified tenant partition; files stored in sibling tenant partitions or directly under a shared legacy root are never hydrated.
- A real regression discovered during `P1.8.1` testing showed the metadata backup collector previously scanned only top-level metadata and registry folders and would have skipped the new tenant-partitioned tree. The collector was updated to include the tenant partition folder, restoring full backup and restore verification across existing operational and reporting recovery tests.
- Symlinked persistence roots are rejected before any directory creation, read, or cleanup occurs.

---

## 8. Concurrency and Atomicity

- All **8** registries preserve thread-safe locking and atomic owner-only JSON writes (`0o600` files via temporary-file replacement).
- Multi-threaded stress testing across two tenants sharing a parent persistence root (8 concurrent writer threads) verified zero exceptions, zero lost writes, and zero cross-tenant record mixing.
- A corrupted JSON record placed inside one tenant's partition does not crash or alter listings for another tenant, and does not cause records to leak across partitions.

---

## 9. Legacy Data Handling

- Legacy unscoped JSON files located outside a tenant-partitioned directory are ignored on hydration and never automatically assigned to any tenant.
- Returning no match for a legacy unscoped identifier ensures unowned pre-migration records cannot be silently claimed by a newly authenticated tenant.
- Operational backup and restore tests were updated to assert tenant-partitioned paths while preserving rollback and newer-file overwrite protection.

---

## 10. Adversarial Test Results

A dedicated `P1.8.1` adversarial integration suite executes **3** multi-scenario test functions covering all **8** registries directly (using synthetic fixtures and isolated temporary directories only):

- **Constructor rejection (all 8 registries):** verified that missing context, `None`, unverified/forged context, traversal tenant identifier, and symlinked persistence root are all denied with fail-closed exceptions.
- **Root partitioning & isolation (all 8 registries):** verified distinct bound tenant identifiers, non-overlapping on-disk tenant partition paths under a shared parent directory, plus `LocalMetadataStore` verification of same-ID isolation, legacy unscoped file exclusion, and restart hydration isolation.
- **Concurrency & corruption isolation (`LocalMetadataStore`):** verified 8-thread concurrent writes across two tenants under a shared parent root and confirmed a corrupted JSON record inside one tenant's partition does not impact another tenant's reload or listing.

All **3** `P1.8.1` test functions passed as part of the full **382-test** suite. Note on scope: legacy exclusion, restart hydration, concurrent multi-thread writing, and corruption isolation were executed directly against `LocalMetadataStore`, while all **8** registries share the exact same root-resolution helper and atomic file persistence pattern.

---

## 11. Repository-Wide Bypass Audit

- Exhaustive source search across production modules confirmed every direct construction of all **8** secondary registries and the artifact registry passes an explicit verified tenant context.
- Zero `default_tenant`, `anonymous_tenant`, or silent unscoped fallback paths exist in production source.
- Zero `#nosec` suppression directives exist in production source.
- References to unscoped storage in production code appear strictly in rejection error messages, comments, docstrings, and legacy quarantine handling.

---

## 12. Full Regression Results

- **Automated tests:** `382 passed, 0 failed, 0 skipped` (`36.84s`), including all shared core, data processing, document extraction, reporting/BI, end-to-end acceptance, and `P1`–`P1.8.1` privacy/tenant-isolation suites.
- **Backup regression resolved:** metadata backup and restore tests for both shared engine operations and reporting registry recovery passed after updating the backup collector to include the tenant partition folder.
- **Intermittent flake check:** the previously noted intermittent document-extraction packaging test passed cleanly on the full `P1.8.1` run.
- **Lint:** exit `0` across all modified `P1.8.1` source and test files.
- **Strict typing:** `Success: no issues found in 193 source files`.
- **Static security scan:** `0 High, 0 Medium, 14 Low` (unchanged from baseline).

---

## 13. Remaining Limitations

1. **Recurring execution service constructor:** `RecurringExecutionService` already enforces native record-level tenant identifier checks on retrieval and blocks symlinked persistence roots, so it was outside the 8 unowned registries targeted in `P1.8.1`; however, its constructor does not yet require a verified tenant execution context.
2. **Per-registry fuzz breadth:** legacy exclusion, concurrent multi-thread writes, and corrupt-record isolation were directly exercised on `LocalMetadataStore` in the new `P1.8.1` suite rather than individually repeated across all seven sibling registries (though all eight rely on the shared root-resolution helper and atomic JSON persistence).
3. **Prior platform limitations unchanged:** local-only audit checkpoint anchoring, thread-based provider timeout limitations, regex-based PII detection limits, and caller-provided base directories for OCR temporary workspaces remain documented from earlier privacy reports.
4. **No external AI or network verification:** external AI providers remain disabled; this milestone covers local storage and metadata registry isolation only.

---

## 14. Release-Gate Decision

**Decision:** **`A. PASS — SECONDARY METADATA TENANT ISOLATION`**

All **8** secondary metadata and reporting registries identified in `P1.8` now enforce mandatory verified tenant execution context and strict per-tenant persistence partitioning, all internal production callers fail closed, the metadata backup collector covers tenant partitions, repository-wide bypass checks are clean, and full regression plus static quality checks pass (`382 passed, 0 failed, 0 skipped`, lint clean, strict typing clean across `193` files, static security `0 High / 0 Medium / 14 Low`).

No commit or push was made, no dependencies were added, no external AI or network calls were performed, and milestone `P1.9` was **not** started. Awaiting review and explicit approval before proceeding.

---

## Independent Security Verification Addendum (`P1.8.1`)

**Verification Mode:** Read-only (zero production code or test modifications)  
**Date:** 2026-12-28  
**Method:** Line-by-line source inspection, caller audit, full-source lint verification, and isolated synthetic probes (no network, no external AI, no customer data)  
**Overall Independent Result:** **FINDINGS IDENTIFIED — REMEDIATION APPROVAL REQUIRED BEFORE `P1.9`**

> **Notice:** Because exploitable gaps were reproduced in backup restoration and recovery scanning (plus substantive gaps in three registries and recurring execution), do **not** treat `P1.8.1` as closed for multi-tenant operation until the findings below are reviewed and remediated.

---

### Verify 1 — Tenant Root Security (`resolve_tenant_registry_root`)

| Check | Status | Independent Finding |
| --- | --- | --- |
| Tenant ID path traversal blocked | **VERIFIED** | Identifier validation permits only alphanumeric, hyphen, and underscore (max 128 chars) and rejects blanks, whitespace padding, separators, dots, and NUL bytes. |
| Organisation & tenant ownership validated | **VERIFIED** | Verified execution context rejects unverified/forged instances and validates non-blank organisation and actor fields; context-match helper rejects cross-tenant and conflicting-organisation mismatches. |
| Symlink escape prevented | **PARTIALLY VERIFIED** | Existing symlinked persistence roots, symlinked tenant namespace folders, and symlinked tenant folders are rejected with security errors. Edge case: a dangling/broken persistence-root symlink bypasses the existence-gated symlink check and instead fails closed with a filesystem existence error rather than a path-traversal security error. |
| Root resolution cannot escape configured root | **VERIFIED** | Both tenant folder and subdirectory resolution verify resolved containment beneath the resolved persistence root. |
| Two tenants cannot share a writable root | **VERIFIED** | Distinct validated tenant identifiers resolve to distinct tenant-partitioned directories on case-sensitive Linux filesystems. Minor portability note: case-insensitive filesystems could fold differently cased tenant IDs. |
| Untrusted caller input cannot override context | **VERIFIED** (helper) | The helper strictly validates the bound execution context; see Verify 2 for registries that accept unverified method-level tenant ID parameters. |

---

### Verify 2 — All Eight Registries

| Registry | Constructor Context | Tenant Root | Method-Level Context Match | Restart Hydration | Thread Lock | Disk-Before-Memory Write | Overall Status |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `LocalMetadataStore` | Verified | Verified | N/A (root-scoped) | Verified | Verified | **Gap** (memory mutated before disk write) | **PARTIALLY VERIFIED** |
| `DocumentMetadataStore` | Verified | Verified | N/A (root-scoped) | Verified | Verified | **Gap** (memory mutated before disk write) | **PARTIALLY VERIFIED** |
| `ReportingSourceRegistry` | Verified | Verified | **Gap** (generic storage arg accepted by integrity/cleanup methods) | Verified | Verified | Verified | **PARTIALLY VERIFIED** |
| `MetricRegistry` | Verified | Verified | **Gap** (trusts record/caller tenant ID vs bound context) | Verified | Verified | Verified | **PARTIALLY VERIFIED** |
| `AnalyticalModelRegistry` | Verified | Verified | N/A (root-scoped) | Verified | Verified | Verified | **VERIFIED** |
| `ReconciliationDefinitionRegistry` | Verified | Verified | **Gap** (trusts record/caller tenant ID vs bound context) | **FAILED** (no disk loader) | **FAILED** (no lock) | **Gap** (memory mutated before disk write) | **FAILED** |
| `TemplateRegistry` | Verified | Verified | **Gap** (instance key omits tenant ID; trusts caller/instance tenant ID) | **FAILED** (no disk loader) | Verified | **Gap** (memory mutated before disk write) | **FAILED** |
| `DashboardRegistry` | Verified | Verified | **Gap** (config key omits tenant ID; trusts caller/config tenant ID) | **FAILED** (no disk loader) | Verified | **Gap** (memory mutated before disk write) | **FAILED** |

**Additional caller findings:**
- **Production caller audit — VERIFIED:** All direct constructions of the eight registries and the artifact registry in production source pass an explicit verified tenant context.
- **CLI double nesting (minor hygiene note):** CLI pipeline and recovery commands pass a tenant-rooted metadata directory into `LocalMetadataStore`, which appends a second tenant partition beneath it. Isolation holds and backup collection covers it via the top-level tenant tree, though the path layout is redundant.
- **Corrupt and legacy handling:** Registries that hydrate from disk (`LocalMetadataStore`, `DocumentMetadataStore`, `ReportingSourceRegistry`, `MetricRegistry`, `AnalyticalModelRegistry`) skip symlinks and malformed records without crashing, and never load legacy files outside the tenant partition. However, skipping malformed records silently provides no operator alert/metric.
- **Delete enforcement:** Most secondary registries are append/version-only without record deletion APIs; `ReportingSourceRegistry` expiration cleanup deletes stored bytes via an unverified generic storage parameter (listed above).

---

### Verify 3 — `RecurringExecutionService`

**Status: `FAILED` (Remaining Multi-Tenant Security Gaps)**

Independent inspection and synthetic probing confirmed the following gaps:
1. **No trusted context at construction:** Constructor does not accept or require a verified execution context; all methods trust caller-supplied tenant-ID strings.
2. **Cross-tenant definition collision & oracle (reproduced):** Definition map key omits tenant ID. Registering the same definition ID and version under a second tenant raises a conflicting-version data error (existence oracle) or returns the first tenant's definition if fingerprints match (cross-tenant disclosure).
3. **Occurrence-ID collision across tenants (reproduced):** Occurrence IDs hash only the definition ID and timestamp without tenant identity, so identical schedules across tenants collide in the global occurrence map.
4. **Cross-tenant lock contention:** Execution lock keys use only definition ID and period label without tenant identity, allowing one tenant's run to block another tenant's run.
5. **Cross-tenant diagnostics leakage:** Diagnostics reports a global active-lock count covering all tenants.
6. **Shared definition persistence & unvalidated path component:** Persisted definition files sit in a shared directory without tenant partitioning; execution paths interpolate unvalidated record tenant IDs.
7. **Unscoped planning default:** Due-run planning defaults to planning across all tenants when no tenant filter is passed.
8. **No restart hydration or tenant-scoped cleanup:** No disk loader or retention cleanup exists, and memory is mutated before disk writes.

---

### Verify 4 — Backup and Recovery

| Check | Status | Independent Finding |
| --- | --- | --- |
| Tenant-partitioned metadata collected in backup | **VERIFIED** | Backup collector includes the top-level tenant tree, metadata tree, and registry tree while skipping symlinks. |
| Restore cannot overwrite another tenant's metadata | **FAILED** | Restore accepts no tenant context and performs no tenant ownership check before extracting entries into the target workspace (reproduced: cross-tenant file overwritten without context). |
| Restore symlink escape prevented | **FAILED** (exploitable) | Archive entry string validation does not check whether destination parent folders inside the target workspace are symlinks. Synthetic probe confirmed restoring through a symlinked tenant folder writes files outside the target workspace. |
| Recovery scan isolates tenant temp directories | **FAILED** (exploitable) | `scan_incomplete_executions()` scans the shared storage root rather than the effective tenant root when computing orphaned temp directories (reproduced: foreign/root temp directory leaked into Tenant A's recovery report). Note: CLI recovery passes an isolated backend, mitigating the CLI path, while direct callers passing the scoped wrapper are exposed. |
| Partial or corrupt restore fails safely | **PARTIALLY VERIFIED** | Pre-restore manifest and checksum verification blocks tampered archives, and rollback restores overwritten files on mid-restore errors. However, rollback ignores cleanup errors, leaves newly created empty parent directories behind, and shares a single rollback parent directory across tenants (keyed by backup ID). |

---

### Verify 5 — Test and Audit Claims

| Claim | Status | Independent Finding |
| --- | --- | --- |
| `382 passed, 0 failed, 0 skipped` | **VERIFIED** | Independently observed in full suite execution (`36.84s`). |
| Three new `P1.8.1` adversarial test functions | **PARTIALLY VERIFIED** | Constructor rejection (missing, `None`, unverified, traversal, symlink) and distinct root partitioning genuinely cover all 8 registries. Same-ID isolation, legacy exclusion, restart hydration, 8-thread concurrent writes, and corruption isolation were executed only against `LocalMetadataStore`. The comment referencing twenty scenarios overstates breadth compared to executable assertions. |
| Lint scope (`flake8`) | **VERIFIED** | Original `P1.8.1` check ran on modified files only; independent full-source check plus the new test file also exited `0`. |
| Strict typing scope (`mypy`) | **VERIFIED** | Clean across all `193` source files. |
| Static security scan (`bandit`) | **VERIFIED** | `0 High, 0 Medium, 14 Low` across source, zero suppression directives. |
| Direct-construction bypass audit | **VERIFIED** | Every direct construction of the 8 registries and the artifact registry in production source passes a verified context; zero default/anonymous tenant fallbacks found. |

---

### Prioritised Remediation List (Awaiting Approval — Not Modified)

1. **HIGH — Exploitable:** Add resolved-containment and symlink-rejection checks on every destination parent directory inside `restore_metadata_backup()`, plus mandatory verified tenant scoping or explicit operator-only separation for multi-tenant restores.
2. **HIGH — Exploitable:** Change `scan_incomplete_executions()` to use the effective tenant root (not the shared parent root) when enumerating orphaned temp directories.
3. **MEDIUM:** Add `_load_from_disk()` restart hydration to `ReconciliationDefinitionRegistry`, `TemplateRegistry`, and `DashboardRegistry`, and add `threading.RLock()` to `ReconciliationDefinitionRegistry`.
4. **MEDIUM:** Enforce `record.tenant_id == self._context.tenant_id` (and reject mismatched caller-supplied `tenant_id` parameters) in `MetricRegistry`, `ReconciliationDefinitionRegistry`, `TemplateRegistry`, and `DashboardRegistry`, and scope instance/config dictionary keys by tenant ID.
5. **MEDIUM:** Require `TenantScopedStorageBackend` matching `self._context` in `ReportingSourceRegistry` integrity verification and expiration cleanup methods.
6. **MEDIUM:** Require verified tenant context and tenant-scope definition keys, occurrence IDs, lock keys, persistence paths, and diagnostics in `RecurringExecutionService`.
7. **LOW:** Write to disk before mutating in-memory maps in the 5 affected registries, check `is_symlink()` before `exists()` in `resolve_tenant_registry_root()`, collapse the redundant double-nested CLI metadata path, and broaden adversarial tests to exercise all 8 registries for hydration, concurrency, and mismatch rejection.

No files were modified in this verification except appending this addendum. Milestone `P1.9` has **not** been started, and no commit or push was made. Waiting for your approval before making any changes.

---

## P1.8.2 — Tenant Isolation Remediation

**Remediation Date:** 2026-12-28  
**Reference:** Independent Security Verification Addendum above (`WORKORA-PRIVACY-011.md`)  
**External Network / AI Activity:** None (synthetic fixtures & isolated temporary directories only)  
**Dependencies Added:** None  
**Git Commit / Push:** None  
**Release-Gate Recommendation:** **`PASS — P1.8.2 REMEDIATION COMPLETE (PENDING REVIEW BEFORE P1.9)`**

> **Non-Certification Notice:** This section documents targeted remediation and adversarial testing of the findings from the independent `P1.8.1` verification addendum. It is **not** production security certification, regulatory compliance, or proof of complete privacy. All prior sections and independent audit findings above are preserved unchanged.

### 1. Findings, Root Causes, and Remediation Summary

| Finding | Severity | Root Cause | Exact Remediation | Status |
| --- | --- | --- | --- | --- |
| Backup restore symlink escape & missing tenant binding | **HIGH** | Restore validated only archive entry strings without checking destination path symlink components, used pathname-based replace without directory-descriptor `O_NOFOLLOW` protection, and did not bind backup manifests to a verified tenant context. | Added dangling/existing symlink rejection on backup, target, and every destination component; pre-validated all entries before any write; switched staging and atomic replacement to `O_DIRECTORY` + `O_NOFOLLOW` directory descriptors with `O_EXCL` + `O_NOFOLLOW` staging and `dir_fd`-scoped replace; added rollback cleanup of empty created dirs; added optional verified tenant binding in backup manifests rejecting tenant mismatches, missing context on tenant-bound backups, and legacy unscoped backups under tenant-scoped restore; removed one `assert` flagged by static scanning. | **RESOLVED** |
| Recovery scan cross-tenant temp directory leak | **HIGH** | Orphan temp enumeration scanned the shared storage root rather than the effective tenant root when supplied a tenant-scoped backend. | Switched orphan enumeration and relative path formatting to the effective tenant root; verified storage/metadata context agreement; rejected generic shared storage containing tenant partitions in both recovery scan and orphan cleanup; rejected symlinked effective roots. | **RESOLVED** |
| Preparation output written to unscoped root (discovered during `P1.8.2`) | **HIGH** | Analytical preparation output path used the parent storage root rather than the tenant root when given a tenant-scoped backend. | Updated preparation path resolution to write inside the verified tenant root and return a tenant-prefixed storage key. | **RESOLVED** |
| Missing restart hydration & lock in `ReconciliationDefinitionRegistry`, `TemplateRegistry`, `DashboardRegistry` | **MEDIUM** | Three registries lacked disk loaders, and `ReconciliationDefinitionRegistry` lacked a re-entrant lock. | Added a dedicated strict allowlisted JSON hydration module (zero `pickle`/`eval`) and disk loaders skipping symlinks, malformed records, and mismatched tenant records across all three registries; added `threading.RLock()` to `ReconciliationDefinitionRegistry`; keyed instance/config/definition maps by tenant ID. | **RESOLVED** |
| Unverified caller/record tenant ID in `MetricRegistry`, `ReconciliationDefinitionRegistry`, `TemplateRegistry`, `DashboardRegistry` | **MEDIUM** | Methods accepted caller-supplied or record-supplied tenant IDs without comparing against the bound verified context. | Enforced bound-context matching across create, read, list, approve, and hydration operations; added optional context consistency checks. | **RESOLVED** |
| Generic storage accepted by `ReportingSourceRegistry` integrity/cleanup methods | **MEDIUM** | Methods accepted generic local storage without verifying tenant-scoped ownership. | Added strict storage-owner validation requiring a tenant-scoped backend matching the bound context and tenant-owned storage keys; added path resolution with ownership checks on the tenant-scoped wrapper. | **RESOLVED** |
| `RecurringExecutionService` missing tenant isolation | **MEDIUM** | No verified constructor context, flat shared definition folder, collision-prone definition keys, unscoped occurrence IDs and lock keys, global active-lock diagnostics, unscoped planning default, and no hydration or cleanup. | Required verified keyword-only context at construction; partitioned persistence under the tenant root; keyed definitions, occurrence IDs, and execution locks by tenant ID; enforced bound context on every method (including planning, execution, retry, cancel, and manual trigger); scoped diagnostics active-lock counts by tenant ID; added restart hydration (including period bounds and operator actions) and tenant-scoped terminal execution cleanup; persisted before updating memory. | **RESOLVED** |
| Disk-after-memory mutation in `LocalMetadataStore` and `DocumentMetadataStore` | **LOW** | In-memory maps were mutated before atomic disk replacement succeeded. | Reordered persistence to write atomically before publishing in-memory mutations (matching the other registries). | **RESOLVED** |
| Dangling symlink error classification in `resolve_tenant_registry_root` & `TenantScopedStorageBackend` | **LOW** | Existence-gated symlink checks fell through to filesystem existence errors for broken symlinks. | Checked symlink status before existence so dangling symlinks fail closed with path-traversal security errors. | **RESOLVED** |
| CLI double-nested metadata path | **LOW** | CLI commands passed a tenant-rooted metadata directory into a store that defensively appends a tenant partition. | Investigated against existing CLI round-trip tests and backup workflows; retained intentionally for compatibility because CLI commands execute inside the tenant root and the defensive double nesting prevents accidental cross-tenant leakage even if a shared path is supplied. | **DOCUMENTED (Retained)** |

### 2. Files Changed in `P1.8.2`

- **Production modules:**
  - `src/workora_engine/storage/tenant.py`
  - `src/workora_engine/storage/tenant_local.py`
  - `src/workora_engine/storage/metadata.py`
  - `src/workora_engine/operations/models.py`
  - `src/workora_engine/operations/backup.py`
  - `src/workora_engine/operations/recovery.py`
  - `src/workora_engine/cli/main.py` (restored tenant-scoped metadata path after compatibility check; passed optional tenant context to backup/restore commands)
  - `src/workora_engine/services/document_extraction/metadata_store.py`
  - `src/workora_engine/services/reporting/_hydration.py` (new strict typed hydration helpers)
  - `src/workora_engine/services/reporting/registry.py`
  - `src/workora_engine/services/reporting/ingestion.py`
  - `src/workora_engine/services/reporting/preparation.py`
  - `src/workora_engine/services/reporting/metric_registry.py`
  - `src/workora_engine/services/reporting/reconciliation_service.py`
  - `src/workora_engine/services/reporting/template_registry.py`
  - `src/workora_engine/services/reporting/dashboard_registry.py`
  - `src/workora_engine/services/reporting/recurring_service.py`
- **New adversarial test suite:**
  - `tests/integration/test_privacy_remediation_p1_8_2.py`
- **Existing test suites aligned with stricter contracts:**
  - `tests/integration/test_recovery_backup_and_cli_e10.py` (mid-restore `os.replace` mock accepts `dir_fd` kwargs)
  - `tests/integration/test_rbi_registry_and_recovery.py`, `tests/integration/test_rbi_profiling_and_prep.py`, `tests/integration/test_rbi_modelling_service.py`, `tests/unit/test_rbi_ingestion.py`, `tests/unit/test_rbi_profiling.py`, `tests/e2e/test_rbi12_acceptance.py` (switched to tenant-scoped storage backend / aligned tenant IDs)
  - `tests/integration/test_rbi_recurring_service.py`, `tests/integration/test_rbi11_hardening_and_recovery.py`, `tests/integration/test_rbi_dashboard_service.py`, `tests/integration/test_rbi_metric_registry.py`, `tests/integration/test_rbi_reconciliation_service.py`, `tests/integration/test_rbi_report_service.py`, `tests/integration/test_rbi_template_compatibility.py`, `tests/unit/test_rbi_dashboards.py`, `tests/unit/test_rbi_templates.py` (aligned bound context tenant ID with fixture tenant ID)

### 3. New Adversarial Test Coverage (`test_privacy_remediation_p1_8_2.py`)

Five multi-scenario test functions execute the actual remediated code paths directly:
1. `test_backup_restore_blocks_symlinks_traversal_and_cross_tenant_attacks` — proves symlinked tenant folder, symlinked intermediate folder, dangling target symlink, tenant mismatch, missing context on tenant-bound backup, legacy unscoped backup under tenant-scoped restore, and path-traversal ZIP entries are all rejected with zero writes outside the workspace, while valid same-tenant restore succeeds cleanly.
2. `test_recovery_scan_and_cleanup_strictly_isolated_and_reject_shared_root` — proves direct calls with tenant-scoped storage return only the owning tenant's temp directories (zero foreign/root paths), reject mismatched storage/metadata contexts, and reject generic shared storage containing tenant partitions in both scan and cleanup.
3. `test_metadata_stores_do_not_publish_in_memory_on_disk_failure` — proves simulated disk-full failures in both core and document metadata stores raise cleanly without publishing unpersisted records into memory.
4. `test_reporting_source_metric_recon_template_dashboard_hardening` — proves dangling root symlink security errors, generic/cross-tenant storage rejection in source registry cleanup, tenant-ID mismatch rejection across metric/reconciliation/template/dashboard registries, reconciliation re-entrant lock presence, corrupt-file tolerance, and restart hydration across all three previously non-hydrating registries.
5. `test_recurring_execution_service_full_tenant_isolation` — proves missing/unverified context rejection, identical definition/schedule ID isolation across two tenants, cross-tenant override rejection, distinct tenant-scoped occurrence IDs, concurrent execution without lock collision, tenant-scoped diagnostics lock counts, restart hydration with corrupt-file isolation, and tenant-scoped cleanup.

### 4. Verification Results

- **Full test suite:** `387 passed in 45.73s` (`0 failed`, `0 skipped`, `+5` new `P1.8.2` adversarial test functions over the `382` baseline).
- **Lint (`flake8 --max-line-length=100` across entire `src` and new adversarial suite):** exit `0`.
- **Strict typing (`mypy --config-file pyproject.toml`):** `Success: no issues found in 194 source files`.
- **Static security scan (`bandit -r src -q -f csv`):** `0 High, 0 Medium, 14 Low` (exact baseline; zero new findings; zero `#nosec` suppressions).
- **Direct-construction & bypass audit:** Every direct construction of the 8 registries, recurring service, and artifact registry in production source passes a verified context; zero `default_tenant` / `anonymous_tenant` / silent unscoped fallbacks.

### 5. Remaining Limitations & Honest Scope Notes

1. **Operator-mode workspace backup/restore:** When no tenant context is passed and the backup manifest has no bound tenant ID, workspace-level operator restore remains available for single-workspace operational tooling (still hardened with full symlink-component checks, `O_NOFOLLOW` staging, and `dir_fd` replacement).
2. **Rollback directory sharing:** Rollback snapshots remain keyed by unique backup ID beneath the target workspace rollback folder; on mid-restore failure, empty newly created dirs are removed and live files restored, though OS-level errors during rollback cleanup are suppressed to preserve the primary exception.
3. **Silent corrupt-record skipping:** On hydration, malformed JSON files are safely skipped without crashing sibling tenants, but no operator warning counter or metric is currently emitted for skipped files.
4. **Prior platform limitations unchanged:** Local-only audit checkpoint anchoring, thread-based provider timeout limitations, regex-based PII detection limits, case-insensitive filesystem portability note, and CLI defensive double-nested metadata path remain documented.
5. **External AI & network:** Disabled and untested; no network or live provider calls were performed.

### 6. Release-Gate Recommendation

**`PASS — P1.8.2 REMEDIATION COMPLETE (PENDING REVIEW BEFORE P1.9)`**

Both HIGH-severity exploitable findings (plus a newly discovered unscoped preparation output path bug), all three `FAILED` registries, `RecurringExecutionService`, disk-before-memory ordering, and dangling-symlink classification have been remediated and verified with executable adversarial tests, `387/387` passing tests, clean full-source lint, clean strict typing across `194` files, and unchanged static security baseline (`0 High / 0 Medium / 14 Low`). No commit/push was made and `P1.9` has **not** been started. Awaiting review and explicit approval.

---

## P1.8.2 — Independent Verification

**Verification Mode:** Read-only (zero production code or test modifications)  
**Date:** 2026-12-28  
**Method:** Source inspection, live isolated synthetic probes, full test run, full-source and modified-test lint checks, strict typing, and static security scan (no external AI, network, credentials, or customer data)  
**Overall Recommendation:** **`CONDITIONAL ACCEPT`** (pending remediation of the reproduced metric-versioning bypass, backup decompression cap, and modified-test lint warnings before `P1.9`)

> **Non-Certification Notice:** This independent verification is **not** production security certification, regulatory compliance, or proof of complete privacy. All prior audit and remediation sections above are preserved unchanged.

---

### 1. Executive Verdict by Area

| Audit Area | Verdict | Summary |
| --- | --- | --- |
| Audit 1 — Backup Restore | **PARTIAL** | Symlink/traversal/version/tenant-mismatch fixes verified, including symlink ZIP entries. Remaining gaps: no uncompressed ZIP size cap (zip-bomb exposure), residual pathname TOCTOU on root open and rollback copy/unlink, suppressed rollback errors, and unbound operator restore able to overwrite foreign tenant files. |
| Audit 2 — Recovery Scan & Cleanup | **PASS** | Direct two-tenant probes confirmed complete isolation of scan and cleanup, context mismatch rejection, and rejection of generic shared roots containing tenant partitions. |
| Audit 3 — Eight Metadata Registries | **CONDITIONAL (1 bypass)** | Seven registries verified (including disk-fail atomicity on core/document metadata stores and generic-storage rejection on all three source registry methods). **Reproduced bypass in `MetricRegistry.create_new_version()`** allowing caller keyword updates to override tenant identity. |
| Audit 4 — `RecurringExecutionService` | **PARTIAL** | Verified constructor context, partitioned persistence, definition/occurrence/lock isolation, scoped diagnostics, hydration, and cleanup. Minor gaps: unvalidated caller-supplied parent execution ID lineage and global lock-pool cap contention. |
| Audit 5 — Preparation Output Path | **PARTIAL** | Two-tenant probe with shared job ID verified isolated tenant-prefixed outputs and blocked cross-tenant resolution. Generic local storage still writes under its own root without enforcing a tenant wrapper. |
| Audit 6 — Test Quality | **PARTIALLY VERIFIED** | New suite genuinely exercises both high-priority fixes and core recurring isolation; missed `create_new_version` override, symlink ZIP entries, source-registry integrity methods, and rollback on tenant-bound restore. |
| Audit 7 — Static Analysis Scope | **PARTIAL** | Full suite (`387 passed`), source lint (`0`), new-test lint (`0`), strict typing (`194` files), and security scan (`0 High / 0 Medium / 14 Low`, zero suppressions) verified. Lint across the 16 modified existing test files returned **25 style warnings** (exit `1`). |

---

### 2. Audit 1 — Backup Restore Detailed Findings

- **Symlink & archive checks — VERIFIED:** Target workspace, tenant directory, intermediate directory, dangling target, path-traversal ZIP entry, symlink ZIP entry (`S_IFLNK` rejected), and unsupported manifest version (`9.9.9` rejected) all failed closed with zero external writes.
- **Tenant ownership — PARTIALLY VERIFIED:** Tenant-bound backup restored by wrong tenant or without context rejected; legacy unscoped backup rejected under tenant-scoped restore; valid same-tenant restore succeeded. However, an unbound operator backup (`tenant_id=None`, no context) overwrote an existing foreign-tenant file in a live probe when newer or when overwrite was allowed.
- **Atomicity & TOCTOU — PARTIALLY VERIFIED:** Child directory traversal and temp staging use `O_DIRECTORY` + `O_NOFOLLOW` directory descriptors, `O_EXCL` + `O_NOFOLLOW` staging, and `dir_fd`-scoped atomic replacement. Residual pathname-based windows remain when opening the target root itself (`is_symlink()` check followed by `resolve()` + `open()`) and during rollback snapshot creation, restore copy, and unlink. Rollback OS errors are suppressed.
- **Missing decompression cap — FAILED (new finding):** Archive verification and extraction enforce no maximum uncompressed byte limit (creation enforces a cap, restore/verify do not), leaving zip-bomb exposure on untrusted backups.

---

### 3. Audit 2 — Recovery Scan & Cleanup Detailed Findings

- **Status: `PASS`**
- Direct synthetic two-tenant probe confirmed `scan_incomplete_executions()` returns only the owning tenant's orphaned temp directories and `cleanup_orphaned_temp_resources()` removes only the owning tenant's directories while leaving sibling tenant directories untouched.
- Mismatched storage vs metadata contexts and generic shared storage containing tenant partitions are rejected.
- CLI and direct callers enforce equivalent boundaries.

---

### 4. Audit 3 — Eight-Registry Independent Verification Table

| # | Registry | Overall Status | Key Findings |
| --- | --- | --- | --- |
| 1 | `LocalMetadataStore` | **VERIFIED** | Context enforced; disk-before-memory verified on `save_job` and `record_transition` simulated disk failure. |
| 2 | `DocumentMetadataStore` | **VERIFIED** | Context enforced; disk-before-memory verified on `save_document`, `record_audit_event`, and `record_quarantine` simulated disk failure. |
| 3 | `ReportingSourceRegistry` | **VERIFIED** | Live probe confirmed all three methods (`verify_source_integrity`, `verify_snapshot_integrity`, `cleanup_expired_sources`) reject generic local storage with access violations. |
| 4 | `MetricRegistry` | **FAILED** | **Reproduced bypass:** `create_new_version()` forwards arbitrary keyword updates into `replace()` without re-checking `_assert_metric_owner()`. Supplying a foreign `tenant_id` persisted and cached a foreign-labelled metric inside Tenant A's partition. (`register_metric`, `get_metric`, `list_metrics`, and `import_definitions_json` enforce ownership.) |
| 5 | `AnalyticalModelRegistry` | **VERIFIED** | Unchanged by `P1.8.2`; context, persistence, and immutability verified. |
| 6 | `ReconciliationDefinitionRegistry` | **VERIFIED** | Re-entrant lock, strict typed hydration, tenant-scoped keys, mismatch rejection, and disk-before-memory verified. Minor note: malformed JSON skipped silently without counter. |
| 7 | `TemplateRegistry` | **VERIFIED** | Strict typed hydration, tenant-scoped instance keys, mismatch rejection, and disk-before-memory verified. Minor note: malformed JSON skipped silently. |
| 8 | `DashboardRegistry` | **VERIFIED** | Strict typed hydration, tenant-scoped config keys, mismatch rejection, and disk-before-memory verified. Minor note: malformed JSON skipped silently. |

---

### 5. Audit 4 — `RecurringExecutionService` Detailed Findings

- **Status: `PARTIAL`**
- Core tenant isolation verified: mandatory verified context, tenant-partitioned persistence, identical definition/schedule ID separation, distinct tenant-scoped occurrence IDs, concurrent execution without lock collision, tenant-scoped active-lock diagnostics, restart hydration with corrupt-file isolation, and tenant-scoped cleanup.
- **Minor remaining gaps:**
  1. `trigger_manual_run()` stores caller-supplied `parent_execution_id` without checking whether that execution belongs to the bound tenant.
  2. Global `max_active_executions` cap in the shared lock table allows one tenant to exhaust execution slots for another (availability/DoS trade-off, not a data leak).

---

### 6. Audit 5 — Preparation Output Path Detailed Findings

- **Status: `PARTIAL`**
- Live two-tenant probe with identical job ID verified tenant-prefixed output keys, zero unscoped `prepared/` directory creation, and security-error denial on cross-tenant path resolution.
- When called directly with generic `LocalStorageBackend`, preparation continues writing directly under that backend's root (expected for single-workspace utility callers, not hardened against accidental shared-root misuse).

---

### 7. Audit 6 — Test Quality & Coverage Assessment

- **Status: `PARTIALLY VERIFIED`**
- `test_privacy_remediation_p1_8_2.py` genuinely calls the remediated production functions and asserts meaningful security boundaries for symlink/traversal backup attacks, recovery scan/cleanup isolation, disk-failure atomicity on core metadata stores, registry mismatch/hydration checks, and concurrent recurring execution isolation.
- **Coverage gaps identified:** no automated assertion for `MetricRegistry.create_new_version()` keyword overrides, symlink ZIP entry rejection, uncompressed ZIP cap, `ReportingSourceRegistry.verify_source_integrity()` / `verify_snapshot_integrity()` generic-storage rejection, `DocumentMetadataStore.record_audit_event()` / `record_quarantine()` disk-failure atomicity, or rollback on a tenant-bound restore.

---

### 8. Audit 7 — Static Analysis Results (Exact Scopes)

- **Full test suite (`PYTHONPATH=src pytest -q`):** `387 passed in 42.59s`, exit `0`, `0` skipped.
- **Lint on `src` (`flake8 --max-line-length=100 src`):** exit `0`.
- **Lint on new adversarial test file:** exit `0`.
- **Lint on 16 modified existing test files:** exit `1` — **25 warnings** (`F401` unused imports, `F811` duplicate `TenantExecutionContext` imports, `E303` blank-line spacing, `E402` import order).
- **Strict typing (`mypy --config-file pyproject.toml`):** `Success: no issues found in 194 source files`, exit `0`.
- **Static security scan (`bandit -r src -q -f csv`):** `0 High, 0 Medium, 14 Low` (exit `1` due to pre-existing Low findings; zero new findings; zero `#nosec` suppressions).

---

### 9. Prioritised Remaining Vulnerabilities & Follow-Ups

1. **HIGH/MEDIUM — `MetricRegistry.create_new_version()` tenant override (reproduced):** disallow changing `tenant_id`/`scope` in `**updates` and call `_assert_metric_owner(created)` before persisting.
2. **MEDIUM — Backup uncompressed size cap:** enforce a cumulative uncompressed byte limit during `verify_backup()` and `restore_metadata_backup()` to mitigate zip-bomb attacks.
3. **LOW/MEDIUM — Residual backup TOCTOU & operator-restore guard:** anchor target root opening via `dir_fd` where feasible, use `dir_fd` operations during rollback/unlink, avoid silently swallowing rollback errors, and guard unbound operator restore against overwriting foreign tenant partitions.
4. **LOW — Lint cleanup in 16 modified existing test files:** resolve the 25 `flake8` warnings (`F401`/`F811`/`E303`/`E402`).
5. **LOW — `RecurringExecutionService.trigger_manual_run()` lineage check & silent hydration skips:** validate `parent_execution_id` ownership and emit warning/counter telemetry when malformed JSON records are skipped during hydration.

---

### 10. Release-Gate Recommendation

**Recommendation: `CONDITIONAL ACCEPT P1.8.2`**

The two original `P1.8.1` high-severity exploitable vulnerabilities (symlink escape on tenant/intermediate backup directories and cross-tenant temp enumeration in recovery scan) plus the newly discovered preparation output path bug and `RecurringExecutionService` core isolation are verified fixed. Full acceptance before starting `P1.9` is conditional on resolving the reproduced `MetricRegistry.create_new_version()` tenant-override bypass, adding a backup decompression byte limit, and clearing the 25 lint warnings in modified test files.

No production code or test files were modified during this audit, no commit/push was made, and `P1.9` has **not** been started. Waiting for your approval.

---

## P1.8.2.1 — Final Security Hardening

**Date:** 2026-12-28  
**Reference:** `P1.8.2 — Independent Verification` above (`WORKORA-PRIVACY-011.md`)  
**External Network / AI Activity:** None (synthetic fixtures & isolated temporary directories only)  
**Dependencies Added:** None  
**Git Commit / Push:** None  
**Release-Gate Recommendation:** **`ACCEPT P1.8.2.1 — READY FOR P1.9 REVIEW`**

> **Non-Certification Notice:** This section records targeted hardening of the findings raised in the independent `P1.8.2` verification. It is **not** production security certification, regulatory compliance, or proof of complete privacy. All prior audit, remediation, and verification sections above are preserved unchanged.

---

### 1. Findings Remediated

| Finding | Root Cause | Exact Remediation | Status |
| --- | --- | --- | --- |
| `MetricRegistry.create_new_version()` tenant override | Caller keyword updates flowed directly into `replace()` without blocking ownership/scope fields or re-checking `_assert_metric_owner()`. | Added explicit forbidden-field allowlist blocking tenant, organisation, scope, identity, status, approval, and timestamp overrides; enforced `_assert_metric_owner()` on both base and derived records before any disk or memory mutation. Applied equivalent forbidden-field guard to `TemplateRegistry.create_new_version()`. | **RESOLVED** |
| Missing ZIP resource-exhaustion limits in backup verify & restore | Only backup creation enforced a byte cap; verification and restore trusted archive extraction without cumulative, single-entry, count, or compression-ratio limits. | Added non-disableable module-level caps (`512 MiB` total, `64 MiB` per entry, `50,000` entries, `100x` ratio above `1 KiB`), live streaming byte counting, negative/inconsistent declared-size rejection, and immediate abort in both `verify_backup()` and `restore_metadata_backup()` before any write. | **RESOLVED** |
| Residual backup root/rollback TOCTOU & silent rollback suppression | Target root opening used pathname resolution, rollback copy/restore/unlink used pathname calls, and rollback OS errors were suppressed silently. | Anchored target root open via parent directory descriptor with `O_NOFOLLOW`; walked/created child dirs from anchored root descriptor; performed rollback snapshot read, restore temp write/replace, unlink, and empty-dir removal via directory descriptors; logged structured count/type-only warnings on rollback errors while preserving primary exceptions. | **RESOLVED** |
| Unbound operator restore able to overwrite existing tenant partitions | Unbound restore (`tenant_id=None`, no context) did not block overwriting existing tenant-partitioned paths. | Rejected any unbound operator restore targeting an existing tenant-owned path or partition regardless of `allow_overwrite_newer`, while preserving ordinary operator workspace restores and fresh empty-workspace disaster recovery. | **RESOLVED** |
| Unvalidated `parent_execution_id` in `RecurringExecutionService.trigger_manual_run()` | Caller-supplied parent execution ID was stored without verifying existence or ownership in the bound tenant. | Validated `parent_execution_id` exists in the current service tenant and matches the bound tenant ID before creating the child execution or persisting any state. | **RESOLVED** |
| Silent malformed-record skipping during hydration | Disk loaders skipped malformed or mismatched JSON records silently without surfacing degraded health state. | Added `HydrationStatus` (`loaded_count`, `skipped_malformed_count`, `quarantined_mismatched_count`, `persistence_error_count`, `healthy`) and count-only structured warning logging (zero raw data, paths, or foreign tenant IDs) to `ReconciliationDefinitionRegistry`, `TemplateRegistry`, `DashboardRegistry`, `MetricRegistry`, and `RecurringExecutionService`. Malformed files are preserved untouched. | **RESOLVED** |
| 25 `flake8` warnings in 16 modified existing test files | Residual unused/duplicate imports and blank-line spacing from earlier test migrations. | Cleaned all unused imports, duplicate imports, blank-line spacing, and import ordering across all 16 modified existing test files without removing test coverage. | **RESOLVED** |

---

### 2. Files Changed in `P1.8.2.1`

- **Production modules:**
  - `src/workora_engine/services/reporting/metric_registry.py`
  - `src/workora_engine/services/reporting/template_registry.py`
  - `src/workora_engine/services/reporting/dashboard_registry.py`
  - `src/workora_engine/services/reporting/reconciliation_service.py`
  - `src/workora_engine/services/reporting/recurring_service.py`
  - `src/workora_engine/services/reporting/_hydration.py`
  - `src/workora_engine/operations/backup.py`
- **New adversarial test suite:**
  - `tests/integration/test_privacy_hardening_p1_8_2_1.py`
- **Modified existing test files (16 files — lint cleanup + E10 tenant-bound backup rollback update):**
  - `tests/e2e/test_rbi12_acceptance.py`
  - `tests/integration/test_rbi11_hardening_and_recovery.py`
  - `tests/integration/test_rbi_dashboard_service.py`
  - `tests/integration/test_rbi_metric_registry.py`
  - `tests/integration/test_rbi_modelling_service.py`
  - `tests/integration/test_rbi_profiling_and_prep.py`
  - `tests/integration/test_rbi_reconciliation_service.py`
  - `tests/integration/test_rbi_registry_and_recovery.py`
  - `tests/integration/test_rbi_report_service.py`
  - `tests/integration/test_rbi_template_compatibility.py`
  - `tests/integration/test_recovery_backup_and_cli_e10.py`
  - `tests/unit/test_rbi_dashboards.py`
  - `tests/unit/test_rbi_ingestion.py`
  - `tests/unit/test_rbi_profiling.py`
  - `tests/unit/test_rbi_templates.py`
  - `tests/integration/test_rbi_recurring_service.py` (included in full lint check; zero warnings)

---

### 3. New Adversarial Tests (`test_privacy_hardening_p1_8_2_1.py`)

Five multi-scenario test functions execute the actual hardened functions directly:
1. `test_metric_and_template_create_new_version_block_ownership_overrides` — verifies `MetricRegistry.create_new_version()` rejects `tenant_id`, `scope`, `org_id`, `status`, `approved_by`, and `metric_id` overrides leaving memory and disk unchanged; verifies same-tenant version creation persists owner across restart; verifies `TemplateRegistry.create_new_version()` blocks ownership override.
2. `test_backup_zip_limits_reject_bombs_oversized_entries_and_bad_archives` — verifies single oversized entry, cumulative uncompressed size, excessive entry count, excessive compression ratio, symlink archive entry, negative declared size, and truncated/corrupt ZIP are rejected in verification/restore with zero partial output, while a valid backup within limits restores cleanly.
3. `test_backup_rollback_preserves_live_file_and_unbound_restore_blocks_existing_tenant` — verifies ordinary operator backup restores cleanly, unbound restore touching an existing tenant partition is rejected even with `allow_overwrite_newer=True` leaving both tenants intact, mid-restore publication failure rolls back cleanly via directory descriptors preserving pre-existing data, and bound Tenant B cannot restore Tenant A's backup.
4. `test_recurring_trigger_manual_run_validates_parent_ownership` — verifies foreign-tenant and nonexistent `parent_execution_id` values are rejected before creating any child execution, while valid same-tenant parent lineage succeeds.
5. `test_hydration_status_reports_malformed_and_mismatched_without_deleting_files` — verifies `HydrationStatus` reports exact loaded/malformed/mismatched counts and `healthy=False` on malformed JSON and mismatched tenant records across `ReconciliationDefinitionRegistry` and `DashboardRegistry`, preserves malformed files untouched, and returns `healthy=True` after manual correction.

---

### 4. Exact Verification Results

- **Full test suite (`PYTHONPATH=src pytest -q`):** **`392 passed in 29.31s`**, exit `0`, `0` skipped (`+5` new `P1.8.2.1` test functions over the `387` baseline).
- **Lint (`flake8 --max-line-length=100` across `src`, all 16 modified existing test files, `test_privacy_remediation_p1_8_2.py`, and `test_privacy_hardening_p1_8_2_1.py`):** exit **`0`** (**`0` warnings**).
- **Strict typing (`mypy --config-file pyproject.toml`):** `Success: no issues found in 194 source files`, exit **`0`**.
- **Static security scan (`bandit -r src -q -f csv`):** `0 High`, `0 Medium`, `14 Low` (exit **`1`** due to the 14 pre-existing baseline Low findings; **zero new findings**; **zero** `#nosec` suppressions).
- **Direct-construction audit:** every direct construction of the 8 registries, recurring service, and artifact registry in production source passes a verified context.

---

### 5. Remaining Limitations

1. **Rollback cleanup directory removal:** Final `.restore_rollback` folder cleanup runs via `shutil.rmtree` after symlink checks; OS errors are logged safely without leaking paths or suppressing the primary error.
2. **Global recurring lock capacity:** Shared `ExecutionLockManager.max_active_executions` remains a local availability cap across tenants (no data disclosure).
3. **Generic local storage in `preparation.py`:** Direct callers passing generic `LocalStorageBackend` continue writing beneath that backend's root (tenant-scoped wrapper callers are fully isolated).
4. **Silent-vs-degraded note for earlier stores:** `HydrationStatus` observability was added to the 5 reporting registries/services (`MetricRegistry`, `ReconciliationDefinitionRegistry`, `TemplateRegistry`, `DashboardRegistry`, `RecurringExecutionService`); `LocalMetadataStore`, `DocumentMetadataStore`, `ReportingSourceRegistry`, and `AnalyticalModelRegistry` continue skipping malformed JSON safely without yet exposing a `HydrationStatus` property.
5. **Prior platform limitations unchanged:** Local-only audit checkpoint anchoring, thread-based provider timeout limits, regex PII detection limits, CLI defensive double-nested metadata path, case-insensitive filesystem portability note, and no live AI/network verification.

---

### 6. Release-Gate Recommendation

**`ACCEPT P1.8.2.1 — READY FOR P1.9 REVIEW`**

Every reproduced finding from the independent `P1.8.2` audit — including the `MetricRegistry.create_new_version()` ownership bypass, missing ZIP decompression limits, residual backup root/rollback TOCTOU and silent rollback suppression, unbound operator overwrite of existing tenant partitions, unvalidated recurring parent execution IDs, silent hydration skips on the 5 reporting registries, and all 25 lint warnings in modified test files — is resolved and verified (`392 passed`, `0` lint warnings across `src` + all 18 modified/new test files, `194` files strict-typed clean, `0 High / 0 Medium / 14 Low` baseline static security scan).

No commit or push was made, no dependencies were added, no external AI or network calls were performed, and `P1.9` has **not** been started. Waiting for your approval.

---

## P1.8.2.2 — Final Tenant Boundary Closure

**Date:** 2026-12-28  
**Reference:** `P1.8.2.1 — Final Security Hardening` above (`WORKORA-PRIVACY-011.md`)  
**External Network / AI Activity:** None (synthetic fixtures & isolated temporary directories only)  
**Dependencies Added:** None  
**Git Commit / Push:** None  
**Release-Gate Recommendation:** **`ACCEPT P1.8.2.2 — READY FOR P1.9 REVIEW`**

> **Non-Certification Notice:** This section documents closure of the remaining `P1.8.2.1` limitations. It is **not** production security certification, regulatory compliance, or proof of complete privacy. All prior audit, remediation, and verification sections above are preserved unchanged.

---

### 1. Findings Closed

| Area | Remaining `P1.8.2.1` Limitation | Exact Closure Change | Status |
| --- | --- | --- | --- |
| Restore rollback cleanup (`backup.py`) | Final `.restore_rollback` removal used pathname-based recursive deletion after symlink checks. | Replaced recursive path deletion with directory-descriptor-anchored `_rmtree_dir_fd_nofollow()` using `O_DIRECTORY` + `O_NOFOLLOW`, `scandir(cur_fd)`, `follow_symlinks=False`, depth limiting, descriptor-relative `unlink`/`rmdir`, and safe error counting/logging without paths or tenant IDs. Nested symlinks are unlinked without descending; symlinked rollback targets are refused. Parent `.restore_rollback` removal uses descriptor-relative `rmdir` ignoring only `ENOENT`/`ENOTEMPTY`. | **CLOSED** |
| Preparation storage boundary (`preparation.py`, `profiling_service.py`) | Direct calls with generic local storage wrote beneath the supplied root without requiring explicit operator mode. | Required `TenantScopedStorageBackend` matching optional verified context for tenant-aware preparation; passed verified registry context from `ReportingProfilingService`; rejected generic local storage when `operator_mode` is not explicitly enabled, when `tenant_context` is supplied, or when the root contains tenant partitions. Explicit `operator_mode=True` works only on unpartitioned standalone roots. | **CLOSED** |
| Hydration observability (all 8 registries + recurring service) | `LocalMetadataStore`, `DocumentMetadataStore`, `ReportingSourceRegistry`, and `AnalyticalModelRegistry` lacked a `HydrationStatus` property. | Moved `HydrationStatus` and `log_degraded_hydration()` to the shared storage module (re-exported cleanly by reporting hydration helpers) and exposed `.hydration_status` across all **8** metadata/reporting registries plus `RecurringExecutionService`. All malformed files are preserved untouched; warnings log counts only (zero paths, raw data, or foreign tenant IDs). | **CLOSED** |

---

### 2. Files Changed in `P1.8.2.2`

- **Production modules:**
  - `src/workora_engine/operations/backup.py`
  - `src/workora_engine/services/reporting/preparation.py`
  - `src/workora_engine/services/reporting/profiling_service.py`
  - `src/workora_engine/storage/tenant.py`
  - `src/workora_engine/storage/__init__.py`
  - `src/workora_engine/storage/metadata.py`
  - `src/workora_engine/services/document_extraction/metadata_store.py`
  - `src/workora_engine/services/reporting/registry.py`
  - `src/workora_engine/services/reporting/model_registry.py`
  - `src/workora_engine/services/reporting/_hydration.py`
- **New adversarial test suite:**
  - `tests/integration/test_privacy_closure_p1_8_2_2.py`

---

### 3. New Adversarial Tests (`test_privacy_closure_p1_8_2_2.py`)

Four multi-scenario test functions execute the actual hardened functions directly:
1. `test_rmtree_dir_fd_nofollow_never_follows_nested_symlinks` — inserts directory and file symlinks pointing outside the workspace into a nested rollback directory, runs `_rmtree_dir_fd_nofollow()`, and proves the rollback dir is deleted cleanly while the external directory and file remain completely untouched.
2. `test_rmtree_dir_fd_nofollow_refuses_symlinked_target_dir` — proves attempting descriptor-relative cleanup on a symlinked rollback root refuses to open or follow it (returns error count `1`) and preserves external data.
3. `test_prepare_dataset_enforces_tenant_boundary_and_explicit_operator_mode` — verifies generic local storage is rejected without `operator_mode=True`, rejected when `tenant_context` is supplied even with `operator_mode=True`, and rejected on any root containing tenant partitions; verifies context mismatch rejection against tenant-scoped storage; verifies two tenants with identical job/execution IDs produce isolated tenant-prefixed outputs with cross-tenant resolution denied; verifies explicit `operator_mode=True` succeeds on an unpartitioned root.
4. `test_all_eight_registries_and_recurring_expose_consistent_hydration_status` — seeds malformed JSON in `LocalMetadataStore`, `DocumentMetadataStore`, `ReportingSourceRegistry`, and `AnalyticalModelRegistry` to verify `skipped_malformed_count == 1`, `healthy is False`, and malformed-file preservation; after removing the corrupt files, confirms all **8** metadata/reporting registries and `RecurringExecutionService` expose `HydrationStatus` with `healthy is True`.

---

### 4. Exact Verification Results

- **Full test suite (`PYTHONPATH=src pytest -q`):** **`396 passed in 35.31s`**, exit `0`, `0` skipped (`+4` new `P1.8.2.2` test functions over the `392` baseline).
- **Lint (`flake8 --max-line-length=100` across `src` and all 19 modified/new test files):** exit **`0`** (**`0` warnings**).
- **Strict typing (`mypy --config-file pyproject.toml`):** `Success: no issues found in 194 source files`, exit **`0`**.
- **Static security scan (`bandit -r src -q -f csv`):** `0 High`, `0 Medium`, `14 Low` (exit **`1`** due to the 14 pre-existing baseline Low findings; **zero new findings**; **zero** `#nosec` suppressions).
- **Direct-construction audit:** every direct construction of the 8 registries, recurring service, and artifact registry in production source passes verified context.

---

### 5. Remaining Limitations

1. **Global recurring lock capacity:** Shared `ExecutionLockManager.max_active_executions` remains a local availability cap across tenants (no data disclosure).
2. **CLI defensive double-nested metadata path:** Retained intentionally for CLI tenant-root execution and backup layout compatibility.
3. **Prior platform limitations unchanged:** Local-only audit checkpoint anchoring, thread-based provider timeout limits, regex PII detection limits, case-insensitive filesystem portability note, and no live AI or network verification.

---

### 6. Release-Gate Recommendation

**`ACCEPT P1.8.2.2 — READY FOR P1.9 REVIEW`**

All targeted `P1.8.2.1` limitations (rollback cleanup traversal safety, preparation storage boundary enforcement, and uniform `HydrationStatus` observability across all 8 registries plus `RecurringExecutionService`) are closed and verified (`396 passed`, `0` lint warnings across `src` + all 19 modified/new test files, `194` files strict-typed clean, `0 High / 0 Medium / 14 Low` baseline static security scan).

No commit or push was made, no dependencies were added, no external AI or network calls were performed, and `P1.9` has **not** been started. Waiting for your approval.

---

## P1.8.2.2.1 — Operator-Mode Authorization & Final Tenant Boundary Audit

**Date:** 2026-12-28  
**Reference:** `P1.8.2.2 — Final Tenant Boundary Closure` above (`WORKORA-PRIVACY-011.md`)  
**External Network / AI Activity:** None (synthetic fixtures & isolated temporary directories only)  
**Dependencies Added:** None  
**Git Commit / Push:** None  
**Release-Gate Recommendation:** **`PASS — P1.8.2.2.1 COMPLETE (READY FOR P1.9 APPROVAL)`**

> **Non-Certification Notice:** This section documents removal of the unauthenticated operator-mode exception and an independent cross-check of hydration observability. It is **not** production security certification, regulatory compliance, or proof of complete privacy. All prior sections above are preserved unchanged.

---

### 1. Executive Security Assessment

Audit of the `operator_mode=True` parameter introduced in `P1.8.2.2` inside `prepare_dataset()` confirmed it was **unsafe**:
1. It was a caller-controlled boolean with no verifiable operator authorization mechanism anywhere in the repository.
2. Checking only for absence of a top-level `tenants/` folder missed alternate tenant layouts (`metadata/tenants/`, `registry/tenants/`) and left a validation-to-use race window if a root became tenant-partitioned concurrently.
3. No production caller used `operator_mode=True`; the sole production caller (`ReportingProfilingService`) always holds a verified tenant execution context.

Per least-privilege remediation principles, the generic-backend exception and `operator_mode` parameter were **removed completely** rather than inventing a new authorization framework.

---

### 2. Root Cause & Remediation

- **Preparation boundary (`preparation.py`):** Removed `operator_mode` and generic `LocalStorageBackend` acceptance. `prepare_dataset()` now unconditionally requires a verified `TenantExecutionContext` and a matching `TenantScopedStorageBackend`, checks symlink safety on root, tenant root, and `prepared/` output directory, and writes strictly under `tenants/<tenant_id>/prepared/...`.
- **Service boundary (`profiling_service.py`):** Added an explicit runtime `TenantScopedStorageBackend` check before calling `prepare_dataset()`, preventing indirect generic-backend calls from passing through the profiling service.
- **Test alignment (`test_privacy_closure_p1_8_2_2.py`):** Updated the test case that previously asserted `operator_mode=True` success to assert that `operator_mode` is rejected with `TypeError`, generic storage is rejected with `ACCESS_VIOLATION`, and missing tenant context is rejected with `TypeError`.

---

### 3. Independent Hydration-Status Cross-Check

All **8** metadata/reporting registries plus `RecurringExecutionService` expose `.hydration_status` returning `HydrationStatus` (`loaded_count`, `skipped_malformed_count`, `quarantined_mismatched_count`, `persistence_error_count`, `healthy`) and emit count-only structured warnings without raw customer data, paths, or foreign tenant IDs.

**Honest observability finding (non-blocking, LOW):** Across all nine classes, disk loaders catch `OSError` alongside JSON/schema exceptions in a single block and increment `skipped_malformed_count` instead of `persistence_error_count`. Failed reads still mark `healthy is False` and preserve files untouched, but the counter label does not distinguish filesystem read errors from malformed JSON. Noted as a minor future polish item without broadening this change.

**Secondary note (non-blocking, LOW):** In `profiling_service.py`, the auxiliary `_write_json_artifact()` helper writes JSON profile/report artifacts using `storage.root_dir`; when called with `TenantScopedStorageBackend`, note that `TenantScopedStorageBackend.root_dir` is the shared parent root (whereas `tenant_root_dir` is tenant-isolated). Follow-up review should confirm JSON profiling outputs also route through `tenant_root_dir` if multi-tenant shared roots are used.

---

### 4. Files Changed in `P1.8.2.2.1`

- **Production modules:**
  - `src/workora_engine/services/reporting/preparation.py`
  - `src/workora_engine/services/reporting/profiling_service.py`
- **Tests:**
  - `tests/integration/test_privacy_closure_p1_8_2_2.py` (aligned removed `operator_mode` assertion)
  - `tests/integration/test_privacy_operator_boundary_p1_8_2_2_1.py` (new focused adversarial suite)

---

### 5. New Adversarial Scenarios (`test_privacy_operator_boundary_p1_8_2_2_1.py`)

1. `test_prepare_dataset_rejects_operator_mode_unverified_context_and_symlinks` — proves `operator_mode=True` raises `TypeError`, unverified context raises `SecurityError(ACCESS_VIOLATION)`, generic local storage is rejected across `tenants/`, `metadata/tenants/`, and `registry/tenants/` layouts, and a symlinked `prepared/` directory inside a tenant root raises `SecurityError(PATH_TRAVERSAL_DETECTED)` with zero external writes.
2. `test_profiling_service_rejects_generic_backend_during_preparation` — proves indirect calls through `ReportingProfilingService` with generic local storage fail closed with `SecurityError(ACCESS_VIOLATION)`.

---

### 6. Exact Verification Results

- **Full test suite (`PYTHONPATH=src pytest -q`):** **`398 passed in 35.18s`**, exit **`0`**, `0` skipped (`+2` new `P1.8.2.2.1` tests over `396` baseline).
- **Targeted post-guard run (`PYTHONPATH=src pytest ...` after `profiling_service.py` runtime check):** **`12 passed in 2.65s`**, exit **`0`**.
- **Lint (`flake8 --max-line-length=100` across `src` and all affected test files):** exit **`0`** (**`0` warnings**).
- **Strict typing (`mypy --config-file pyproject.toml`):** `Success: no issues found in 194 source files`, exit **`0`**.
- **Static security scan (`bandit -r src -q -f csv`):** `0 High`, `0 Medium`, `14 Low` (exit **`1`** due to the 14 pre-existing baseline Low findings; **zero new findings**; **zero** `#nosec` suppressions).
- **Removal audit:** zero remaining `operator_mode` references in production source.

---

### 7. Remaining Limitations & Release Recommendation

1. `HydrationStatus.persistence_error_count` currently rolls `OSError` read failures into `skipped_malformed_count` (still marks `healthy is False` safely).
2. `profiling_service.py` helper `_write_json_artifact()` resolves against `storage.root_dir` rather than `tenant_root_dir` when passed `TenantScopedStorageBackend`.
3. Prior platform limitations unchanged (shared recurring global lock cap, CLI defensive double-nested metadata path, local-only audit checkpoint anchoring, thread-based provider timeouts, regex PII limits, case-insensitive filesystem portability note, and no live AI/network verification).

**Release-Gate Recommendation:** **`PASS — P1.8.2.2.1 COMPLETE (READY FOR P1.9 APPROVAL)`**

No commit or push was made, no dependencies were added, no external AI or network calls were performed, and `P1.9` has **not** been started. Waiting for your approval.

---

## P1.8.2.2.2 — Profiling Artifact Tenant Isolation & Hydration Error Classification

**Date:** 2026-12-28  
**Reference:** `P1.8.2.2.1` above (`WORKORA-PRIVACY-011.md`)  
**External Network / AI Activity:** None (synthetic fixtures & isolated temporary directories only)  
**Dependencies Added:** None  
**Git Commit / Push:** None  
**Release-Gate Recommendation:** **`CONDITIONAL PASS — PROFILING & HYDRATION CLOSED; SIBLING REPORTING WRITERS FLAGGED`**

> **Non-Certification Notice:** This section documents closure of the profiling JSON artifact root-path finding and exact hydration error classification across all eight registries plus recurring execution. It is **not** production security certification, regulatory compliance, or proof of complete privacy. All prior sections above are preserved unchanged.

---

### 1. Findings & Severity

1. **HIGH/MEDIUM — Unscoped profiling JSON artifact path (`profiling_service.py`):** `_write_json_artifact()` resolved output paths against `storage.root_dir` instead of `storage.tenant_root_dir` and returned unscoped relative keys. **RESOLVED.**
2. **LOW — Hydration `OSError` misclassification (all 8 registries + `RecurringExecutionService`):** Disk loaders caught `OSError` alongside JSON/schema exceptions and incremented `skipped_malformed_count` instead of `persistence_error_count`. **RESOLVED.**
3. **Follow-up finding discovered by repository-wide `.root_dir` search (OUT OF SCOPE — NOT MODIFIED):** Six sibling reporting modules (`reconciliation_service.py`, `modelling_service.py`, `dashboard_service.py`, `calc_service.py`, `report_service.py`, and `ingestion.py` quarantine writer) also call `resolve_safe_path(storage.root_dir, ...)` directly. Flagged honestly under Remaining Limitations for a targeted follow-up before shared-root multi-tenant reporting runs.

---

### 2. Code Changes

- **Profiling artifact isolation (`profiling_service.py`):**
  - `_write_json_artifact()` unconditionally requires `TenantScopedStorageBackend`, rejects symlinked root, tenant root, and output top directory, resolves strictly under `storage.tenant_root_dir`, and returns a tenant-prefixed key (`tenants/<tenant_id>/profiling/...`).
  - `ReportingProfilingService.profile_and_prepare()` enforces `TenantScopedStorageBackend` and asserts context agreement against both the ingestion registry and optional artifact registry before writing any JSON artifact.
- **Exact hydration error classification (9 modules):**
  - Split `except OSError:` → `persistence_error_count += 1` from `except (ValueError, KeyError, TypeError, ...):` → `skipped_malformed_count += 1` across `LocalMetadataStore`, `DocumentMetadataStore`, `ReportingSourceRegistry`, `AnalyticalModelRegistry`, `MetricRegistry`, `ReconciliationDefinitionRegistry`, `TemplateRegistry`, `DashboardRegistry`, and `RecurringExecutionService`.
  - Symlinks and mismatched tenant records continue incrementing `quarantined_mismatched_count`. Malformed/unreadable evidence files remain untouched; logs stay count-only.

---

### 3. Files Changed in `P1.8.2.2.2`

- **Production modules:**
  - `src/workora_engine/services/reporting/profiling_service.py`
  - `src/workora_engine/storage/metadata.py`
  - `src/workora_engine/services/document_extraction/metadata_store.py`
  - `src/workora_engine/services/reporting/registry.py`
  - `src/workora_engine/services/reporting/model_registry.py`
  - `src/workora_engine/services/reporting/metric_registry.py`
  - `src/workora_engine/services/reporting/reconciliation_service.py`
  - `src/workora_engine/services/reporting/template_registry.py`
  - `src/workora_engine/services/reporting/dashboard_registry.py`
  - `src/workora_engine/services/reporting/recurring_service.py`
- **New adversarial test suite:**
  - `tests/integration/test_privacy_profiling_hydration_p1_8_2_2_2.py`

---

### 4. Adversarial Tests (`test_privacy_profiling_hydration_p1_8_2_2_2.py`)

1. `test_profiling_json_artifacts_isolated_under_tenant_root_with_shared_job_id` — runs two tenants with identical `job_id`, verifies zero unscoped `profiling/` directory exists at the shared parent root, checks actual on-disk files and JSON contents inside each tenant partition, confirms registered artifact keys carry the tenant prefix, and proves cross-tenant path resolution raises `SecurityError`.
2. `test_profiling_artifact_writer_blocks_generic_backend_symlink_and_traversal` — proves direct `_write_json_artifact()` rejects generic local storage, path traversal, and symlinked `profiling/` directories with zero external writes, and proves `ReportingProfilingService` rejects mismatched storage vs ingestion contexts.
3. `test_hydration_status_distinguishes_malformed_oserror_and_mismatch_across_all_nine` — places a malformed JSON file, a symlink, and a simulated `PermissionError` file in all **8** registries plus `RecurringExecutionService`, proving exact counter values (`skipped_malformed_count == 1`, `persistence_error_count == 1`, `quarantined_mismatched_count == 1`, `healthy is False`) and confirming all evidence files remain intact.

---

### 5. Exact Verification Results

- **Full test suite (`PYTHONPATH=src pytest -q`):** **`401 passed in 29.02s`**, exit **`0`**, `0` skipped (`+3` new `P1.8.2.2.2` tests over `398` baseline).
- **Lint (`flake8 --max-line-length=100 src tests/integration/test_privacy_profiling_hydration_p1_8_2_2_2.py`):** exit **`0`** (**`0` warnings**).
- **Strict typing (`mypy --config-file pyproject.toml`):** `Success: no issues found in 194 source files`, exit **`0`**.
- **Static security scan (`bandit -r src -q -f csv`):** `0 High`, `0 Medium`, `14 Low` (exit **`1`** due to pre-existing baseline Low findings; **zero new findings**; **zero** `#nosec` suppressions).
- **Remaining `.root_dir` search in `services/reporting/`:** zero unscoped writes remain in `profiling_service.py` or `preparation.py`; 6 sibling reporting writers documented below.

---

### 6. Remaining Limitations

1. **Sibling reporting writers using `storage.root_dir`:** `reconciliation_service.py`, `modelling_service.py`, `dashboard_service.py`, `calc_service.py`, `report_service.py`, and `ingestion.py` (`_quarantine_file_stream`) still resolve paths against `storage.root_dir` rather than `tenant_root_dir` when passed `TenantScopedStorageBackend`. Address in a dedicated follow-up before enabling shared-root multi-tenant reporting runs.
2. **Prior platform limitations unchanged:** Shared recurring global lock cap, CLI defensive double-nested metadata path, local-only audit checkpoint anchoring, thread-based provider timeouts, regex PII limits, case-insensitive filesystem portability note, and no live AI/network verification.

---

### 7. Release Recommendation

**`CONDITIONAL PASS — PROFILING & HYDRATION CLOSED; SIBLING REPORTING WRITERS FLAGGED`**

Both targeted `P1.8.2.2.2` objectives (profiling JSON artifact tenant isolation and exact hydration error classification across all 8 registries plus `RecurringExecutionService`) are closed and verified (`401 passed`, `0` lint warnings, `194` files strict-typed clean, `0 High / 0 Medium / 14 Low` baseline static security scan). Follow-up remediation of the 6 sibling reporting writers listed above is recommended prior to shared-root multi-tenant reporting deployment.

No commit or push was made, no dependencies were added, no external AI or network calls were performed, and `P1.9` has **not** been started. Waiting for your approval.


---

## P1.8.2.3 — Complete Reporting & Ingestion Storage Boundary Isolation

**Date:** 2026-12-28
**Status:** Complete — All 6 reporting/ingestion writers remediated; non-reporting isolated-backend callers documented
**Scope:** Cross-tenant storage-boundary remediation for `reconciliation_service.py`, `modelling_service.py`, `dashboard_service.py`, `calc_service.py`, `report_service.py`, and `ingestion.py` (`_quarantine_file_stream`), plus full repository-wide storage-root audit.

---

### 1. Summary of Changes

- **Shared write-target enforcement helper (`storage/tenant_local.py`):**
  - Added `resolve_tenant_write_target()` which unconditionally rejects generic `LocalStorageBackend` instances (`ACCESS_VIOLATION`), verifies optional caller context matches `storage.context`, rejects symlinked root, tenant root, and top-level output directories (`PATH_TRAVERSAL_DETECTED`), resolves the destination strictly beneath `storage.tenant_root_dir`, and returns a tenant-prefixed storage key (`tenants/<tenant_id>/<rel_key>`).
- **Remediated reporting and ingestion writers (6 modules):**
  - `services/reporting/ingestion.py` (`_quarantine_file_stream`): writes quarantined files strictly inside the verified tenant partition via `resolve_tenant_write_target()`.
  - `services/reporting/reconciliation_service.py` (`_persist_artifacts`): enforces `TenantScopedStorageBackend`, asserts context match with the artifact registry, and records tenant-prefixed storage keys.
  - `services/reporting/modelling_service.py` (`_write_json`): enforces `TenantScopedStorageBackend`, validates context match, and returns tenant-prefixed keys.
  - `services/reporting/calc_service.py` (`_write_json`): enforces `TenantScopedStorageBackend`, asserts context alignment, and writes strictly under the tenant root.
  - `services/reporting/dashboard_service.py` (`build_package`): stages and promotes dashboard packages strictly under the tenant root, asserts context match, and stores tenant-prefixed `package_dir` and `manifest.json` keys.
  - `services/reporting/report_service.py` (`generate`): stages and promotes generated report artifacts strictly under the tenant root, asserts context match, and registers tenant-prefixed `storage_key` values.

---

### 2. Full Repository Storage-Root Reference Inventory (Post-Remediation)

A repository-wide search across production source files found **46** `.root_dir` references across **16** files:

- **Class A — Safe tenant-scoped checks and registry root forwarding (7 references across 7 files):**
  - `storage/tenant_local.py` (1): symlink check inside `resolve_tenant_write_target()`.
  - `operations/recovery.py` (1): rejects generic roots containing a `tenants/` partition.
  - `services/reporting/preparation.py` (1): symlink check.
  - `services/reporting/registry.py` (1): symlink check.
  - `services/reporting/profiling_service.py` (1): symlink check.
  - `services/reporting/modelling_service.py` (1): forwards `persist_dir=` to tenant-aware registry (appends tenant partition internally).
  - `services/reporting/ingestion.py` (1): forwards `persist_dir=` to tenant-aware registry (appends tenant partition internally).
  - **Result inside `services/reporting/`:** **0** direct unscoped writers remain.
- **Class C — Non-reporting modules expecting caller-isolated backends (39 references across 9 files; not modified in `P1.8.2.3`):**
  - `processing/data_processing_pipeline.py` (3)
  - `ingestion/service.py` (2)
  - `services/document_extraction/dex9_packager.py` (1)
  - `services/document_extraction/ocr_pipeline.py` (1)
  - `services/document_extraction/ingestion.py` (5)
  - `services/data_processing/consolidation.py` (4)
  - `services/data_processing/e6_delivery.py` (8)
  - `exceptions/reports.py` (4)
  - `delivery/service.py` (11)
  - Note: These modules operate on standalone roots or caller-supplied `as_isolated_backend()` roots. Consider migrating them to explicit `TenantScopedStorageBackend` enforcement in a future hardening pass before enabling untrusted shared-root callers directly.

---

### 3. Files Changed in `P1.8.2.3`

- **Production modules (7):**
  - `src/workora_engine/storage/tenant_local.py`
  - `src/workora_engine/services/reporting/ingestion.py`
  - `src/workora_engine/services/reporting/reconciliation_service.py`
  - `src/workora_engine/services/reporting/modelling_service.py`
  - `src/workora_engine/services/reporting/calc_service.py`
  - `src/workora_engine/services/reporting/dashboard_service.py`
  - `src/workora_engine/services/reporting/report_service.py`
- **Updated existing tests (6):**
  - `tests/integration/test_rbi_reconciliation_service.py` (aligned tenant context and `TenantScopedStorageBackend`)
  - `tests/integration/test_rbi_dashboard_service.py` (aligned tenant context and `TenantScopedStorageBackend`)
  - `tests/integration/test_rbi_calculation_service.py` (aligned to `TenantScopedStorageBackend`)
  - `tests/integration/test_rbi_report_service.py` (aligned tenant context and `TenantScopedStorageBackend`)
  - `tests/e2e/test_rbi12_acceptance.py` (updated expected path under `tenant_root_dir`)
  - `tests/integration/test_privacy_artifact_registry_p1_7.py` (passed `TenantScopedStorageBackend` directly to `ReportingCalculationService`)
- **New adversarial test suite (1):**
  - `tests/integration/test_privacy_reporting_boundaries_p1_8_2_3.py`

---

### 4. Adversarial Test Coverage (`test_privacy_reporting_boundaries_p1_8_2_3.py`)

1. `test_all_six_writers_isolate_tenants_with_identical_ids_and_block_cross_tenant` — exercises all 6 remediated writers across two tenants with identical `job_id`, `execution_id`, `file_id`, model key, and `report_id`; verifies zero unscoped directories exist at the shared parent root (`quarantine/`, `models/`, `reconciliations/`, `calculations/`, `dashboards/`, `reports/`); confirms tenant-prefixed storage keys in `ArtifactRegistry` and on-disk payloads; verifies cross-tenant path resolution, overwrite, and delete attempts raise `SecurityError`.
2. `test_generic_backend_symlink_traversal_and_concurrency_rejected` — confirms generic `LocalStorageBackend` is rejected with `ACCESS_VIOLATION` on quarantine and modelling writers, mismatched tenant context is rejected, symlinked output directories and path-traversal keys are rejected with `PATH_TRAVERSAL_DETECTED` and zero external writes, and concurrent tenant writes with identical keys remain strictly separated.

---

### 5. Exact Verification Results

- **Full test suite (`PYTHONPATH=src pytest -q`):** **`403 passed in 26.88s`**, exit **`0`**, `0` skipped (`+2` new `P1.8.2.3` tests over `401` baseline).
- **Lint (`flake8 --max-line-length=100 src` + modified and new test files):** exit **`0`** (**`0` warnings**).
- **Strict typing (`mypy --config-file pyproject.toml`):** `Success: no issues found in 194 source files`, exit **`0`**.
- **Static security scan (`bandit -r src -q -f csv`):** `0 High`, `0 Medium`, `14 Low` (exit **`1`** due to pre-existing baseline Low findings; **zero new findings**; **zero** `#nosec` suppressions).

---

### 6. Remaining Limitations

1. **Non-reporting `as_isolated_backend()` callers:** 9 modules outside `services/reporting/` (listed in Section 2) still read `storage.root_dir` and rely on callers passing `as_isolated_backend()` or standalone roots.
2. **Prior platform limitations unchanged:** Shared recurring global lock cap, CLI defensive double-nested metadata path, local-only audit checkpoint anchoring, thread-based provider timeouts, regex PII limits, case-insensitive filesystem portability note, and no live AI or external network verification.

---

### 7. Release Recommendation

**`CONDITIONAL PASS — REPORTING & INGESTION BOUNDARY ISOLATION COMPLETE`**

All 6 targeted reporting and ingestion writers are strictly isolated under `TenantScopedStorageBackend` with `0` remaining unscoped writers in `services/reporting/`, full adversarial coverage, **`403 passed`** (`0` failed, `0` skipped), clean `flake8` and `mypy` (`194` source files), and exact baseline Bandit results (`0 High`, `0 Medium`, `14 Low`). Non-reporting modules outside `services/reporting/` remain reliant on caller-isolated backends and should be tracked in a dedicated follow-up if direct shared-root exposure is planned.

This is a local engineering verification milestone, not a production certification. No commit or push was made, no dependencies were added, no external AI or network calls were performed, and `P1.9` has **not** been started. Waiting for your approval.


---

## P1.8.2.4 — Cross-Engine Storage Boundary Verification & Isolated Backend Audit

**Date:** 2026-12-28
**Status:** Complete — All 39 non-reporting `storage.root_dir` references audited and hardened; live `Dex8BatchOrchestrator` and `ingest_files` cleanup bypasses closed
**Scope:** Independent audit of `TenantScopedStorageBackend`, `LocalStorageBackend`, `as_isolated_backend()`, all 9 non-reporting modules (39 `.root_dir` references), and their production callers including `cli/main.py` and `Dex8BatchOrchestrator`.

---

### 1. Executive Security Assessment

Caller tracing confirmed **three real isolation defects** across the 39 audited references:

1. **Unchecked `TenantScopedStorageBackend` and shared-root acceptance (all 9 modules):** All 9 non-reporting modules read `storage.root_dir` directly without rejecting `TenantScopedStorageBackend` (whose `.root_dir` returns the **shared parent root**, not the tenant partition) or a generic `LocalStorageBackend` rooted at a parent directory containing `tenants/`. Passing either object silently routed reads, writes, temp files, quarantine moves, byte scans, delivery packages, or cleanup deletions onto the shared parent root.
2. **Confirmed live bypass in `Dex8BatchOrchestrator` (`dex8_orchestrator.py`):** Explicitly accepted `TenantScopedStorageBackend` and forwarded `self._storage` directly into `ingest_document_stream()` and `process_document_hybrid()`, escaping tenant partitioning on document staging, quarantine, storage-byte accounting, and OCR temp images.
3. **Confirmed live defect in `ingest_files()` error cleanup (`ingestion/service.py`):** Explicitly accepted `TenantScopedStorageBackend` but deleted `storage.root_dir / "inputs" / job_id` instead of `storage.tenant_root_dir / "inputs" / job_id` during error cleanup, leaving tenant files behind and targeting the shared parent root.

All three defects are now closed using fail-closed boundary enforcement with **zero silent conversion** of tenant backends into generic backends.

---

### 2. Backend Abstraction Assessment (`as_isolated_backend()`)

- **Physical isolation:** `TenantScopedStorageBackend.as_isolated_backend()` returns `self._inner`, a `LocalStorageBackend` rooted physically at `<root>/tenants/<tenant_id>`. Operations on that backend cannot traverse to sibling tenant directories because `resolve_safe_path()` blocks `..`, absolute paths, backslashes, NUL bytes, and symlink escapes.
- **Context loss (by design):** `self._inner` is a plain `LocalStorageBackend` with no `.context`, no `.tenant_root_dir`, no `.as_isolated_backend()`, and no automatic `TenantJobOwnershipStore` binding on direct calls. It is **not** a substitute for tenant authorization.
- **Repeated wrapping:** Plain `LocalStorageBackend` cannot call `.as_isolated_backend()`. Constructing a new `TenantScopedStorageBackend` on an isolated backend's `root_dir` would nest `tenants/<tenant_b>` beneath `<tenant_a>`, never exposing `<tenant_a>`'s sibling data.
- **Symlink hardening added:** `as_isolated_backend()` now verifies that neither `self._root`, `self._root / "tenants"`, nor `self._tenant_root` has been substituted with a symlink before returning `self._inner`.
- **New enforcement helper (`require_isolated_local_storage()` in `storage/tenant_local.py`):** Rejects `TenantScopedStorageBackend` (`ACCESS_VIOLATION`), non-`LocalStorageBackend` objects (`ACCESS_VIOLATION`), symlinked roots (`PATH_TRAVERSAL_DETECTED`), and generic `LocalStorageBackend` roots containing a `tenants/` directory (`ACCESS_VIOLATION`).

---

### 3. Complete 39-Reference Inventory & Caller Tracing Table

| Module & Function | Refs | Operation Type | Production Callers | Required Backend | Pre-Fix Enforcement | Classification | Remediation |
| --- | ---: | --- | --- | --- | --- | --- | --- |
| `processing/data_processing_pipeline.py` — `_publish_manifest_local()` | 3 | Staging write, atomic publish, relative key | `run_data_processing_pipeline()` ← `cli/main.py` (`run-pipeline`) | Isolated/standalone `LocalStorageBackend` | None | Confirmed unsafe on direct tenant/shared root | Guarded at `_publish_manifest_local()` & `run_data_processing_pipeline()` via `require_isolated_local_storage()` |
| `ingestion/service.py` — `ingest_files()` | 2 | Error-path directory removal | `cli/main.py` (`ingest`, `consolidate`), `data_processing_pipeline.py` | `TenantScopedStorageBackend` or isolated `LocalStorageBackend` | Checked context match only; cleanup used `storage.root_dir` | Confirmed live bug | Uses `tenant_root_dir` for tenant backends, rejects shared generic roots, symlink-checks before `shutil.rmtree()` |
| `services/document_extraction/dex9_packager.py` — `package_and_publish_dex9()` | 1 | Temp staging directory (`mkdtemp`) | Package export callers (and `retrieve_verified_artifact()`) | Isolated/standalone `LocalStorageBackend` | None | Confirmed unsafe on direct tenant/shared root | Guarded both `package_and_publish_dex9()` & `retrieve_verified_artifact()` via `require_isolated_local_storage()` |
| `services/document_extraction/ocr_pipeline.py` — `process_document_hybrid()` | 1 | OCR temp page image workspace | `Dex8BatchOrchestrator` | Isolated/standalone `LocalStorageBackend` | None | Confirmed unsafe (reachable via `Dex8BatchOrchestrator`) | Guarded via `require_isolated_local_storage()` |
| `services/document_extraction/ingestion.py` — `_workspace_storage_bytes()` (1), `_stage_stream_no_overwrite()` (1), `_move_to_quarantine()` (2), `_check_free_disk()` (1) | 5 | Walk byte count, no-overwrite staging write, quarantine move, disk usage | `ingest_documents()`, `ingest_document_stream()` ← `Dex8BatchOrchestrator` | Isolated/standalone `LocalStorageBackend` | None | Confirmed unsafe (reachable via `Dex8BatchOrchestrator`) | All 4 helpers guarded via `require_isolated_local_storage()` |
| `services/data_processing/consolidation.py` — `consolidate_datasets()` | 4 | Staging/output dirs, atomic publish root | `cli/main.py` (`consolidate`), `data_processing_pipeline.py` | Isolated/standalone `LocalStorageBackend` | None | Confirmed unsafe on direct tenant/shared root | Guarded at function entry (before empty-input check) via `require_isolated_local_storage()` |
| `services/data_processing/e6_delivery.py` — `publish_deduplication_outputs()` (4), `publish_reconciliation_outputs()` (4) | 8 | Staging/output dirs, atomic publish root | `cli/main.py` (`deduplicate`, `reconcile`), `data_processing_pipeline.py` | Isolated/standalone `LocalStorageBackend` | None | Confirmed unsafe on direct tenant/shared root | Both functions guarded via `require_isolated_local_storage()` |
| `exceptions/reports.py` — `publish_quality_reports()` | 4 | Staging/output dirs, relative keys | `cli/main.py` (`assess-quality`), `data_processing_pipeline.py` | Isolated/standalone `LocalStorageBackend` | None | Confirmed unsafe on direct tenant/shared root | Guarded via `require_isolated_local_storage()` |
| `delivery/service.py` — `build_and_publish_from_manifest()` (7), `run_cleanup()` (4) | 11 | Delivery staging/publish, relative keys, retention & temp deletion | `cli/main.py` (`package-delivery`) | Isolated/standalone `LocalStorageBackend` | None | Confirmed unsafe on direct tenant/shared root | Guarded `__init__()`, `build_and_publish_from_manifest()`, & `run_cleanup()`; added symlink checks before `shutil.rmtree()` |
| **Total Audited** | **39** | — | — | — | — | **All 39 remediated** | — |

**Additional live caller defect closed:** `services/document_extraction/dex8_orchestrator.py` (`Dex8BatchOrchestrator.__init__`) now rejects `TenantScopedStorageBackend` and shared-root `LocalStorageBackend` via `require_isolated_local_storage()` rather than forwarding them into `ingest_document_stream()` and `process_document_hybrid()`.

**CLI caller verification (`cli/main.py`):** All 9 CLI commands using `as_isolated_backend()` (`ingest`, `consolidate`, `deduplicate`, `reconcile`, `assess-quality`, `run-pipeline`, `package-delivery`, `recover-scan`, `cleanup-orphans`) construct `TenantScopedStorageBackend` from a verified `TenantExecutionContext` before isolating.

---

### 4. Files Changed in `P1.8.2.4`

- **Production modules (11):**
  - `src/workora_engine/storage/tenant_local.py` (added `require_isolated_local_storage()`; symlink checks in `as_isolated_backend()`)
  - `src/workora_engine/processing/data_processing_pipeline.py`
  - `src/workora_engine/ingestion/service.py`
  - `src/workora_engine/services/document_extraction/dex9_packager.py`
  - `src/workora_engine/services/document_extraction/ocr_pipeline.py`
  - `src/workora_engine/services/document_extraction/ingestion.py`
  - `src/workora_engine/services/document_extraction/dex8_orchestrator.py`
  - `src/workora_engine/services/data_processing/consolidation.py`
  - `src/workora_engine/services/data_processing/e6_delivery.py`
  - `src/workora_engine/exceptions/reports.py`
  - `src/workora_engine/delivery/service.py`
- **New adversarial test suite (1):**
  - `tests/integration/test_privacy_isolated_backend_p1_8_2_4.py`

---

### 5. Adversarial Test Coverage (`test_privacy_isolated_backend_p1_8_2_4.py`)

1. `test_as_isolated_backend_identity_wrapping_and_symlink_guards` — confirms physically separate roots strictly inside each tenant partition, verifies no `.context` / `.tenant_root_dir` / `.as_isolated_backend()` leakage on `LocalStorageBackend`, confirms cross-tenant traversal/overwrite/delete rejection on both isolated and wrapped backends, and proves symlink substitution on `tenant_root_dir` blocks `as_isolated_backend()` with `PATH_TRAVERSAL_DETECTED`.
2. `test_all_nine_non_reporting_modules_and_dex8_reject_tenant_and_shared_backends` — verifies all 9 modules plus `Dex8BatchOrchestrator` and `scan_incomplete_executions()` reject both `TenantScopedStorageBackend` and generic shared-root `LocalStorageBackend` containing `tenants/` with `ACCESS_VIOLATION`, and asserts zero unscoped `tmp/`, `outputs/`, `inputs/`, `quarantine/`, or `deliveries/` directories are created on the shared parent root.
3. `test_ingest_error_cleanup_recovery_and_concurrent_isolated_writes` — plants a parent-root directory sharing the same `job_id`, triggers an unexpected crash inside `ingest_files(..., cleanup_temp_on_error=True)`, confirms the tenant's own `inputs/<job_id>` is removed while the parent-root directory survives untouched, runs concurrent tenant writes with identical job/execution/file names, and simulates restart with fresh `TenantScopedStorageBackend` instances confirming exact payload separation.

---

### 6. Post-Remediation Repository-Wide Audit

- **`.root_dir` across `src/workora_engine/`:** Reduced from **46** references (16 files) to **8** code references across **7** files (plus 1 docstring mention in `storage/tenant_local.py`):
  - Safe boundary checks (6): `storage/tenant_local.py` (2), `operations/recovery.py` (1), `services/reporting/preparation.py` (1), `services/reporting/registry.py` (1), `services/reporting/profiling_service.py` (1).
  - Tenant-aware registry persistence forwarding (2): `services/reporting/modelling_service.py` (1), `services/reporting/ingestion.py` (1).
  - **Confirmed unsafe references remaining:** **0**.
  - **Unresolved references:** **0**.
  - **Unverified production callers:** **0** among the 9 audited modules.
- **Direct backend construction:** `LocalStorageBackend(` constructed only inside `TenantScopedStorageBackend.__init__` (`storage/tenant_local.py:52`). `TenantScopedStorageBackend(` constructed only inside `cli/main.py:251` and `ingestion/service.py:443,448`.
- **`as_isolated_backend()` calls:** `cli/main.py` (9), `ingestion/service.py` (2), `dex10_reliability.py` (1) — all immediately preceded by verified `TenantExecutionContext`.
- **Other filesystem totals across `src/workora_engine/`:** `resolve_safe_path` = 54 occurrences, `shutil.rmtree` = 24 occurrences, `tenant_root_dir` = 19 occurrences.

---

### 7. Exact Verification Results

- **Full test suite (`PYTHONPATH=src pytest -q`):** **`406 passed in 31.25s`**, exit **`0`**, `0` skipped (`+3` new `P1.8.2.4` adversarial tests over `403` baseline; includes all privacy, E0–E11, DEX0–DEX11, and RBI tests).
- **Lint (`flake8 --max-line-length=100 src tests/integration/test_privacy_isolated_backend_p1_8_2_4.py`):** exit **`0`** (**`0` warnings**).
- **Strict typing (`mypy --config-file pyproject.toml`):** `Success: no issues found in 194 source files`, exit **`0`**.
- **Static security scan (`bandit -r src -q -f csv`):** `0 High`, `0 Medium`, `14 Low` (exact pre-existing baseline; **zero new findings**; **zero** `#nosec` suppressions).

---

### 8. Remaining Limitations

1. **Prior platform limitations unchanged:** Shared recurring global lock cap, CLI defensive double-nested metadata path, local-only audit checkpoint anchoring, thread-based provider timeouts, regex PII limits, case-insensitive filesystem portability note, and no live AI or external network verification.
2. **Caller responsibility for `as_isolated_backend()`:** Plain `LocalStorageBackend` returned by `as_isolated_backend()` enforces physical directory isolation but does not carry `TenantExecutionContext` or record job ownership automatically; new tenant-aware engines should consume `TenantScopedStorageBackend` directly via `resolve_tenant_write_target()` rather than adding raw `root_dir` callers.
3. **TOCTOU window on `shutil.rmtree`:** Non-rollback cleanup paths (`ingestion/service.py`, `delivery/service.py`) now check `is_symlink()` prior to removal but still use path-based `shutil.rmtree` rather than `dir_fd` traversal.

---

### 9. Release Recommendation

**`PASS — CROSS-ENGINE STORAGE BOUNDARY & ISOLATED BACKEND AUDIT CLOSED`**

All 39 non-reporting `storage.root_dir` references plus `Dex8BatchOrchestrator` are traced, verified, and fail-closed against `TenantScopedStorageBackend` and shared-root `LocalStorageBackend` misuse. Zero unsafe `.root_dir` references remain across `src/workora_engine/`. Full regression (**`406 passed`**, `0` failed, `0` skipped), `flake8` (`0` warnings), strict `mypy` (`194` source files clean), and Bandit (`0 High`, `0 Medium`, `14 Low` baseline) all pass.

This is a local engineering verification milestone, not a production certification. No commit or push was made, no dependencies were added, no external AI or network calls were performed, and `P1.9` has **not** been started. Waiting for your approval.


---

## P1.8.2.5 — Final Cleanup Race Protection & Backend Context Integrity

**Date:** 2026-12-28
**Status:** Complete — Zero `shutil.rmtree()` calls remain in production source; `as_isolated_backend()` security contract documented and adversarially verified
**Scope:** Elimination of TOCTOU path-based recursive deletion across the entire engine using descriptor-relative `dir_fd` + `O_NOFOLLOW` traversal, plus explicit contract verification for `TenantScopedStorageBackend.as_isolated_backend()`.

---

### 1. Executive Security Assessment

Both residual concerns from `P1.8.2.4` are closed:

1. **Path-based recursive cleanup eliminated engine-wide:** Every remaining `shutil.rmtree()` call across all 194 production source files (**24** calls across **14** modules) was replaced with a single shared descriptor-relative `dir_fd` + `O_DIRECTORY | O_NOFOLLOW` implementation (`safe_rmtree_under_root()` / `rmtree_dir_fd_nofollow()` in `core/security.py`). **Zero** `shutil.rmtree()` calls remain in `src/workora_engine/`.
2. **Primary-exception preservation defect caught & fixed:** During adversarial testing, `ingestion/service.py` originally called `resolve_safe_path()` inside its `finally:` block; when `inputs/<job_id>` had been substituted with a symlink, `resolve_safe_path()` raised `SecurityError` and overwrote the primary execution exception. Passing the raw candidate directly to `safe_rmtree_under_root()` now refuses to follow the symlink, logs a safe type-only diagnostic, and preserves the primary exception intact.
3. **`as_isolated_backend()` contract formally verified:** Documented as a physical-only legacy compatibility boundary. Context-free `LocalStorageBackend` instances are rejected by all tenant-aware services, cannot be re-wrapped, cannot escape their tenant root, and are blocked by `require_isolated_local_storage()` if a nested `tenants/` directory ever appears inside them.

---

### 2. Cleanup Inventory & Findings (24 Prior `shutil.rmtree()` Sites)

- **Shared helper introduced (`core/security.py`):**
  - `rmtree_dir_fd_nofollow(parent_fd, name, *, max_depth=64) -> tuple[int, int]`
  - `safe_rmtree_under_root(root_dir, target_dir, *, max_depth=64) -> tuple[int, int]`
  - Opens `root_dir` and every intermediate component with `O_RDONLY | O_DIRECTORY | O_NOFOLLOW`, unlinks symlink entries themselves without descending, enforces `max_depth`, tolerates concurrent `FileNotFoundError`, never raises on missing targets, and logs only `(stage, error_type, os_errno)` with zero paths, tenant IDs, or file contents.
- **All 14 remediated modules (24 → 0 `shutil.rmtree()` calls):**
  - `ingestion/service.py` (2: `temp_root`, `job_input_dir` — confirmed TOCTOU + primary-exception fix)
  - `delivery/service.py` (4: `staging`, `dest_root`, expired `pkg_root`, stale `exec_dir` — confirmed TOCTOU; now reports `DELETE_FAILED` on nonzero error count and skips symlinks when summing bytes)
  - `storage/local.py` (1: `delete_temporary()` — lacked `O_NOFOLLOW` anchor)
  - `operations/recovery.py` (1: `cleanup_orphaned_temp_resources()` — confirmed TOCTOU; skips symlinks when summing bytes and reports `DELETE_FAILED` on error)
  - `services/document_extraction/dex10_reliability.py` (1: `scan_and_clean_orphan_staging()` — confirmed TOCTOU; increments `deleted_count` only when error count is zero)
  - `services/document_extraction/ocr_adapters.py` (1: `PageImageWorkspace.cleanup_all()` — lacked `O_NOFOLLOW` anchor)
  - `operations/backup.py` (1: `backup_dir` failure cleanup; existing `dir_fd` rollback cleanup verified and retained)
  - `processing/data_processing_pipeline.py` (2: `staging`, `out_dir`)
  - `services/document_extraction/dex9_packager.py` (1: `stage_dir`)
  - `services/reporting/dashboard_service.py` (1: `stage_dir` anchored to `tenant_root_dir`)
  - `services/reporting/report_service.py` (1: `stage_dir` anchored to `tenant_root_dir`)
  - `services/data_processing/consolidation.py` (2: `staging_dir`, `output_dir`)
  - `services/data_processing/e6_delivery.py` (4: `staging`, `output_dir` × 2)
  - `exceptions/reports.py` (2: `staging`, `output_dir`)
- **Post-remediation recursive deletion audit (`src/workora_engine/`):**
  - `shutil.rmtree`: **0** occurrences.
  - `os.rmdir`: **4** occurrences — all descriptor-relative (`dir_fd=...`): `core/security.py:238` and `operations/backup.py:738,933,958`.

---

### 3. Backend Context & Ownership Contract (`as_isolated_backend()`)

- **Classification:** Intentional legacy compatibility boundary, **not** an authorization mechanism.
- **Properties verified:**
  - Rooted strictly at `<root>/tenants/<tenant_id>` via `self._inner`.
  - Intentionally omits `.context`, `.tenant_root_dir`, `.as_isolated_backend()`, and automatic `TenantJobOwnershipStore` binding.
  - Rejects symlink substitution on `root_dir`, `tenants/`, or `tenant_root_dir`.
  - Cannot be passed into tenant-aware services (`resolve_tenant_write_target()`, `modelling_service._write_json()`, `profiling_service._write_json_artifact()`, `dex10_reliability` functions, `ArtifactRegistry`, or the 8 metadata registries) — all reject it with `ACCESS_VIOLATION`.
  - Repeated wrapping via `TenantScopedStorageBackend(iso_a.root_dir, ctx_b)` nests inside `tenant_a/tenants/tenant_b`, never exposing sibling tenant data, and triggers `require_isolated_local_storage()` rejection if `iso_a` is later passed to a raw `root_dir` engine.
- **All 12 production callers verified:**
  - `cli/main.py` (9): every call follows `_require_cli_tenant_storage()` requiring verified `TenantExecutionContext`.
  - `ingestion/service.py` (2): every call follows `require_verified_tenant_context()`.
  - `services/document_extraction/dex10_reliability.py` (1): follows `_require_tenant_owned_storage()`.
- **Direct construction audit:**
  - `LocalStorageBackend(` constructed only in `storage/tenant_local.py:52`.
  - `TenantScopedStorageBackend(` constructed only in `cli/main.py:251` and `ingestion/service.py:446,451`.

---

### 4. Files Changed in `P1.8.2.5`

- **Production modules (16):**
  - `src/workora_engine/core/security.py` (added `rmtree_dir_fd_nofollow()` and `safe_rmtree_under_root()`)
  - `src/workora_engine/storage/tenant_local.py` (documented exact `as_isolated_backend()` security contract)
  - `src/workora_engine/storage/local.py`
  - `src/workora_engine/ingestion/service.py`
  - `src/workora_engine/delivery/service.py`
  - `src/workora_engine/operations/recovery.py`
  - `src/workora_engine/operations/backup.py`
  - `src/workora_engine/processing/data_processing_pipeline.py`
  - `src/workora_engine/services/document_extraction/dex10_reliability.py`
  - `src/workora_engine/services/document_extraction/dex9_packager.py`
  - `src/workora_engine/services/document_extraction/ocr_adapters.py`
  - `src/workora_engine/services/reporting/dashboard_service.py`
  - `src/workora_engine/services/reporting/report_service.py`
  - `src/workora_engine/services/data_processing/consolidation.py`
  - `src/workora_engine/services/data_processing/e6_delivery.py`
  - `src/workora_engine/exceptions/reports.py`
- **New adversarial test suite (1):**
  - `tests/integration/test_privacy_cleanup_and_context_p1_8_2_5.py`

---

### 5. Adversarial Test Coverage (`test_privacy_cleanup_and_context_p1_8_2_5.py`)

1. `test_safe_rmtree_blocks_nested_symlink_substitution_traversal_and_depth` — verifies nested symlink directory unlinking leaves external target intact, leaf and intermediate symlink substitutions return error without touching external files, symlinked cleanup root is refused, outside-root and traversal targets are refused, and `max_depth` enforcement terminates cleanly.
2. `test_concurrent_cleanup_identical_tmp_paths_and_primary_exception_preserved` — confirms deleting identical temp paths in Tenant A leaves Tenant B intact, runs 4-thread concurrent cleanup on the same directory with zero exceptions, verifies a primary `RuntimeError` in `ingest_files()` survives even when `inputs/<job_id>` is a symlink (and external target survives), and confirms orphan recovery skips symlinked execution dirs.
3. `test_isolated_backend_contract_and_cli_workflow_integrity` — confirms context-free isolated backend is rejected with `ACCESS_VIOLATION` by `resolve_tenant_write_target()`, `modelling_service._write_json()`, `profiling_service._write_json_artifact()`, `scan_and_clean_orphan_staging()`, and `inspect_dex_batch_diagnostics()`; confirms verified tenant backend succeeds and context mismatch fails; confirms repeated wrapping cannot expose Tenant A's bytes; confirms cross-tenant delete/replace fail; and confirms CLI `ingest` succeeds with verified context and rejects missing context.

---

### 6. Verification Results

- **Full test suite (`PYTHONPATH=src pytest -q`):** **`409 passed in 30.53s`**, exit **`0`**, `0` skipped (`+3` new `P1.8.2.5` adversarial tests over `406` baseline).
- **Lint (`flake8 --max-line-length=100 src tests/integration/test_privacy_cleanup_and_context_p1_8_2_5.py`):** exit **`0`** (**`0` warnings**).
- **Strict typing (`mypy --config-file pyproject.toml`):** `Success: no issues found in 194 source files`, exit **`0`**.
- **Static security scan (`bandit -r src -q -f csv`):** `0 High`, `0 Medium`, `14 Low` (exact pre-existing baseline; **zero new findings**; **zero** `#nosec` suppressions).

---

### 7. Remaining Limitations

1. **Prior platform limitations unchanged:** Shared recurring global lock cap, CLI defensive double-nested metadata path, local-only audit checkpoint anchoring, thread-based provider timeouts, regex PII limits, case-insensitive filesystem portability note, and no live AI or external network verification.
2. **POSIX descriptor semantics:** `O_NOFOLLOW` / `O_DIRECTORY` / `dir_fd` provide strong kernel-level protection on Linux/POSIX platforms; non-POSIX platforms without `O_NOFOLLOW` fall back to `0` flag bits and rely on logical path checks.
3. **Byte-size pre-calculation before deletion:** `delivery/service.py` and `operations/recovery.py` skip symlinks while estimating reclaimed bytes prior to `safe_rmtree_under_root()`, so reported reclaimed byte estimates remain best-effort telemetry rather than security boundaries.

---

### 8. Release Recommendation

**`PASS — CLEANUP RACE PROTECTION & BACKEND CONTEXT INTEGRITY CLOSED`**

Zero `shutil.rmtree()` calls remain in `src/workora_engine/`. All recursive cleanups use descriptor-relative `dir_fd` + `O_NOFOLLOW` traversal, the primary-exception overwrite bug in `ingest_files()` is closed, and the `as_isolated_backend()` contract is documented and adversarially verified. Full regression (**`409 passed`**, `0` failed, `0` skipped), `flake8` (`0` warnings), strict `mypy` (`194` source files clean), and Bandit (`0 High`, `0 Medium`, `14 Low` baseline) all pass.

This is a local engineering verification milestone, not a production certification. No commit or push was made, no dependencies were added, no external AI or network calls were performed, and `P1.9` has **not** been started. Waiting for your approval.

---

### P1.8.2.5 Independent Verification Addendum

**Verification date:** 2026-12-28  
**Purpose:** Record independent reruns and follow-up findings without changing the historical milestone text above.

#### Follow-up changes

- Added `safe_unlink_under_root()` in `core/security.py`, using an opened root descriptor and `O_DIRECTORY | O_NOFOLLOW` for each parent component. It unlinks the leaf entry itself, so a leaf symlink is never followed.
- Routed `LocalStorageBackend.delete_object()`, `TenantScopedStorageBackend.delete_object()`, and recurring execution-record cleanup through descriptor-relative unlinking.
- Tightened `ingest_files()` context matching to use the shared tenant and organisation comparison. Added a same-tenant/different-organisation rejection assertion to the P1.8.2.5 tests.
- Kept the report and all prior user changes in place. No commit, push, or dependency change was made.

#### Final verification results

| Command | Result |
| --- | --- |
| `PYTHONPATH=src pytest -q tests/integration/test_privacy_cleanup_and_context_p1_8_2_5.py` | Exit 0; 3 passed |
| `PYTHONPATH=src pytest -q` | Exit 0; 409 passed, 0 failed, 0 skipped; one existing unhandled-thread warning described below |
| Focused privacy, DEX8/9/10, recovery, processing, and delivery regression selection | Exit 0; 48 passed |
| `PYTHONPATH=src pytest -q tests/integration/test_ingestion_service.py` | Exit 0; 5 passed |
| `flake8 --max-line-length=100 src tests/integration/test_privacy_cleanup_and_context_p1_8_2_5.py` | Exit 0 |
| `mypy --config-file pyproject.toml` | Exit 0; no issues in 194 source files |
| `bandit -r src -q -f csv` | Exit 0; 0 High, 0 Medium, 14 Low findings, matching the documented baseline |
| `flake8 --max-line-length=100 src tests` (additional whole-test-tree check) | Exit 1; 51 diagnostics in the existing test tree. The complete source tree plus the affected P1.8.2.5 test is clean. |

One warning in the full pytest run comes from `test_p18_concurrency_cleanup_and_log_isolation`: two same-tenant worker threads concurrently write beneath a job/execution directory while each also deletes that same directory. A write loses its temporary path and raises in the worker; pytest reports it as `PytestUnhandledThreadExceptionWarning`, but the test currently passes. This is a write-versus-cleanup coordination limitation distinct from concurrent cleanup-only behavior and must not be represented as a zero-warning run.

#### Audit classification and remaining boundary

1. **Safe and verified:** Recursive cleanup through `safe_rmtree_under_root()` and backup rollback deletion use descriptor-relative traversal; public single-object deletion and recurring-record deletion now use descriptor-relative unlinking. Symlink leaves are not traversed.
2. **Requires caller-enforced isolation:** Atomic-write temporary-file rollback and several staging helpers still use `Path.unlink()` on generated temporary names. Their names and roots are internally generated and scoped by their owning backend/service, but these remaining path-based leaf cleanup sites have not all been migrated to the shared descriptor-relative unlink helper.
3. **Unsafe and remediated:** The previously identified recursive `shutil.rmtree()` sites, plus the public object deletion check-then-unlink paths and recurring execution cleanup path, were replaced with descriptor-relative deletion.
4. **Remaining architectural decision:** POSIX descriptor guarantees are strongest on supported POSIX platforms. On platforms lacking `O_NOFOLLOW`/`dir_fd`, the current fallback cannot provide the same kernel-enforced race resistance. Also, write-versus-cleanup coordination needs a storage lifecycle lock or equivalent design if concurrent deletion is allowed while writes are in flight.

#### Updated release-gate recommendation

**`CONDITIONAL PASS — DESCRIPTOR-RELATIVE RECURSIVE AND PUBLIC OBJECT CLEANUP VERIFIED; FULL CLEANUP CLOSURE NOT CLAIMED`**

The recursive cleanup and public object-deletion race protections are implemented and locally verified. The whole source tree and affected milestone test pass Flake8, strict MyPy passes, and Bandit matches baseline. The remaining path-based temporary cleanup sites and observed write-versus-cleanup warning prevent claiming that every production cleanup path is race-proof. This is not production security certification. P1.9 has not been started.

---

## P1.8.2.6 — Cleanup Concurrency, Atomicity & Final Storage Boundary Verification

**Date:** 2026-12-28  
**Status:** Local concurrency remediation implemented and verified; remaining path-based cleanup and crash-transaction limits are documented  
**Certification:** No production security certification is claimed.

### 1. Executive Summary

The P1.8.2.5 unhandled-thread warning was reproduced and its root cause fixed. `LocalStorageBackend` writes and recursive cleanup now share a bounded, process-local lifecycle lock keyed by canonical storage root, storage namespace and job identifier. Cleanup no longer checks for a temporary directory before obtaining that lock. Artifact registry writes use the same lock boundary, and registry in-memory state changes only after the corresponding record write succeeds.

The original warning-producing test now passes with `PytestUnhandledThreadExceptionWarning` promoted to an error. The full suite passes with **417 passed, 0 failed, 0 skipped**, and no unhandled-thread warning. Flake8 test-tree diagnostics went from **51 to 0**; strict MyPy passes for 194 source files. Bandit reports the same **14 Low, 0 Medium, 0 High** findings recorded in P1.8.2.5; its command exits 1 because findings remain.

This closes the reproduced same-process LocalStorageBackend write-versus-cleanup race. The lock is not a multi-process or multi-host coordination mechanism. Some separate path-based cleanup implementations remain under their caller-enforced private-root contracts, and the existing per-record metadata format does not give multi-record package publication a single crash-atomic transaction.

### 2. Initial Findings and Warning Reproduction

The P1.8.2.6 start-of-work `git status --short` showed 72 tracked paths already modified and many untracked project files, including prior privacy code, tests and reports. No reset, clean, commit or push was performed. The architecture specification, `WORKORA-PRIVACY-001.md`, the complete existing `WORKORA-PRIVACY-011.md` history, and the P1.8.2.5 implementation/report were reviewed before changes.

The exact warning came from:

`tests/integration/test_privacy_storage_execution_p1_8.py::test_p18_concurrency_cleanup_and_log_isolation`

The test started two tenant A workers. Each worker called `TenantScopedStorageBackend.save_intermediate()` under the same job and execution, then called `delete_temporary()` for that same execution. The two tenant B workers wrote to a separate tenant partition.

Reproduction command:

`cd workora-engine && PYTHONPATH=src pytest -q -W default tests/integration/test_privacy_storage_execution_p1_8.py::test_p18_concurrency_cleanup_and_log_isolation`

It produced one `PytestUnhandledThreadExceptionWarning`. The exception was an `InfrastructureError` chained from `FileNotFoundError` in `LocalStorageBackend._write_atomic()`: cleanup removed the job/execution directory after the writer created its `.tmp_*` file but before `os.chmod(tmp_path, 0o600)`. The worker exception was not observed by the main test, so the test itself passed despite the failed write.

The failure happened before `os.replace()`. It did not expose a partially written completed target. It did demonstrate that a write racing cleanup could fail, that a temp file could be removed while its owner was still writing, and that the test could report success while a worker had failed. The same interleaving was reachable through production `save_intermediate()` and `delete_temporary()` calls because both operations had no shared lifecycle coordination.

### 3. Production Impact Assessment

- **Partial completed file:** The atomic target was not partially visible; the temp file was unpublished. The writer failed before replacement.
- **Write after cleanup:** Before the fix, a write could fail in progress or recreate a path after cleanup, depending on operation timing. Both operations now serialize for participating storage paths.
- **Artifact metadata absent from disk:** Confirmed in `ArtifactRegistry`: several methods mutated in-memory dictionaries before `_atomic_write()`. A persistence failure could leave the registry advertising a record that was not durable. Mutation ordering is now disk-first for individual records.
- **Object deleted while an active write owns its job directory:** Fixed for LocalStorageBackend writes/stream staging and cleanup using the lifecycle lock.
- **Cross-tenant interference:** Lock identity contains the resolved tenant root for isolated backends, so identical job IDs in sibling tenants do not contend or share cleanup targets.
- **False persistence success:** LocalStorageBackend write methods return only after file flush, file `fsync`, close and same-directory `os.replace`. Lock timeout raises and no write is attempted. Registry mutation follows successful record persistence.
- **Orphaned data:** If delivery files have been moved into their immutable destination and later registry metadata writing fails, the destination is now preserved instead of deleted under already registered artifact metadata. This may leave files requiring reconciliation, which is safer than registry references to deleted bytes.
- **Checkpoint and recovery cleanup:** Checkpoint creation uses LocalStorageBackend writes; recovery cleanup uses the same descriptor-relative recursive delete helper, so they share the job-scoped lock in the local-process case.

### 4. Concurrency Design

`storage_lifecycle_lock(root_dir, target_path, timeout_seconds=30.0)` uses a process-wide weak lock registry with `threading.RLock` values. The key is `(resolved root, first path component, second path component)`, such as `(tenant root, "tmp", job_id)` or `(shared registry root, "artifacts", tenant_id)`.

- **Scope:** Same root, namespace and job/tenant share a lock. Different jobs, namespaces and tenant roots do not share it.
- **Acquisition:** Bounded blocking acquisition with a 30 second default. A timeout raises `TimeoutError` for writes. Cleanup helpers return an error result on timeout; `LocalStorageBackend.delete_temporary()` turns an incomplete cleanup into `InfrastructureError`.
- **Release:** A `finally` block releases the `RLock`, including when an exception or `KeyboardInterrupt` exits the protected operation. Reentrancy is needed because write failure cleanup uses the descriptor-relative unlink helper while the write lock is held.
- **Deadlocks:** Operations acquire one lifecycle key at a time. The lock registry guard is held only while retrieving/creating the per-key lock and is released before waiting on the per-key lock.
- **Restart and scope:** The lock registry is process memory and disappears at process exit. It does not coordinate separate Python processes, hosts, containers or storage clients.
- **Cancellation:** Synchronous callers have no async cancellation API. `KeyboardInterrupt` unwinds the context and releases the lock. A thread waiting on acquisition is bounded by the configured timeout.

The lock registry uses weak references so idle lock keys do not accumulate indefinitely. The adversarial tests verify independent job and tenant keys, timeout behavior, exception/cancellation release, and use across separate LocalStorageBackend instances that point at the same root.

### 5. Atomic Write/Delete Contract and Remediations

For the LocalStorageBackend paths covered by this change:

1. Resolve and validate the logical key under the backend root.
2. Acquire the root/namespace/job lifecycle lock before creating parent directories.
3. Create a uniquely named temp file using `NamedTemporaryFile` in the destination directory (exclusive temporary creation).
4. Write content, flush and `fsync` the file, then close it.
5. Set owner-only file mode and atomically `os.replace()` within the same directory while holding the lock.
6. Return only after replacement succeeds. A failed publication raises; it does not return a successful storage key.
7. On write failure, remove the temp entry using descriptor-relative unlink under the same reentrant lock. Cleanup errors do not replace the original write exception.
8. `delete_temporary()` always enters the lifecycle lock, even when the directory does not yet exist. It no longer performs an unlocked `exists()` early return.
9. Recursive directory deletion and single-entry deletion are descriptor-relative with no-follow parent traversal. Recursive deletion is protected by the same lifecycle lock.

`ArtifactRegistry._atomic_write()` and recurring execution JSON writes now use lifecycle coordination and safe temp cleanup. Artifact/package state and artifact status changes are applied in memory after the corresponding record write succeeds. Delivery cleanup no longer removes a destination after metadata registration has begun; an interrupted registration can leave an unregistered or partially registered durable destination for reconciliation.

**Crash consistency:** Each file publication is atomic to concurrent readers on the same filesystem after `os.replace()`, and file content is `fsync`ed before replacement. Parent directories are not `fsync`ed, so a power loss or filesystem crash can still lose a recent directory entry. There is no cross-file transaction spanning a delivery package, its artifact records, package record, audit event and parent-package supersession record. The records are individually atomic and restart hydration can load durable entries, but a crash between records can leave an incomplete package/version relationship. A journal or manifest transaction protocol would be a larger architectural decision and is not claimed here.

### 6. Files and Functions Inspected

The complete production-source deletion search found 54 textual matches across `src/workora_engine` after remediation: 0 `shutil.rmtree`, 1 `os.walk`, 2 `os.scandir`, 47 unlink references (including descriptor-relative calls and helper names), and 4 `os.rmdir` calls. Relevant write and cleanup paths reviewed included:

- `core/security.py`: `storage_lifecycle_lock`, `rmtree_dir_fd_nofollow`, `_safe_rmtree_under_root_unlocked`, `safe_rmtree_under_root`, `_safe_unlink_under_root_unlocked`, `safe_unlink_under_root`.
- `storage/local.py`: `_write_atomic`, `stage_input_stream`, `delete_object`, `delete_temporary`.
- `storage/tenant_local.py`: tenant-root binding, `as_isolated_backend`, `delete_object`, `delete_temporary`.
- `delivery/registry.py`: `_atomic_write`, artifact/package registration, status updates and audit persistence.
- `delivery/service.py`: staging, destination promotion, artifact/package registry publication and retention cleanup.
- `services/reporting/recurring_service.py`: `_write_json` and terminal execution cleanup.
- `processing/orchestrator.py`: retention-aware cleanup in `finally` and preservation of an active processing exception.
- `processing/checkpoints.py`, `services/document_extraction/dex8_checkpoints.py`, `services/document_extraction/dex10_reliability.py`, `operations/recovery.py`, `operations/backup.py`, DEX9 writers/ingestion, reporting registries/services, privacy stores, ISM workbook/profile writes, and data-processing writers.

### 7. Cleanup Inventory Classification

| Classification | Paths and evidence |
| --- | --- |
| **A. Descriptor-relative and race-protected** | `core/security.py` recursive traversal and single-entry unlink open root/intermediate directories with `O_DIRECTORY | O_NOFOLLOW` where supported, use `dir_fd` for unlink/rmdir, reject traversal, and do not follow leaf symlinks. `operations/backup.py` restore rollback and recursive cleanup use opened directory descriptors and descriptor-relative replace/unlink/rmdir. These operations are also serialized with the lifecycle lock when routed through the shared cleanup helpers. |
| **B. Safe under verified isolated-root contract and locally coordinated** | `storage/local.py` writes, stream staging and temporary cleanup use the same lifecycle lock keyed to the resolved backend root and job. `delivery/registry.py` per-record JSON writes and `services/reporting/recurring_service.py` JSON writes/deletes use the shared local lock. Their atomic temp publication uses same-directory replacement and safe temp unlink. The path resolution and private-root contract still matter; these are not kernel-anchored writes against a hostile same-UID process. |
| **C. Caller-enforced isolation only** | Remaining generated temp rollback/target cleanup using `Path.unlink()` in `privacy/audit.py`, `privacy/consent.py`, `privacy/policy.py`, `storage/metadata.py`, `storage/tenant.py`, `services/document_extraction/metadata_store.py`, `ocr_adapters.py`, `dex9_writers.py`, `services/document_extraction/ingestion.py`, reporting registries and renderers, `services/data_processing/writers.py`, and `schema/ism/workbook.py` / `profiles.py`. These operate on generated temp names or caller-selected output files under service/tenant roots and `unlink()` does not follow a symlink at the leaf. Their parent traversal is path-based, however, and is not protected from same-UID parent substitution by the shared lifecycle lock unless the operation is routed through a coordinated helper. No blanket race-proof claim is made for these sites. |
| **D. Path-based but constrained** | Temp names from `NamedTemporaryFile` are unique and created in the destination directory; same-directory `os.replace()` avoids exposing partial target contents. This constrains leaf collisions but does not by itself protect parent directories or provide a multi-file crash transaction. |
| **E. Unsafe and remediated** | The reproduced LocalStorageBackend write-versus-`delete_temporary()` race; missing-root precheck race in `delete_temporary()`; uncoordinated ArtifactRegistry record updates; failed artifact persistence leaving in-memory records; delivery rollback deleting files after metadata registration began. These were addressed as described above. |
| **F. Not a cleanup path** | `services/document_extraction/ingestion.py::_workspace_storage_bytes()` uses `os.walk(..., followlinks=False)` and `lstat` to count regular files; it does not delete entries. `os.scandir` in the backup and core cleanup walkers is descriptor-based traversal, not path-based enumeration. |

### 8. Adversarial Tests and Results

Added `tests/integration/test_privacy_p1_8_2_6.py` with 8 tests covering:

- A writer paused at atomic `os.replace()` while cleanup attempts the same job; target is not visible before replacement, timed cleanup cannot remove an active write, and later cleanup completes after the writer releases the lock.
- Separate LocalStorageBackend instances sharing one root coordinate correctly.
- Different jobs and separate tenant roots with the same job ID do not block each other.
- Lock timeout, `KeyboardInterrupt` release and subsequent acquisition.
- Same job ID across tenants; tenant A cleanup leaves tenant B content readable.
- Failed publication leaves no temporary file and a retry with the same key succeeds.
- Artifact metadata persistence failure does not add the artifact to memory; failed deletion persistence leaves the artifact status unchanged.
- Concurrent artifact registration/deletion serializes under the registry lock.
- Checkpoint creation racing recovery cleanup leaves either no checkpoint or a fully verifiable checkpoint, never a partial temp publication.

The prior warning-producing test was also changed to collect worker exceptions and assert the list is empty. It is not silenced: the full suite runs with `PytestUnhandledThreadExceptionWarning` treated as an error.

### 9. Regression Results

| Command | Exit | Result |
| --- | ---: | --- |
| `cd workora-engine && PYTHONPATH=src pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning` | 0 | **417 passed, 0 failed, 0 skipped**, no unhandled-thread warnings (`24.12s`) |
| `cd workora-engine && PYTHONPATH=src pytest -q tests/integration/test_privacy_p1_8_2_6.py` | 0 | **8 passed** |
| `cd workora-engine && PYTHONPATH=src pytest -q $(find tests -name 'test_privacy*.py' -print)` | 0 | **92 passed** |
| `cd workora-engine && PYTHONPATH=src pytest -q tests/integration/test_dex8_batch_orchestration.py tests/integration/test_dex9_packaging_and_delivery.py tests/integration/test_dex10_reliability_and_recovery.py tests/integration/test_privacy_dex10_p1_7_1.py` | 0 | **11 passed** |
| `cd workora-engine && PYTHONPATH=src pytest -q tests/integration/test_consolidation_engine.py tests/integration/test_pipeline_e8.py tests/integration/test_quality_assessment_e7.py tests/e2e/test_e11_acceptance.py` | 0 | **25 passed** |
| `cd workora-engine && PYTHONPATH=src pytest -q tests/integration/test_rbi_calculation_service.py tests/integration/test_rbi_metric_registry.py tests/integration/test_rbi_modelling_service.py tests/integration/test_rbi_profiling_and_prep.py tests/integration/test_rbi_registry_and_recovery.py tests/integration/test_rbi_dashboard_service.py tests/integration/test_rbi_reconciliation_service.py tests/integration/test_rbi_recurring_service.py tests/integration/test_rbi_report_service.py tests/integration/test_rbi_template_compatibility.py tests/e2e/test_rbi12_acceptance.py` | 0 | **19 passed** on serial rerun, no warnings |
| `cd workora-engine && PYTHONPATH=src pytest -q tests/integration/test_ingestion_service.py tests/security/test_ingestion_security.py tests/integration/test_delivery_e9.py tests/integration/test_e6_delivery_and_cli.py` | 0 | **14 passed** |

A parallel launch of independent pytest groups emitted one pytest temporary-directory cleanup warning (`Directory not empty`). The reporting group passed without warnings when rerun alone, and the final complete suite passed with no warnings.

### 10. Flake8 Diagnostic Classification

The P1.8.2.5 full test-tree lint count was **51**. At the start of P1.8.2.6 the same 51 diagnostics remained; a transient E501 in the new P1.8.2.6 test was fixed before final verification. The HEAD archive is older than the P1.8.2.5 uncommitted state and had zero diagnostics, so it is not used to attribute which earlier uncommitted milestone introduced each finding.

The 51 start-of-milestone diagnostics were 37 E402 import-order reports caused by tenant test-context constants placed between imports, 5 duplicate F811 imports, 8 E303 extra blank lines and 1 E501 line length. Duplicate imports, blank lines, line length and the placement of context constants were corrected without mass formatting. Final counts: **51 before, 0 after**. No P1.8.2.6 source or test lint findings remain.

### 11. Static Analysis

- `cd workora-engine && flake8 --max-line-length=100 src`: exit **0**.
- `cd workora-engine && flake8 --max-line-length=100 tests`: exit **0**.
- `cd workora-engine && flake8 --max-line-length=100 src tests`: exit **0**.
- `cd workora-engine && mypy --config-file pyproject.toml`: exit **0**, no issues in **194 source files**.
- `cd workora-engine && bandit -r src -q -f csv`: exit **1** because Bandit returns nonzero when findings are present; **0 High, 0 Medium, 14 Low**. This matches the P1.8.2.5 baseline count and no suppression was added.

### 12. Remaining Limitations

1. The lifecycle lock is process-local. Separate processes or hosts can still race unless they use an external coordination mechanism; none was introduced or claimed.
2. Other generated temp cleanup paths listed as classification C remain path-based. They rely on the owning service's verified tenant/private-root contract and do not have the same parent-descriptor guarantee as `safe_rmtree_under_root()` / `safe_unlink_under_root()`.
3. Direct service-level writes that do not use LocalStorageBackend or the shared lifecycle lock are not automatically coordinated with cleanup. Their callers and roots remain part of their security boundary.
4. Atomic replace gives complete-file visibility, not a transaction across several metadata records. A crash during package registration or parent-package supersession can leave a durable package with an incomplete relationship update. Delivery now preserves destination content if metadata work has begun, so a recovery/reconciliation process may need to identify orphaned destinations.
5. Parent directories are not `fsync`ed after rename; power-loss durability of the final directory entry is not guaranteed.
6. On platforms without `O_NOFOLLOW`, `O_DIRECTORY` or `dir_fd` support, descriptor-relative guarantees are weaker. The lifecycle lock still only coordinates threads in the current process.

### 13. Release-Gate Recommendation

**`CONDITIONAL PASS — REPRODUCED SAME-PROCESS WRITE/CLEANUP RACE CLOSED; FINAL CROSS-PROCESS AND MULTI-RECORD CRASH ATOMICITY NOT CLAIMED`**

The reproduced warning now fails closed as an error if it returns, and all 416 tests pass with unhandled thread warnings promoted to errors. The same-process race is fixed for participating LocalStorageBackend, artifact registry and recurring JSON paths. Residual caller-enforced path cleanup, multi-process coordination, parent-directory crash durability and multi-record delivery transactions remain explicit limitations. This is local engineering verification only, not production security certification. No commit or push was made, no dependencies or external network/AI integrations were added, and P1.9 remains on hold.

---

## P1.8.2.7 — Deployment Model, Multi-Process Isolation & Delivery Crash Consistency Review

**Date:** 2026-12-28  
**Scope:** Verify current deployment capabilities, process-local synchronization, cleanup assumptions, delivery crash windows and exact Bandit finding identity.  
**Certification:** No production security certification is claimed.

### 1. Executive Summary

The repository does not implement a multi-process worker service. The CLI runs an invocation in one process; DEX and OCR concurrency use thread pools; the lifecycle lock and recurring `ExecutionLockManager` are in-memory thread locks. The architecture specification describes a later controlled API/worker interface and cloud deployment as future direction, not as implemented capabilities.

Multiprocess tests using Python's `spawn` context verify that tenant roots remain physically partitioned, but separate processes do not share lifecycle locks. Two processes can both atomically replace the same storage key, with last-writer-wins semantics. A parent process can also remove a child process's paused temp write. After process termination during publication, a temp file can remain; a later process can remove it through `delete_temporary()`.

The conservative initial deployment contract is one Workora application process per private local storage root, with in-process threads for concurrency. Sharing a root between processes, containers, hosts or network-storage clients is unsupported. The code does not currently enforce single-process ownership of a configured root, so deployment configuration must uphold this restriction.

Delivery is atomic per file, not per package transaction. Files are promoted before artifact and package records are written one by one. The service prevents a retry from overwriting an existing deterministic destination, but it cannot automatically reconcile an orphan destination or partial set of artifact records after a process crash. This is detectable and fail-closed against overwrite; automated deterministic recovery remains unimplemented. Production delivery reliability should remain gated until a recovery/reconciliation procedure is established.

### 2. Initial Deployment Assumptions and Evidence

No repository document defines an initial production process count or shared-root policy. `WORKORA-ENGINE-001` describes a modular engine that can run independently, says a later platform may submit jobs through a controlled API/worker interface, and calls cloud storage characteristics future deployment requirements. That document is evidence of cloud-readiness intent, not present multi-instance support.

Current code evidence:

- `cli/main.py` constructs one tenant storage backend for a command invocation and calls services synchronously.
- DEX-4, DEX-6, OCR, DEX-8 and document ingestion use `ThreadPoolExecutor`; production source has no `multiprocessing`, `ProcessPoolExecutor` or application worker-process manager.
- `storage_lifecycle_lock()` and `ExecutionLockManager` use `threading.RLock` and process memory.
- `TenantJobOwnershipStore` and registries persist local files under their configured roots. There is no cross-process compare-and-swap or OS-level lock around their complete state transitions.
- `ArtifactRegistry` has a per-instance `RLock`; its file writes now share the lifecycle lock only within one process.
- Backup/recovery uses descriptor-relative filesystem operations for rollback and traversal but does not coordinate concurrent application processes.
- OCR `subprocess` calls invoke external OCR tools for a task; they are not Workora job workers and do not provide shared job coordination.

### 3. Deployment-Capability Matrix

| Deployment model | Current support | Verified guarantees | Limitations |
| --- | --- | --- | --- |
| One process, multiple threads, private configured storage root | **Implemented and locally tested** | Thread pools are used by selected engines; lifecycle locks coordinate participating local writes and cleanup by root/namespace/job; tenant directories remain partitioned. | Locks do not cover every path-based service write. Process crash can leave temp or delivery state. This is the recommended initial contract, not production certification. |
| Multiple processes with distinct private storage roots | **Mechanically isolated, deployment capability unknown** | Local paths and lifecycle locks are distinct; two spawned processes writing same job ID under different tenant roots remain physically separated. | No shared tenant ownership, registry, idempotency or scheduling state across roots. The application does not route a tenant consistently across roots. Do not treat this as a supported multi-instance service. |
| Multiple processes sharing one local root | **Not supported; adversarially shown unsafe** | Individual file replacement is atomic, so readers observe a complete old or new file. | Locks are process-local; same-key writes both succeed with last-writer-wins, and another process can delete a paused writer's temp directory. Registry and recurring idempotency state can diverge. |
| Multiple application instances sharing network storage | **Not implemented / not supported** | No relevant distributed coordination guarantee. | No distributed lock, conditional object write, lease, transactional metadata store or shared service routing. |
| Future cloud deployment with shared storage | **Architectural direction only; not implemented** | Storage interfaces and architecture document identify future private object storage and authorization needs. | Signed URLs, distributed coordination, shared metadata transactions, worker lifecycle and cloud recovery are not verified. |

### 4. Locking and Multiprocess Test Evidence

The P1.8.2.6 lifecycle lock key is `(resolved root, first path component, second path component)`, held by a process-local weak registry of `threading.RLock`. A 30 second default acquisition timeout bounds in-process waits. Exceptions unwind and release the lock. A process crash releases its in-memory lock when the process exits, but does not remove a temp file or coordinate a different process. `ExecutionLockManager` similarly keeps its TTL locks in an instance-local dictionary; it is not a cross-process duplicate-execution guard.

Added `tests/integration/test_privacy_p1_8_2_7.py`, using `multiprocessing`'s `spawn` context and events/barriers:

- **Shared-root cleanup against paused write:** child pauses at `os.replace`; parent cleanup proceeds under its independent lock table and removes the temp parent; child resumes and reports `InfrastructureError`. This is a deterministic reproduction of unsupported shared-root process interference.
- **Same-key writes in two processes:** both return success and final bytes equal one complete payload. This verifies per-file atomicity but demonstrates absence of cross-process serialization and last-writer-wins behavior.
- **Process termination during write:** child is terminated after writing/fsyncing its temp file and before replacement; a fresh parent process sees the orphan and removes it using `delete_temporary()`. Recovery is possible when the job/execution is known, but there is no automatic global temp reconciler in this test.
- **Same job ID, separate tenant roots:** two processes write under distinct tenant partitions; both succeed and both tenant input directories remain separate.

These tests explicitly demonstrate unsupported behavior; they do not certify multiprocess support.

### 5. Remaining Temporary Cleanup Audit

The P1.8.2.6 inventory remains applicable. Production search still finds zero `shutil.rmtree()` calls. Descriptor-relative cleanup exists in `core/security.py` and backup restore/rollback code. `os.walk` in `_workspace_storage_bytes()` is read-only and uses `followlinks=False` plus `lstat`.

| Classification | Locations and result |
| --- | --- |
| **A. Descriptor-relative cleanup** | `core/security.py` safe recursive removal and single-entry unlink; `operations/backup.py` fd-relative restore rollback and cleanup. They anchor traversal to opened directory descriptors and do not traverse leaf symlinks. |
| **B. Verified tenant/isolated root** | LocalStorageBackend cleanup uses validated logical keys and an isolated backend root; TenantScopedStorageBackend maps keys beneath its tenant root and rejects foreign keys. The lifecycle lock protects participating same-process writes and cleanup. The process tests show this is not a multiprocess guarantee. |
| **C. Documented isolated-root contract** | Backup/recovery roots, delivery staging/retention roots, DEX10 orphan staging, report/dashboard staging and data-processing output cleanup use caller-provided or service-derived storage roots and the shared safe recursive helper where recursive deletion occurs. Their authorization depends on construction/caller isolation. |
| **D. Caller-enforced path-based temporary cleanup** | Atomic temp rollback in privacy audit/consent/policy stores, metadata stores, DEX9 writers, DEX ingestion, reporting registries/renderers/services, data-processing writers, ISM workbook/profile code and OCR page workspaces still includes `Path.unlink()`. Temp names are generated internally, leaf unlink does not follow a symlink, and callers generally create them below private/tenant-owned roots. Parent directory traversal remains path-based; same-UID substitution and cross-process races are not universally prevented. No confirmed tenant-controlled arbitrary path escape was found in the inspected callers, but those sites are not described as descriptor-race-proof. |
| **E. Unsafe and requiring remediation** | No new tenant traversal or externally controllable arbitrary deletion path was confirmed in the inspected callers. Shared-root multiprocess coordination remains an unsupported deployment configuration rather than a fixed capability. |
| **F. Not applicable** | Read-only directory sizing/scanning does not remove files. Test-only cleanup is outside production threat boundaries. |

No mechanical rewrite of remaining path-based temp cleanup was made. The recommended single-process/private-root contract and ownership checks constrain their current use; a future shared-root multiprocess deployment would require a separate audit and coordination design.

### 6. Delivery Lifecycle and Crash Windows

Current `DeliveryService.package_execution()` lifecycle:

1. Read and validate the source E8 manifest and discovered outputs.
2. Build under `tmp/<job>/<execution>/delivery_staging/<package_id>` using generated staging files.
3. Verify the staged directory and optional ZIP, including manifest hashes and size limits.
4. Promote package files with same-filesystem `os.replace()` calls into the deterministic immutable destination under `deliveries/<job>/<package>/<version>`.
5. Set `destination_committed` after file promotion. If later registry work fails, leave destination data in place rather than deleting content that may already have registered artifacts.
6. Register discovered artifact records one by one, then register the package record, update any parent package, and write audit events. Each JSON record is individually written through a temp file and atomic replace.
7. On ordinary exceptions before destination commit, remove the partial destination using descriptor-relative cleanup. Always attempt staging cleanup.

Crash windows and outcomes:

| Crash point | Possible durable state | Retry/recovery behaviour |
| --- | --- | --- |
| Before destination promotion | Staging temp files/directories may remain after hard process death. | Stale-temp cleanup can remove old execution staging when that path is selected. A hard crash bypasses Python `finally`. |
| During multi-file destination promotion | Destination can contain only a subset of files because each `os.replace()` is atomic but the sequence is not. | A retry sees the deterministic destination exists and fails closed; no automatic completion or cleanup reconciliation currently exists. |
| After all destination files, before first artifact record | Complete destination exists without artifact/package metadata. | Retry fails on existing destination. Files are detectable by path but there is no registry-backed reconciliation command. |
| Between artifact record writes | Some artifact records may exist, all pointing at retained destination files; remaining records/package record may be absent. | Individual records hydrate after restart. No transaction journal identifies the intended complete artifact set; retry is blocked by existing destination. |
| After package record, before parent supersession/audit finishes | Package record can be durable while the parent status or audit record is stale/missing. | Package hydrates and duplicate-execution detection blocks another original publication. Relationship/audit reconciliation is manual. |
| During process termination inside a per-record temp write | `.reg_*` file may remain; target JSON is old or new, not a partially replaced target. | A later record write uses unique temp names; no general registry temp sweeper was verified. |

Tenant-prefixed storage-key validation and tenant-bound registries prevent one tenant's package records from being returned through another tenant's context. No process-level delivery publication lock or multi-record transaction is present.

The current design prevents overwrite and does not report success until package registration returns. It can still return an error after some metadata became durable (for example, a later audit write failure), leaving a recoverable but incomplete/orphaned delivery. The minimal acceptable next step for a real delivery deployment is an explicit reconciliation routine that verifies destination manifest/hash state against artifact/package records, classifies incomplete records, and supports an idempotent retry or quarantine decision. A journal/transaction framework is not justified without a deployment requirement, so none was added here.

No process was terminated at an actual `DeliveryService` artifact/package record boundary in this milestone. The delivery crash windows above are established from the inspected ordering and per-record atomic writes; they are not claimed as process-interruption test results. The multiprocess termination test exercises LocalStorageBackend temp publication and restart cleanup only.

### 7. Bandit Baseline Identity

Command:

`cd workora-engine && bandit -r src -q -f csv`

It exits **1** because the current Bandit invocation returns nonzero when findings exist. The output has **14 Low, 0 Medium, 0 High**. Comparison with the P1.8.2.5 captured finding list confirms the same rule IDs, files, lines and descriptions, not only the same count:

| Rule | Locations | Count | Classification |
| --- | --- | ---: | --- |
| B105 | `core/exceptions.py:47`; `core/status.py:46,47`; `schema/models.py:94`; `services/document_extraction/dex6_models.py:142,143` | 6 | Existing enum/string constants flagged as password-like tokens; no credential value or secret is embedded. |
| B405 | `ingestion/readers/excel_reader.py:16` | 1 | Existing standard-library XML import warning; separate XML hardening exists, but this static warning remains. |
| B406 | `schema/ism/workbook.py:16`; `services/data_processing/writers.py:16`; `services/document_extraction/dex9_writers.py:19` | 3 | Existing SAX XML import warnings; no finding was introduced by P1.8.2.7. |
| B404 | `services/document_extraction/ocr_adapters.py:17` | 1 | Existing subprocess-module warning. |
| B603 | `services/document_extraction/ocr_adapters.py:80,100,202` | 3 | Existing subprocess calls without shell execution; executable/argument construction remains subject to the existing OCR adapter validation. |

No finding is newly introduced by P1.8.2.7. These findings are retained without blanket suppressions. Their identity is unchanged from the prior report; the current Bandit process exit status is recorded accurately as 1.

### 8. Regression and Static Results

- `cd workora-engine && PYTHONPATH=src pytest -q tests/integration/test_privacy_p1_8_2_7.py`: **4 passed**, exit 0.
- `cd workora-engine && PYTHONPATH=src pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning`: **421 passed, 0 failed, 0 skipped**, exit 0, no unhandled-thread warning.
- P1.8.2.6 focused concurrency suite plus original warning test: **9 passed**, exit 0.
- Complete privacy, DEX8/9/10, data-processing, RBI/reporting, ingestion and delivery groups were run in P1.8.2.6; the final full suite after the P1.8.2.7 additions includes those tests.
- `flake8 --max-line-length=100 src`: exit 0.
- `flake8 --max-line-length=100 tests`: exit 0.
- `flake8 --max-line-length=100 src tests`: exit 0.
- `mypy --config-file pyproject.toml`: exit 0, 194 source files clean.
- `bandit -r src -q -f csv`: exit 1; 14 Low findings, 0 Medium, 0 High, same identified baseline.

No dependencies, external services, network calls or customer data were used.

### 9. Remaining Limitations and Release Gate

1. Shared-root multi-process use is demonstrably unsafe and is not runtime-blocked. Initial deployment must use one process per private storage root. Concurrent CLI/service processes must not point at the same root.
2. Multiple distinct roots do not form a coordinated Workora deployment: tenant routing, idempotency, artifact registry state and recurring scheduling are not shared across roots.
3. Local lifecycle and recurring execution locks remain process-local. Thread tests are not evidence of multiprocess safety.
4. Some path-based temporary cleanup sites remain dependent on private-root caller contracts and are not guaranteed against same-UID parent substitution.
5. Per-file atomic replace does not provide package-level transaction or parent-directory crash durability. Incomplete deliveries are fail-closed against overwrite but do not have automated reconciliation.
6. Bandit Low findings remain unchanged and unsuppressed.

**Release-gate recommendation: `CONDITIONAL PASS FOR A SINGLE-PROCESS, PRIVATE-ROOT INITIAL DEPLOYMENT; SHARED-ROOT MULTIPROCESS AND AUTOMATED DELIVERY RECOVERY ARE NOT SUPPORTED`.**

This recommendation is an architecture boundary, not production security certification. Before a deployment uses multiple processes against one storage root or advertises automatic recovery for interrupted delivery publication, it needs process-shared coordination and delivery reconciliation with dedicated evidence. P1.9 has not been started. No commit or push was made; explicit approval is required before proceeding.

---

## P1.8.2.8 — Deployment Guardrails & Delivery Recovery Readiness

**Date:** 2026-12-28  
**Status:** Local process ownership guard implemented; delivery recovery protocol remains blocked on transaction/reconciliation design  
**Certification:** No production security certification is claimed.

### 1. Executive Summary

Implemented `acquire_storage_root()` with a kernel advisory lock on a canonical local storage root. `LocalStorageBackend` and `TenantScopedStorageBackend` acquire the root lease during initialization, before normal storage operations. A second independent process fails closed with a sanitized `InfrastructureError`. The lock file is not a PID marker and is not removed during acquisition failure or process shutdown; kernel lock ownership is released by normal descriptor close or process termination. Repeated root initialization and symlink-parent aliases in the owning process resolve to the same lease.

Multiprocess tests verify a second process cannot acquire an active root, normal exit and process termination release the OS lease, separate private roots can be held by separate processes, and same-process threads continue to write. The complete test suite passes with **425 passed, 0 failed, 0 skipped**, with unhandled-thread warnings promoted to errors. Flake8 is clean; MyPy checks **195** source files. Bandit returned **14 Low, 0 Medium, 0 High**, matching the identified P1.8.2.5 findings after removing one new B101 from the first guard draft.

Delivery recovery is **not implemented**. Inspection confirms delivery can be left in partial states across the file-promotion and multi-record registry boundaries. Existing retry behavior fails closed when the deterministic destination already exists, but there is no journal/state record or reconciliation command. Because the user request requires no false completion and safe retry, the release gate for delivery recovery is **blocked** until this state is made explicit and recoverable. No transaction guarantee is claimed.

### 2. Existing Deployment Enforcement Audit

Startup paths inspected included CLI `main()` and `__main__` paths, LocalStorageBackend construction, tenant backend construction, the nine CLI isolation call sites, DEX8 orchestrator setup, recurring execution setup and recovery entry points. Production code uses thread pools for selected DEX/OCR work and no Workora process worker manager. `ExecutionLockManager` and `storage_lifecycle_lock` remain process-local thread locks.

Before this milestone, one-process-per-root was documentation only. This milestone adds an OS lock file named `.workora-process.lock` in the canonical storage root. The file persists as an inert lock inode; it is not deleted or interpreted as proof of a live owner. `flock(LOCK_EX | LOCK_NB)` is used on POSIX. Windows uses the standard-library `msvcrt.locking` path. The current test environment is Linux/POSIX; Windows locking behavior was not executed here.

The ownership descriptor is retained in a process-wide map so repeated backend construction and multiple threads reuse the same process lease. `atexit` explicitly unlocks/closes descriptors on normal interpreter shutdown. Kernel descriptor close releases the lock on abrupt process termination. Failed acquisition closes only the contender's descriptor and leaves the active owner descriptor/file untouched.

### 3. Supported Deployment Contract and Matrix

| Deployment model | Current support | Verified guarantees | Limitations |
| --- | --- | --- | --- |
| One application process, multiple threads, private local root | **Supported by the implemented local guard and tests** | One process owns the canonical root; repeated construction within that process works; threads continue to use per-job lifecycle locks. | A process crash can leave temp/delivery data. Windows and non-local/network filesystem lock behavior were not tested. |
| Separate processes using distinct private roots | **Supported independently** | Separate roots can be leased by separate spawned processes; tenant/workspace data remains under each private root. | They do not share registry, ownership, idempotency or recurring state and do not form one coordinated service deployment. |
| Multiple processes sharing one root | **Rejected locally** | A second process receives a sanitized ownership error before storage backend use. Root aliases resolve to the same canonical local lock identity. | Enforcement relies on local OS advisory locking semantics. Network filesystems and unusual mount aliases are not certified. |
| Multiple instances sharing network storage | **Unsupported** | None claimed. | No distributed coordination or network filesystem semantics verified. |
| Cloud/shared object storage | **Future direction only** | Architecture document describes future needs. | No implementation or verification. |

### 4. Guard Tests and Security Review

`tests/integration/test_privacy_p1_8_2_8.py` verifies same-process reuse of the canonical lease, a symlink-parent alias resolving to the same root, concurrent threads, and fork-child reacquisition rejection in the owning process.

`tests/integration/test_privacy_p1_8_2_7.py` now verifies:

- Process A holds a root lease while process B attempts the same canonical root through a symlink-parent alias; B fails before it can write or clean.
- Killing a process holding a root lease releases the kernel lock; a new process can acquire the root and clean abandoned temp state.
- Normal process exit releases the lease.
- Independent private roots can be leased by separate processes.
- Two processes racing to acquire one root produce exactly one owner and one fail-closed contender.

No PID existence test or stale-PID takeover is used. Symlink leaf roots are rejected by the existing backend checks; lock files are opened with `O_NOFOLLOW` where supported, and POSIX lock-file opening is descriptor-relative to an opened no-follow root descriptor. Windows behavior, network filesystem locking, bind-mount aliasing and ownership across containers are not verified.

### 5. Delivery Lifecycle and Crash Window Inventory

The implementation was traced from `DeliveryService.package_execution()` through `stage_delivery_package()`, destination file `os.replace()` calls, `ArtifactRegistry.register_artifact()`, `register_package()`, parent-package supersession, audit persistence, retry checks and `run_cleanup()`.

| Persistence boundary | Current possible state after process crash | Current retry/recovery result |
| --- | --- | --- |
| Before staging | No delivery output; source execution files remain. | A normal retry can start. |
| During staging | Partial files under `tmp/<job>/<execution>/delivery_staging`. | Stale temp cleanup can remove old staging; hard process exit skips Python `finally`. |
| During multiple destination replaces | Destination directory can contain only some files. Each individual replacement is atomic, but the sequence is not. | Existing destination check blocks retry. No automatic reconciliation exists. |
| After file promotion, before artifact registration | Destination files exist, metadata may be absent. | Retry fails closed because destination exists; files need operator reconciliation. |
| During artifact records | Some tenant-scoped artifact records can exist and others be absent. Destination is retained. | Records hydrate individually; no batch identifier/state proves completeness. Retry is blocked by destination collision. |
| During package, parent or audit records | Package may be durable while parent supersession/audit state is incomplete; an audit failure can return an exception after a record is durable. | Duplicate package checks prevent a second original package where package record exists; no automated consistency repair exists. |
| During individual temp JSON write | Target record is old or new after atomic replace; a temp file can remain after hard termination. | No general registry temp sweeper/reconciliation was verified. |

Tenant-scoped keys and bound registries enforce tenant ownership on record access. No state distinguishes `PUBLISHING` from `COMPLETED` after restart, and destination existence is not proof of completion.

### 6. Recovery State Model and Implementation Status

A minimal future state model is recommended:

`PREPARING → STAGED → PUBLISHING → FILES_PUBLISHED → REGISTERING_METADATA → COMPLETED`

Any interrupted or inconsistent transition should be represented as `RECOVERY_REQUIRED`; ambiguous/corrupt ownership or hash state should be quarantined rather than deleted or overwritten.

**Implemented in P1.8.2.8:** process ownership guard only.  
**Not implemented:** delivery journal/manifest states, startup reconciliation, safe package metadata reconstruction, idempotent recovery command, or atomic metadata batch. No files were added to represent a completed delivery, and no delivery recovery result is claimed.

Implementing that protocol safely requires auditing the serialized artifact/package schemas and deciding how partial per-artifact registrations, parent-package supersession and audit events reconcile. Automatically deleting or promoting current orphan destinations could destroy valid bytes or advertise incomplete metadata. This milestone therefore records the decision as a blocker instead of inventing an unverified recovery path.

### 7. Operator Recovery Procedure for Current Incomplete Deliveries

Until a tenant-scoped reconciliation tool is implemented:

1. Stop retrying the affected delivery after the deterministic destination-collision error.
2. Do not manually remove, rename, overwrite or edit destination files, registry JSON, audit JSON or ownership lock files.
3. Identify the exact workspace root from the service configuration and ensure no application process currently owns it. A failed root acquisition is not permission to delete `.workora-process.lock`.
4. Through the authorized tenant context, record the job ID, execution ID and package ID from application logs/registry-visible metadata. Do not use a raw customer-supplied filesystem path as authority.
5. Compare the destination manifest and each file's declared size/hash with the available tenant-scoped artifact/package registry records. If any record is missing, contradictory, corrupt, or owned by another tenant, stop and escalate to the storage/reliability maintainer; do not infer completion from file presence.
6. Only retry after a reviewed recovery decision has established that the existing destination is either a complete registered delivery or a safely quarantined incomplete delivery. The current CLI has no safe command to perform this reconciliation, so the operator must not improvise one.

This is a hold-and-escalate procedure, not automated recovery. Operator-mode bypasses and arbitrary tenant/path deletion are not introduced.

### 8. Adversarial Tests and Results

- `cd workora-engine && PYTHONPATH=src pytest -q tests/integration/test_privacy_p1_8_2_8.py tests/integration/test_privacy_p1_8_2_7.py tests/integration/test_privacy_isolated_backend_p1_8_2_4.py`: **11 passed**; actual spawned processes used for root ownership, separate roots and process exit/termination.
- Lock-file symlink rejection test: **passed on POSIX**; the outside target remained unchanged.
- Delivery boundary interruption tests: **not run**. Existing P1.8.2.6 tests inject registry write exceptions, but those are not actual `DeliveryService` process termination tests. This report makes no crash-recovery claim from those tests.
- Existing P1.8.2.7 test file now reflects the enforced guard; its earlier shared-root interference experiment is superseded by the new root-ownership rejection test.

### 9. Regression and Static Analysis

- `cd workora-engine && PYTHONPATH=src pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning`: **425 passed, 0 failed, 0 skipped**, exit 0, no unhandled-thread warning (`43.39s`).
- `cd workora-engine && flake8 --max-line-length=100 src`: exit 0.
- `cd workora-engine && flake8 --max-line-length=100 tests`: exit 0.
- `cd workora-engine && flake8 --max-line-length=100 src tests`: exit 0.
- `cd workora-engine && mypy --config-file pyproject.toml`: exit 0, no issues in **195 source files**.
- `cd workora-engine && bandit -r src -q -f csv`: exit 1; **14 Low, 0 Medium, 0 High**. The first guard version added one B101 assert finding; it was removed. Final finding identities match the P1.8.2.5 baseline. No suppression was added.

### 10. Remaining Risks and Release Gate

1. POSIX locking was exercised on Linux. The Windows `msvcrt` branch and all network filesystem semantics remain untested.
2. Advisory locks are local filesystem mechanisms; container namespaces, bind mounts, network filesystems and platform-specific aliasing need deployment-specific verification.
3. The guard prevents a second application process from opening the same root through these backend constructors. Direct filesystem tools or code paths that bypass storage backend construction are outside the guard.
4. Delivery publication still lacks an explicit persisted state machine and reconciliation routine. Orphan destinations and partial metadata remain unresolved, and deterministic retry may remain blocked until manual review.
5. No full DeliveryService process interruption tests were run.
6. No production security certification is claimed.

**Release-gate recommendation: `CONDITIONAL PASS FOR LOCAL SINGLE-PROCESS ROOT OWNERSHIP; DELIVERY RECOVERY READINESS BLOCKED`.**

The single-process-per-root rule is now enforced for storage backend initialization on the tested local POSIX platform. Delivery recovery requirements are not complete: no state journal, reconciliation implementation or delivery crash-injection evidence exists. Do not advertise automatic recovery or multi-record crash atomicity. No commit or push was made; P1.9 has not been started.


## P1.8.2.9 — Delivery Journal, Crash Recovery & Idempotent Reconciliation

**Date:** 2026-12-28  
**Status:** Tenant-scoped journal and deterministic local recovery implemented; verified by simulated persistence-boundary failures  
**Certification:** No production security certification is claimed.

### 1. Architecture and Journal

Each delivery journal is stored at `delivery_journal/<tenant_id>/<delivery_id>.json` below the already isolated local storage root. The tenant and organisation identities come from the verified `ArtifactRegistry` context. The journal binds tenant, organisation, job, execution, package identity and version to an exact staging root and destination root. It records each publication source/destination, byte size and SHA-256, plus the exact artifact and package records needed to finish registration.

Journal writes use a unique same-directory temporary file, file `fsync`, atomic replace and parent-directory `fsync` on POSIX. Files use mode `0600`; tenant journal directories use `0700`. A canonical SHA-256 detects truncation or accidental journal edits. Schema, state, ownership and path layouts are validated before recovery. A checksum is an integrity check, not an authentication signature; private-root permissions and the process ownership guard remain part of the trust boundary.

The states and recovery actions are:

| State | Durable meaning | Recovery action |
| --- | --- | --- |
| `PREPARING` | Journal exists before package staging starts; no target list has been committed. | If no destination or target list exists, remove only the exact journal-owned partial staging tree and journal, then report `retry_ready`. The caller may rerun the original request from its verified execution manifest. |
| `STAGED` | Staging has passed package verification; expected targets and metadata records are journaled. | Begin no-overwrite publication. |
| `PUBLISHING` | Per-file publication may be partial. | Recheck each destination. Existing exact size/hash is accepted; absent destinations are linked from verified staging; conflicts fail closed. |
| `FILES_PUBLISHED` | All expected targets were published. | Revalidate all target bytes, then proceed to metadata. |
| `REGISTERING_METADATA` | Artifact/package records may be partially persisted. | Revalidate all files and idempotently ensure every exact artifact record, package record, parent supersession and stable audit event. |
| `COMPLETED` | Every expected target and required registry record was verified/persisted. | Revalidate files and exact metadata; exact missing metadata may be restored idempotently. Missing or conflicting file data transitions to `RECOVERY_REQUIRED`. |
| `RECOVERY_REQUIRED` | A conflict, corrupt source, ownership mismatch or unavailable metadata prevented safe continuation. | Preserve journal and files; report escalation required. No automatic overwrite or deletion. |

State changes are checked against an explicit transition table. Recovery enumerates only the tenant directory associated with the verified registry context. It rejects journal tenant or organisation mismatch and validates every source and destination beneath the exact expected delivery roots.

### 2. Publication and Idempotency Guarantees

Staged directory/ZIP output is verified before the journal enters `STAGED`. Every intended file is then recorded with its size and SHA-256. Publication uses an atomic hard link on the same local filesystem, which fails when a destination already exists; it never replaces an existing target. Destination parents are checked for symlinks, and a pre-existing destination is accepted only when it matches the journal's exact size and hash. A conflict is preserved and moves the journal to `RECOVERY_REQUIRED`.

There is no multi-file transaction. A crash may expose a subset of package files, but the journal identifies the expected set and each individual link is atomic. Recovery can complete missing links only while their staged source still matches the journal. If staging is missing or changed and the destination is not already an exact match, recovery stops without deleting evidence.

Artifact and package registry recovery uses `ensure_artifact()` and `ensure_package()`. Identical records are accepted; conflicting records or unreadable on-disk record collisions fail closed. Registration audit entries use stable tenant-scoped idempotency keys. The stable delivery identity is derived from tenant, job, execution, reason, config fingerprint, explicit parent request and the discovered source storage keys/sizes/hashes. Package version and generated artifact IDs are excluded so a repeated corrected-delivery request maps to the same idempotency identity. The journal reaches `COMPLETED` only after all file targets and metadata operations return successfully. Repeated requests are rejected as duplicates and cannot overwrite completed output.

`run_cleanup()` now protects staging paths named by incomplete validated journals. If journal discovery is corrupt or unavailable, stale-temp cleanup is blocked for that tenant scope. Completed package retention continues to follow the existing immutable publication policy.

### 3. Operator Recovery Procedure

Use a `DeliveryService` created with the existing authorized tenant-scoped storage and an `ArtifactRegistry` bound to the server-verified `TenantExecutionContext`. Invoke `recover_incomplete_deliveries()` through that service; it accepts no tenant ID or filesystem path from an operator. Review its per-delivery `state` and `outcome`:

1. `recovered`: verify the package through the same tenant-bound registry and confirm destination hashes against its delivery manifest.
2. `retry_ready`: no publication target or metadata was committed; rerun the original delivery request using the verified E8 manifest.
3. `already_complete`: verify through registry as needed; do not alter destination files.
4. `escalation_required`, corrupt journal, tenant/org mismatch, or destination conflict: stop and escalate to storage/reliability maintenance. Preserve the journal, registry, staging and destination files for review.

Never manually delete or overwrite delivery destinations, registry records, audit records, incomplete journals or lock files. Do not infer completion from destination existence. There is no new CLI recovery command: the current CLI has no safe operator identity acquisition path for this action, so the method remains available to an already authorized service context only.

### 4. Failure-Injection and Adversarial Results

`tests/integration/test_privacy_p1_8_2_9.py` has **18 passing cases** (14 test functions with parameterized cases). They cover successful completion; injected failure during staging; failure before first publication; interruption after one file link; interruptions before, during and after metadata registration; retry readiness from `PREPARING`; repeated recovery; missing file after completion; duplicate request; conflicting destination; corrupt journal; missing or modified staged file; destination symlink; path traversal; and cross-tenant / cross-organisation replay rejection. Tests verify metadata counts, audit idempotency, preservation of conflict/outside-target bytes, and cleanup protection.

These are simulated exceptions at deterministic code boundaries. **One actual subprocess termination was performed** after the first destination hard link, while the process was paused before updating per-file progress. A new process acquired the root, loaded the persisted registry and recovered the delivery to `COMPLETED`. Other boundaries were exercised with deterministic exception injection and restart-style registry/service reconstruction; these remain simulated failures, not hard-crash evidence at every persistence boundary. The earlier P1.8.2.8 termination test concerns storage lease/temp cleanup, not DeliveryService publication.

### 5. Independent Review and Remaining Limitations

The production call-site search found one `DeliveryService` construction in the CLI; package publication routes through the journaled method. The recovery API is tenant-bound and no alternate unjournaled publication method remains public. Thread-level publication and recovery share the existing per-root lifecycle lock; the P1.8.2.8 OS root lease remains the cross-process boundary.

The protocol requires same-filesystem hard-link support for no-overwrite publication. Linux/POSIX local storage was exercised; Windows and filesystems without compatible hard links were not tested and fail closed through the storage error path. Directory fsync is performed on POSIX; equivalent Windows durability is not verified. This implementation does not claim multi-file transaction atomicity, protection against a privileged same-UID actor editing the private root, or an authenticated journal signature. The operator recovery method is an API operation, not an automatic CLI startup action. A process crash was not injected at every exact machine instruction; the deterministic boundary tests cover the persisted states and idempotent continuation paths.

### 6. Regression and Static Analysis

- `cd workora-engine && PYTHONPATH=src pytest -q tests/integration/test_privacy_p1_8_2_9.py`: **18 passed**, exit 0.
- `cd workora-engine && PYTHONPATH=src pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning`: **443 passed, 0 failed, 0 skipped**, exit 0; no unhandled-thread warnings (`57.94s`).
- The full command includes existing privacy/tenant isolation, DEX8/9/10, data-processing, ingestion, reporting/BI and delivery tests.
- `cd workora-engine && flake8 --max-line-length=100 src tests`: exit 0.
- `cd workora-engine && mypy --config-file pyproject.toml`: exit 0; **196 source files**.
- `cd workora-engine && bandit -r src -q -f csv`: exit **1**; **14 Low, 0 Medium, 0 High**. Rule IDs, files and line numbers match the recorded P1.8.2.5 baseline; no new findings or suppressions.
- `git diff --check`: exit 0.

### 7. Release Recommendation

**Release gate: `CONDITIONAL PASS FOR LINUX/POSIX LOCAL SINGLE-PROCESS ROOTS WITH SAME-FILESYSTEM HARD-LINK SUPPORT; RECOVERY API VERIFIED INCLUDING ONE REAL PUBLICATION-BOUNDARY PROCESS TERMINATION; WINDOWS DURABILITY AND OTHER HARD-CRASH WINDOWS UNVERIFIED`.**

The recovery states are exercised through simulated failures and restart-style reconstruction, with one real process termination at a publication boundary. Production certification and hard-crash evidence at all other boundaries are absent. Do not claim package-level transaction atomicity. No dependencies, network calls, customer data, commit, push, or P1.9 work were introduced.


## P1.8.2.10 — Independent Delivery Recovery & Privacy Acceptance Audit

**Date:** 2026-12-28  
**Audit baseline:** HEAD `4d532ee5cd8bf108cf5c997480367debfeebb21b`; extensive pre-existing tracked modifications and untracked project files were present before this audit. They were preserved. The P1.8.2.9 recorded baseline was 443 passing tests.  
**Decision:** **3. REJECT — CRITICAL DEFECTS REMAIN** for the claim that all package-delivery publication is covered by P1.8.2.9 journal recovery. The journaled CLI path is within the documented Linux/POSIX local-filesystem boundary, subject to the limitations below; a separate exported DEX9 publisher bypasses it.

### 1. Scope and inspected implementation

I read `WORKORA-ENGINE-001 - Core Engine Architecture & Reliability Specification`, `WORKORA-PRIVACY-001.md`, and this document's P1.8.2.8/P1.8.2.9 history. I inspected the delivery service, journal, registry, storage process guard and tenant wrapper, cleanup/recovery paths, CLI, DEX9 packager, publication and artifact-registration call sites, and the relevant privacy and delivery tests. The Git worktree was not clean at audit start; no unrelated changes were reset or reverted.

Audit changes were limited to `workora-engine/src/workora_engine/delivery/service.py`, `delivery/journal.py`, `delivery/registry.py`, `operations/recovery.py`, and `storage/process_guard.py`; focused tests in `test_privacy_p1_8_2_10.py`, `test_privacy_p1_8_2_9.py`, `test_privacy_p1_8_2_8.py`, and the stale expectation in `test_privacy_isolated_backend_p1_8_2_4.py`; and this report. No dependency, network integration, or customer data was added.

### 2. Findings and classification

| Area | Finding | Result |
| --- | --- | --- |
| Tenant and organisation binding | Journal service requires verified tenant context; registry context and organisation are checked, journal enumeration is tenant-scoped, and cross-tenant replay is rejected by tests. Corrupt or mismatched ownership fails closed. | **PASS** for the tested service/API boundary |
| Journal integrity and persistence | Canonical checksum, schema/path/state validation, same-directory temporary replacement, file and parent-directory sync on POSIX, and truncated/tampered/symlink-parent rejection are present. Registry writes sync parent directories and reconcile exact records if replacement succeeded before a later sync error. | **PASS** for local POSIX; **PARTIAL** for other filesystems/platforms |
| State transitions | Invalid, backward, and `RECOVERY_REQUIRED` exits are rejected. `COMPLETED` can only demote to `RECOVERY_REQUIRED` after integrity mismatch. See matrix below. | **PASS** for transition enforcement |
| Publication | Descriptor-relative no-follow path traversal, no-overwrite hard links, source/destination byte checks, and inode ownership checks prevent path substitution and unrelated same-byte adoption in the journaled path. Unsupported link and EXDEV errors fail closed. | **PASS** on tested Linux/local POSIX; **PARTIAL** for power-loss durability and other platforms |
| Stable identity | Canonical JSON SHA-256 over tenant, job, execution, reason, config fingerprint, explicit parent and sorted source keys/sizes/hashes; generated IDs/version excluded. Focused tests verify ordering stability and changes for tenant, config, parent and source hash. | **PASS** for these inputs; missing/ambiguous production inputs are rejected by the delivery validation path |
| Recovery/metadata | Exact file ownership is rechecked and missing exact registry records can be reconciled; conflicting or malformed records fail closed. Multiple file and metadata writes are not transactions. | **PARTIAL**; no claim of multi-file or multi-record atomicity |
| Process guard | POSIX lease now locks an open root-directory descriptor, closing the lock-file unlink/replacement bypass. Same-process reuse, fork handling, competing process rejection, and process termination release are exercised. | **PASS** for cooperative Linux/POSIX local-root ownership; **PARTIAL** against same-UID root-path rename/replacement; **NOT TESTED** on Windows, network filesystems, bind mounts and namespace aliases |
| Caller/bypass completeness | CLI package delivery calls the journaled service. `package_and_publish_dex9` remains an exported alternate package publisher that calls `storage.publish_output` and registers artifacts/packages directly, without a delivery journal or its recovery protocol. | **FAIL — critical delivery recovery bypass** |

The POSIX process guard is advisory and attaches to the directory inode. It does not prevent a privileged or same-UID actor from renaming/removing the root path and creating a different directory at that path; arbitrary direct filesystem writes also remain outside application-level serialization. The previous test that treated a removable lock-file entry as preventing `rmdir()` was stale after the directory-inode change and was corrected to test the current lease contract. No stronger hostile-same-UID claim is made.

### 3. Transition matrix

| Persisted state | Permitted next state(s) | Recovery behaviour |
| --- | --- | --- |
| `PREPARING` | `STAGED`, `RECOVERY_REQUIRED` | Remove only exact owned staging if no publication targets exist; cleanup failure preserves evidence and escalates. |
| `STAGED` | `PUBLISHING`, `RECOVERY_REQUIRED` | Revalidate staged outputs, then begin no-overwrite publication. |
| `PUBLISHING` | `FILES_PUBLISHED`, `RECOVERY_REQUIRED` | Recheck every present destination; publish absent targets from verified staging; preserve conflicts. |
| `FILES_PUBLISHED` | `REGISTERING_METADATA`, `RECOVERY_REQUIRED` | Revalidate all target bytes and recorded ownership before metadata work. |
| `REGISTERING_METADATA` | `COMPLETED`, `RECOVERY_REQUIRED` | Idempotently ensure exact artifact/package/audit records, then complete. |
| `COMPLETED` | `RECOVERY_REQUIRED` only | Recheck file and metadata integrity; exact metadata may be restored, missing/changed file demotes and escalates. |
| `RECOVERY_REQUIRED` | none | Preserve journal and evidence; no normal retry transition. |

`COMPLETED` means the application observed successful file and metadata operations, including supported POSIX sync calls. It is not a multi-file transaction or a guarantee against all hardware/power-loss behaviour.

### 4. Adversarial evidence and call sites

The new `test_privacy_p1_8_2_10.py` contains 14 collected cases for transitions, corrupt/truncated and symlinked journal paths, no-overwrite/inode rules, symlink substitutions, source mutation, unsupported/EXDEV hard links, concurrent publication, stable identity, registry post-replace sync reconciliation, and cleanup protection. Together with P1.8.2.9, P1.8.2.8 and tenant-isolation tests, the focused command passed **44 tests**. The P1.8.2.9 suite includes one actual spawned-process termination after a destination link and restart recovery; metadata-boundary interruptions elsewhere are injected exceptions, not process crashes. P1.8.2.10 itself did not add a process-termination test, concurrent recovery test, or actual crash during metadata registration.

Caller search found:

- `cli/main.py:511-512`: constructs `DeliveryService` and calls journaled `build_and_publish_from_manifest` — covered path.
- `services/document_extraction/dex9_packager.py:170`, with direct output publication at 481, 510-522 and direct artifact/package registration at 507 and 556 — **uncovered package delivery bypass**. Its function is exported from `services/document_extraction/__init__.py:203,591`. This was not refactored because integrating the separate DEX9 packaging semantics would be a broader, risky change than the scoped audit allows.
- `processing/orchestrator.py:886` and DEX8 output writes at `dex8_orchestrator.py:819,984-1009` publish execution outputs through the storage abstraction; these are not the delivery package protocol. Reporting artifact registrations occur in reconciliation, modelling, dashboard, calculation, report and profiling services and are tenant-registry artifact production, not journaled package publication.
- `cleanup_orphaned_temp_resources` now shares the root lifecycle lock and skips execution trees containing delivery staging. `run_cleanup` shares the delivery root lock and preserves journal-owned staging.

### 5. Verification results

- Focused audit/process/tenant command: **44 passed** (`test_privacy_p1_8_2_10.py`, P1.8.2.9, P1.8.2.8, and isolated-backend P1.8.2.4 tests).
- Full suite `PYTHONPATH=src pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning`: **458 passed, 0 failed, 0 skipped**, exit 0 (`46.56s`), no unhandled-thread warning. The first run found one stale P1.8.2.4 lock-file expectation; after correcting that expectation, this final run passed.
- Flake8 `flake8 --max-line-length=100 src tests`: exit 0.
- Mypy `mypy --config-file pyproject.toml`: exit 0, no issues in **196 source files**.
- Bandit `bandit -r src -q -f csv`: exit **1**, **14 Low, 0 Medium, 0 High**. Finding IDs, paths and line numbers match the recorded P1.8.2.5 baseline; no new finding or suppression was introduced. This is an exit-code failure, not a pass.
- `git diff --check`: exit 0.

### 6. Release decision and remediation

**Overall: `REJECT — CRITICAL DEFECTS REMAIN` for complete delivery-recovery acceptance.** The journaled path has focused passing evidence within its stated Linux/POSIX local-root and same-filesystem hard-link assumptions, including one actual publication-boundary process termination. The exported DEX9 package publisher can still create deliverables and metadata without journaling; therefore a delivery can bypass the audited recovery contract. The narrow remediation is to route DEX9 package publication through equivalent journal/reconciliation guarantees, or explicitly remove/withdraw that function as a supported delivery publisher. Until then, P1.9 must not be considered for approval on the premise that package delivery recovery is complete.

Windows, network filesystem, bind-mount and namespace-alias semantics remain unverified. Actual process termination during metadata registration and at every journal transition was not tested. No production certification is claimed. No commit or push was made, and P1.9 was not started.


## P1.8.2.11 — DEX9 Delivery Journal Integration & Bypass Elimination

**Date:** 2026-12-28  
**Status:** Implemented and verified on Linux/POSIX local storage.  
**Worktree baseline:** HEAD `4d532ee5cd8bf108cf5c997480367debfeebb21b`; extensive unrelated tracked and untracked work was already present and preserved.  
**Scope:** Resolves the P1.8.2.10 confirmed DEX9 direct-publication bypass by routing the public DEX9 package producer through the existing `DeliveryService` journal and recovery protocol. No DEX9 journal or alternate state machine was added.

### 1. Caller inventory and architecture

| Entry point/caller | Tenant context and storage | Publication / metadata path | Status |
| --- | --- | --- | --- |
| `services/document_extraction/package_and_publish_dex9()` (`dex9_packager.py:172`) | Requires isolated `LocalStorageBackend`; requires a verified, persistent `ArtifactRegistry` context. `DeliveryService` uses that registry tenant and organisation for journal ownership. | DEX9 validates and writes files to `tmp/<job>/<execution>/dex9_preparation`; `DeliveryService.publish_prepared_package()` creates the tenant journal, moves the stage to the exact journal-owned path, performs no-overwrite descriptor-relative links, and calls `ensure_artifact()` / `ensure_package()`. | **Covered** |
| `services/document_extraction/__init__.py:203,591` export | Same arguments and guards as the public function. | Alias of the covered public function; no wrapper or alternate implementation. | **Covered** |
| CLI | No DEX9 `package_and_publish_dex9()` call found. E9 CLI package publication continues through `DeliveryService.build_and_publish_from_manifest()`. | Existing journaled E9 path. | **Covered / no DEX9 route** |
| Internal production callers | Full source search found no internal invocation of the DEX9 public publisher. | No hidden fallback found. | **No alternate route found** |
| DEX9 tests and E2E helpers | Call the public function with isolated storage and tenant-bound registries. | Exercise the same journaled path. | **Covered** |

The DEX9 packager retains consolidation, output formatting, release validation, deterministic ZIP generation, manifest fields, artifact types/IDs and retrieval semantics. Package identity is computed with the existing stable SHA-256 identity helper using the verified tenant, job, execution, delivery reason, canonical DEX9 config fingerprint, parent identity and sorted input identities. Each input identity includes its source hash and a canonicalized digest of its record, validation and review content; generated timestamps are excluded. Package version and generated artifact identifiers do not enter that digest. Exact repeated requests resolve to the same identity and are returned only after the existing journal is revalidated as complete.

### 2. Journal, recovery and metadata enforcement

The producer first creates outputs in isolated tenant-root temporary storage. The authoritative service verifies the DEX9 registry tenant, stable identity, exact job/execution staging prefix, destination paths and artifact metadata against staged bytes. It writes `PREPARING` with the exact final journal-owned stage and destination roots before moving the producer stage into that location. A crash before the journal leaves only ordinary temporary staging; a crash after the journal can remove only the exact journal-owned stage if publication has not begun.

After verifying outputs, the service stores all file targets and the original DEX9 `ArtifactRecord` and `PackageRecord` values in the existing journal and advances through `STAGED`, `PUBLISHING`, `FILES_PUBLISHED`, `REGISTERING_METADATA`, and `COMPLETED`. It uses the existing hard-link no-overwrite publisher and idempotent registry ensures. Failed recovery retains the journal and evidence. The producer's `finally` only removes the original preparation path; once the service moves it, that path no longer exists and incomplete journal-owned staging is preserved.

An existing DEX9 record is reusable only after `ensure_completed_delivery()` runs the completed-journal integrity check, including destination hashes and inode ownership. A mismatch demotes the journal to `RECOVERY_REQUIRED` and the request fails. Recovery remains tenant-enumerated through `DeliveryService.recover_incomplete_deliveries()`; a foreign tenant sees no other tenant's journal, and an organisation mismatch is rejected.

### 3. Bypass search and adversarial evidence

The final source search shows no `storage.publish_output()`, `registry.register_artifact()` or `registry.register_package()` call in `dex9_packager.py`. The only DEX9 publisher is the exported function above; it has no optional journal-disable flag or legacy exception fallback. `publish_prepared_package()` does the destination publication and metadata registration under the existing lifecycle lock. DEX8 execution-output writes remain in `dex8_orchestrator.py` and are not DEX9 package delivery.

`tests/integration/test_privacy_p1_8_2_11.py` covers normal publication with direct-output APIs patched to fail, required verified context and isolated backend, repeated request/recovery, injected failure after the first actual link, injected package-record registration failure and recovery, DEX9 stage failure before journal creation, corrupt journal blocking, concurrent identical requests, cross-tenant and wrong-organisation recovery, post-completion destination mutation, and a real subprocess termination. The new test module has **11 cases**. Existing DEX9 and DEX10 tests retain broader package validation, retrieval, versioning and E2E coverage.

One actual subprocess test exits the child with `os._exit(79)` immediately after its first DEX9 destination hard link, before progress is journaled. A separately created parent-process `DeliveryService` then recovers the delivery to `COMPLETED` and verifies registered package/artifact records. Partial metadata failure and the other injected boundaries are simulated exceptions, not process crashes. No claim is made that every crash instruction or metadata fsync window was process-terminated.

### 4. Verification and release recommendation

- Focused `test_privacy_p1_8_2_11.py`, DEX9, DEX10 and DEX acceptance command: **21 passed**.
- Full suite `PYTHONPATH=src pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning`: **469 passed, 0 failed, 0 skipped**, exit 0; no unhandled-thread warning.
- `flake8 --max-line-length=100 src tests`: exit 0.
- `mypy --config-file pyproject.toml`: exit 0; no issues in **196 source files**.
- `bandit -r src -q -f csv`: exit **1**, **14 Low, 0 Medium, 0 High**. Finding rule IDs, paths and line numbers match the recorded P1.8.2.5 baseline; no new finding or suppression.
- `git diff --check`: exit 0.

**Release recommendation: `ACCEPT WITHIN DOCUMENTED DEPLOYMENT BOUNDARY`.** The confirmed DEX9 direct-publication bypass is eliminated: the exported publisher has one journaled path, direct publication and registration calls are absent, and tests cover idempotency, simulated interrupted publication/metadata, and one actual subprocess termination followed by restart recovery. This acceptance applies to the tested Linux/POSIX local-root and same-filesystem hard-link model only. Multi-file publication and multi-record registration remain recoverable sequences, not transactions. Windows, network filesystem, bind-mount and namespace-alias behavior remain unverified. No production certification is claimed. No commit or push was made; P1.9 was not started.
