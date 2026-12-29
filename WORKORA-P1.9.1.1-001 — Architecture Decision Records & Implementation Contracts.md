# WORKORA-P1.9.1.1-001 — Architecture Decision Records & Implementation Contracts

**Milestone:** P1.9.1.1
**Type:** Documentation-only architecture finalisation
**Repository:** /workspaces/Workora, branch main
**Date:** 2026-12-28
**Status terms:** Owner-selected means chosen direction; validated means checked against current repository evidence; conditional means a named test or operations gate remains; provisional means for evaluation only; open means owner choice remains.

## 1. Executive summary

The controlled pilot includes Data Processing & Consolidation, a narrowly bounded PDF & Invoice Extraction service with human verification, and Reports & Business Intelligence. Business Workflow Automation stays deferred.

SQLite WAL is the selected direction for new business workflow state, with a conditional approval gate. The current workspace mount reports ext4 and the Python build reports SQLite 3.45.1, thread-safe compile mode and the online backup API. This is evidence of plausibility, not an on-disk WAL, file-lock, crash, disk-full, checkpoint or backup test on the eventual pilot host. This documentation-only milestone cannot create a scratch database. Before implementation approval, validate WAL, checkpoint, restore and crash behavior on the exact supported host/filesystem. If WAL is unavailable or unsafe there, use SQLite rollback-journal mode with the same one-process boundary before considering another database.

SQLite owns customer/workflow transactions. Existing engine registries remain authoritative for engine-specific state; ArtifactRegistry remains authoritative for artifact metadata and ownership; the delivery journal and DeliveryService.ensure_completed_delivery() remain authoritative for publication completion. Cross-store work is a durable intent plus reconciliation, never a claimed cross-resource transaction.

OIDC is the owner-selected authentication direction; no provider is selected. Workora owns invitations, organization membership, roles and business authorization. The browser uses authorization-code flow with PKCE and a Workora server session. Verified email is required for invitation acceptance; Workora operators require an issuer assurance level that is explicitly verified, not inferred from marketing.

Local ClamAV is a preferred candidate, not an installed or validated scanner. A strict adapter maps only an explicit scanner OK result to clean, explicit FOUND to infected, and every ambiguous, error, outage, timeout or unsupported result to fail-closed hold/reject. Promotion is permitted only after clean scan and parser validation of the same content hash, exact accepted input-manifest confirmation, approved scope/terms and server-side ownership checks.

Source inspection revealed an important delivery qualification: DEX9’s public package route uses the P1.8.2.11 journal, but multiple RBI services call ArtifactRegistry.register_artifact() directly, and engines use storage.publish_output() for internal outputs. Some report artifact records can carry PublicationStatus.PUBLISHED without a delivery journal. The repository has no customer app to expose them today. Therefore, registry status or direct engine artifact retrieval is not customer-release authority. The new app may expose only artifacts belonging to a completed journaled delivery package after independent organization, quality and integrity checks. RBI report packaging and every public artifact call site must be audited during implementation; no new direct publication route is allowed.

The owner’s proposed retention values below are provisional evaluation defaults, not legal approval or a promise of immediate backup deletion. Existing engine metadata backup omits customer file bytes and, in its tenant-scoped collection path, does not collect root-level delivery_journal/<tenant>/. It is not a complete pilot backup.

## 2. Decisions register

| ADR | Decision | Owner status | Evidence and conditions |
|---|---|---|---|
| ADR-PILOT-01 | Include three launch services; defer Business Workflow Automation. | Owner-selected; accepted scope | Matches P1.9 and P1.9.1. DEX offer is restricted to verified digital/native PDF until OCR gates pass. |
| ADR-PERSIST-01 | SQLite WAL for new customer-facing workflow state; retain current engine registries/artifact systems. | Owner-selected; conditional validation | Python build exposes SQLite 3.45.1, THREADSAFE=1, Connection.backup; workspace mount says ext4. No on-disk WAL/crash/backup experiment was run. Exact pilot host test is blocking. |
| ADR-SOURCE-01 | Assign one source of truth per data family; app DB stores references/projections, not duplicate engine truth. | Validated design boundary | LocalMetadataStore, tenant ownership JSON, ArtifactRegistry, RBI/DEX registries and journal are distinct current persistence systems. |
| ADR-RUNTIME-01 | One application process per private engine root; local Linux/POSIX only; no shared-root workers/network FS. | Owner-selected; existing engine boundary | storage/process_guard.py::acquire_storage_root; P1.8.2.11 accepts Linux/POSIX, same-filesystem hard-link boundary. App topology remains unimplemented. |
| ADR-AUTH-01 | Managed OIDC, invite-only, Workora-owned membership/roles, verified email, MFA for operators. | Owner-selected; provider open | No OIDC/app/auth implementation or provider configuration found. |
| ADR-SCAN-01 | Local ClamAV is preferred behind a fail-closed adapter. | Owner-selected candidate; operationally unvalidated | docs/security.md and E11 report say no scanner exists. No binary or integration is present. |
| ADR-DELIVERY-01 | Journaled DeliveryService is the sole customer publication authority; downloads reauthorize every request. | Owner-selected; implementation gap identified | DEX9 journal route exists. Direct RBI artifact registration and engine output publication also exist; they remain internal candidates unless wrapped into a journal-completed customer package. |
| ADR-RETENTION-01 | Evaluate owner-proposed 24h/7d/30d/rolling-30d periods, with audit separate. | Provisional; business/legal approval required | No current product retention policy, backup expiry workflow or legal hold workflow exists. |
| ADR-AI-01 | Version 1.0 selected no external AI for the pilot. That historical direction is superseded by Amendment 1: Standard Processing may use approved external AI under shared governance; Private Processing prohibits it. | Historical v1.0 superseded; v1.1 owner-selected two-mode policy, implementation-gated | Privacy policy/gateway and consent foundations exist; engines are deterministic/offline by default; no live provider, customer mode UX or complete shared application layer exists. |

No ADR authorizes implementation, provider account creation, scanner installation, migration, credential creation or change to the accepted P1.8 deployment boundary.

## 3. Repository evidence and discrepancies

### 3.1 Inspected evidence

| Subject | Current source evidence | Test/report evidence and limitation |
|---|---|---|
| Product and engine architecture | WORKORA-P1.9-001, WORKORA-P1.9.1-001, Workora/WORKORA-ENGINE-001, Workora/WORKORA-TECH-001, Workora/Workora - Product Idea.txt | The app is proposed, not present under workora-engine/src. |
| Engine persistence | storage/metadata.py::LocalMetadataStore writes tenant-scoped JSON job/transition records; storage/tenant.py::TenantJobOwnershipStore writes atomic JSON; DEX/RBI registries are individual JSON or in-memory stores. | Existing tests cover selected hydration/ownership cases, not an app-wide transaction or business lifecycle. |
| Tenant context/storage | storage/tenant.py::{TenantExecutionContext,require_verified_tenant_context,TenantJobOwnershipStore}; storage/tenant_local.py::TenantScopedStorageBackend; storage/process_guard.py::acquire_storage_root. | Privacy P1.5–P1.8 tests cover tenant and process-root cases. verified_by_auth_layer=True is a constructor assertion; trusted server code alone may create context. |
| Artifact registry/delivery | delivery/registry.py::ArtifactRegistry, open_tenant_scoped, prepare_download; delivery/service.py::{publish_prepared_package,build_and_publish_from_manifest,ensure_completed_delivery,recover_incomplete_deliveries,retrieve_artifact,retrieve_package,run_cleanup}; delivery/journal.py. | tests/integration/test_privacy_p1_8_2_11.py and DEX9 tests cover journal route/recovery. Linux/POSIX/local-root/same-FS only. Publication plus metadata are recoverable sequences, not transactions. retrieve_artifact() does not itself first prove a completed delivery journal. |
| Direct artifact registrations | processing/orchestrator.py and DEX8 use storage.publish_output() for engine execution outputs. RBI report_service.py::ReportGenerationService.generate, calc_service.py::ReportingCalculationService.execute, reconciliation_service.py::_persist_artifacts, dashboard_service.py::DashboardPackageService.build_package and other RBI services register artifacts directly. Report generation may assign PublicationStatus.PUBLISHED from report status. | These are engine/RBI artifact paths, not evidence of a customer app. They show “all artifact publication uses DeliveryService” is too broad as a current-state claim. An API must never expose them solely because status says PUBLISHED. |
| Backup/recovery | operations/backup.py::{_collect_metadata_files,create_metadata_backup,verify_backup,restore_metadata_backup} creates a metadata-only ZIP. | E10/RBI tests validate selected metadata backup/restore. They do not establish consistent SQLite + customer file + journal recovery. Tenant-scoped collection does not include deliveries/, inputs/, quarantine, all output bytes or root-level delivery_journal/<tenant>/. |
| Cleanup | DeliveryService.run_cleanup() serializes package cleanup with journal lifecycle and defaults to dry-run; DEX/RBI cleanup is service-specific. | No application-wide retention assignment, customer deletion flow or verified backup expiry exists. |
| Privacy/audit | privacy/policy.py::PrivacyPolicyEngine, privacy/consent.py::ConsentStore, privacy/gateway.py::AiDataGateway, privacy/audit.py::PrivacyAuditLog; DEX7 HumanReviewService has an optional ReviewStateStore and in-memory audit default. | P1.8 history/tests verify scoped controls. Privacy audit hash chain detects some changes but is not WORM/tamper prevention. AI consent is not customer login or file authorization. |
| App/auth/scanner | No API, OIDC client, membership store, customer request/quote module, public upload/download endpoint or scanner found in workora-engine/src. | docs/security.md explicitly says no malware scanner; E11 says do not process real customer files until scanner gate. No provider, email channel or application dependency is configured. |
| SQLite availability | workora-engine/pyproject.toml requires Python >=3.12 and declares defusedxml==0.7.1. Read-only Python inspection reports SQLite 3.45.1, THREADSAFE=1, sqlite3.threadsafety=3, Connection.backup=True, DEFAULT_WAL_AUTOCHECKPOINT=1000; PRAGMA foreign_keys starts at 0. findmnt reports /workspaces ext4 rw,nodev,relatime. | This is build/workspace evidence only. The DB check used :memory: and reported journal mode memory. No file-backed WAL, fsync, lock, checkpoint, restore or disk-full test was run. The pilot host/mount may differ. |

### 3.2 Discrepancies to preserve

1. P1.8.2.11’s “no alternate unjournaled package publisher” conclusion is specific to DEX9 package publication after integration. It does not mean all engine outputs or RBI artifacts are journal-created. The safe product boundary is a completed journal package, not a blanket registry claim.
2. RBI12 reports registry hydration as open. Current uncommitted source contains _load_from_disk paths in RBI registries/services; tests include reload assertions in tests/integration/test_rbi_metric_registry.py and restart assertions in tests/integration/test_privacy_remediation_p1_8_2.py. RBI12 predates those changes. This milestone did not run tests.
3. Quote acceptance binds exact scope and terms, but final uploaded inputs may not exist yet. Add customer input-manifest confirmation binding file IDs, hashes and sizes before job creation. Any input-set change requires confirmation or scope approval.
4. Registry PublicationStatus.PUBLISHED is not equivalent to customer availability. Product projection requires quality approval plus completed-journal/package recheck.

## 4. SQLite WAL decision

### ADR-PERSIST-01

**Decision:** Use SQLite WAL for new customer-facing business workflow state, conditional on host validation. Keep the database as a separate owner-only local control-plane file. Do not migrate or replace current engine registries, artifact records or delivery journal. Do not store large customer files in SQLite.

| Alternative | Decision and reason |
|---|---|
| Extend JSON/JSONL for customer workflow | Rejected as source of truth. Atomic single-file writes do not transact request, membership, approval, queue and idempotency together. Custom cross-file locking/recovery adds risk. Keep JSON where engine registries already own that data. |
| SQLite rollback-journal mode | Contingency if WAL semantics fail on target host. Retains ACID transactions and stdlib operation; readers may block writers. Validate locks, fsync and recovery too. |
| PostgreSQL | Not selected for pilot: no demonstrated multi-host or concurrent-writer need; adds a service/operations boundary. Revisit only if measured needs exceed single-host SQLite. |
| Redis, broker or filesystem queue | Rejected for pilot. No demonstrated need and these do not remove cross-resource recovery obligations. |

### 4.1 WAL evidence and limitations

SQLite WAL supports concurrent readers and a single writer and uses -wal and -shm sidecars. It depends on reliable local filesystem locking/shared-memory semantics and is not a network-filesystem design. Current workspace reports ext4; Python includes SQLite 3.45.1, thread-safe compile support and online backup API. This is technically plausible for local Linux/POSIX.

It does not validate the eventual host, volume/container behavior, power-loss durability, process death, disk-full, checkpoint growth, antivirus interference or cross-process locking. :memory: cannot establish WAL. No scratch DB was created because this milestone permits only the requested document. Decision status: selected direction, not operationally validated; exact-host tests are required before implementation approval.

### 4.2 Connection, transactions and migrations

- Exactly one application process owns SQLite and the engine private root. No multi-process app workers, multi-host DB access or network filesystem. Threads are allowed. The existing process guard protects an engine root, not arbitrary DB paths; bootstrap must hold the root lease for process lifetime and a single-owner lease for the control-plane directory if it can be opened independently.
- Use request/thread-scoped connections or one dedicated DB executor; respect Python check_same_thread and do not share one connection concurrently. Set and verify PRAGMA foreign_keys=ON on every connection; it is off by default in the inspected build. Set a bounded busy_timeout. Retry SQLITE_BUSY only when idempotency state proves a write did not commit.
- Set journal_mode=WAL once during controlled initialization and verify returned mode is wal; readiness fails otherwise. Record SQLite version/config. Use synchronous=FULL for approvals/audit unless a measured and approved change is made. Monitor WAL size/checkpoints; default compile option is 1000 pages, not a service guarantee.
- Use short transactions: BEGIN IMMEDIATE, authorize and compare version, update state and append audit/outbox, enforce unique/idempotency constraints, commit. No scan, engine execution, file stream, notification or delivery publication inside a DB transaction.
- On disk-full/I/O/corrupt DB, stop authorization-changing transitions and fail readiness. Do not fall back to JSON or memory. Preserve DB/WAL/SHM and restore from a verified backup under maintenance.
- Use explicit versioned migrations while one owner process is active and writes are stopped. Take/verify pre-migration backup; apply migration; record schema version; run integrity and FK checks. No destructive automatic migration during normal web startup.

### 4.3 WAL checkpoints and consistent backup

Use Python sqlite3.Connection.backup() to a private destination connection/file; do not copy only the main .db while WAL is active. The online backup API makes a consistent SQLite snapshot, not a snapshot of filesystem artifacts/journals. Verify backup via read-only open, PRAGMA integrity_check, PRAGMA foreign_key_check and app schema/reference checks.

Monitor -wal size, checkpoint progress and busy readers. At idle, use passive checkpoint and record page counts. For a coordinated maintenance snapshot, stop new state changes, settle in-flight work, checkpoint with selected blocking mode, back up via the online API, then copy matching tenant files. TRUNCATE is maintenance-only once long readers are gone. Never delete WAL/SHM manually. If checkpoint/backup fails, do not mark backup complete.

### 4.4 Source-of-truth split

| Data | Authoritative store | SQLite role |
|---|---|---|
| External identity | OIDC issuer+subject assertion | Local account reference, verified-email snapshot, status/auth events |
| Organizations, membership, roles | SQLite | Authoritative |
| Requests, quote/terms/input approvals, cases, product QA, retention, app audit | SQLite | Authoritative immutable business versions/events |
| Engine job/execution/checkpoint details | Existing engine LocalMetadataStore and service-specific stores | Foreign IDs, approved fingerprints and reconciled status projection |
| Tenant job ownership | TenantJobOwnershipStore | Reference only; call bind/assert using trusted context |
| Artifact metadata and ownership | Tenant-bound ArtifactRegistry | Foreign IDs/hash and product-release projection only |
| Publication/recovery | Per-tenant delivery journal and DeliveryService | Delivery ID and reconciled AVAILABLE/RECOVERY_REQUIRED projection |
| AI policy/consent | PrivacyPolicyEngine / ConsentStore | Policy reference when applicable; pilot no-AI |
| Business review/access audit | SQLite append-only AuditEvent | Authoritative business audit, linked to engine/privacy correlation IDs |

### 4.5 Cross-store recovery contract

| Failure | Authority and reconciliation |
|---|---|
| DB promotion intent committed, file promotion failed | SQLite PROMOTION_PENDING is the intent. Under root/lifecycle lock, verify exact tenant source/target hashes. Retry no-overwrite if safe; finalize if expected destination already exists; otherwise RECOVERY_REQUIRED, block processing and retain evidence. |
| File promotion completed, DB update failed | On restart, match target hash to durable intent. Finalize idempotently only when it matches. A target without intent is an unprocessable orphan; hold for operator. Never infer ownership from path alone. |
| Engine completed, app update failed | Engine metadata is authoritative. Query using same trusted tenant context, compare job/execution/config/input fingerprints, then update app projection. Missing or conflicting evidence becomes RECOVERY_REQUIRED; do not launch a second run after HTTP timeout. |
| Delivery journal completed, DB update failed | Journal is authoritative. Call ensure_completed_delivery(delivery_id), compare expected package/artifacts/hashes/org, then update SQLite projection and audit. No registry-only fallback. |
| Restart at any boundary | Acquire root lease, verify DB/WAL and engine hydration, reconcile pending app intents, use tenant-scoped engine/journal APIs, then serve. Unknown/corrupt state remains blocked. |

If WAL fails on the exact host, first contingency is rollback-journal SQLite and the same single-process model. Only if that also fails is another DB proposed.

## 5. Persistence implementation contract

1. SQLite alone owns organization memberships, requests, offer/quote versions, approvals, selected input manifest, operator assignments, product QA/release and product lifecycle events.
2. Engine job/execution IDs are references; engine metadata owns stage/checkpoint/output details. Do not make an editable shadow copy.
3. Tenant ownership is enforced both in DB relationships and engine context/ownership store. DB IDs cannot substitute for TenantExecutionContext or assert_job_bound().
4. ArtifactRegistry owns engine artifact records. SQLite stores request/job linkage and customer-release projection. It cannot authorize a download alone.
5. A customer delivery exists only when quote/input approval and QA release are valid, journal is COMPLETED, ensure_completed_delivery() returns expected package/artifacts, tenant/org/job/execution and hashes match, retention is active. Only then can SQLite projection become AVAILABLE.
6. Engine registry entries marked PUBLISHED without a completed journaled package are not customer-visible. No API enumerates registry artifacts as a download catalogue.
7. App audit events are append-only and link engine/privacy IDs. If SQLite or required audit write is unhealthy, deny the state transition.

## 6. OIDC authentication contract

### 6.1 Identity boundary

OIDC authenticates a human; it does not grant Workora organization access or business permission. Workora maps stable (issuer, subject) to CustomerAccount and checks its own active organization membership/role on every operation. Email is verified contact/invitation data, not the durable primary key. Client-supplied org/tenant IDs never grant access.

### 6.2 Browser flow

1. Generate random one-use state, nonce, PKCE verifier/challenge S256 and short-lived server auth transaction bound to browser session. Redirect URI is exact server allowlist; no wildcard or client override.
2. Redirect to configured issuer with Authorization Code flow, response_type=code, exact client/redirect, openid and only necessary email/profile scopes, state, nonce and PKCE challenge. No implicit/password grant.
3. Callback validates state/expiry before one-time code exchange over TLS using exact redirect and verifier. Reject replay, unsolicited/mix-up response, missing code and issuer error.
4. Validate ID-token signature with issuer-discovered/JWKS key, allowlisted asymmetric algorithms (never none), key ID/rotation; exact issuer, audience, azp when required, exp, iat, nbf, nonce, auth_time and assurance. Never accept decoded-but-unverified JWT. Unknown-key refresh is bounded; unverifiable token fails closed.
5. Require email_verified exactly true for invitation acceptance. Missing is false. Verify issuer-specific claim semantics and normalize email by an implementation-approved rule.
6. Resolve account by unique issuer+subject. Create only via valid invite. Never merge subjects because email matches.
7. Create opaque random server session, persist only hash/account/issuer-sub/auth-time/assurance/timestamps/expiry/revocation. Cookie Secure, HttpOnly, SameSite=Lax or stricter, host-only, path-scoped; rotate on login/privilege change. CSRF protection on mutations. Never return/store provider tokens as Workora API bearer tokens.
8. Logout revokes Workora session immediately and clears cookie. Provider end-session redirect is optional with exact post-logout URI; it does not replace local revocation. Suspension/membership revocation invalidates next request. Back-channel logout is additional signal, not sole enforcement.

### 6.3 Invitation, email and account lifecycle

Workora issues invitation with target email, org, proposed role, issuer, expiry and token hash; sends through an approved email service or supervised manual channel. Neither is configured today. Token is a capability: never put in URL/query/log. User authenticates with OIDC, server checks verified email exactly matches invite, token is unused/unexpired and org active, then atomically consumes invitation and creates membership.

Account identity is issuer+subject. Email changes require verified update and audit; they do not move memberships. Duplicate email across subjects is held for explicit resolution, never auto-merged. IdP suspension/deletion revokes Workora sessions/membership using supported back-channel event or periodic/fresh-auth policy. Without event support, bounded sessions and fresh OIDC auth for high-impact operator actions are required. Provider outage blocks new sign-in and high-impact actions requiring fresh assurance. Workora business records are not deleted solely on IdP account deletion.

### 6.4 MFA, revocation and recovery

Operator/reviewer access requires MFA. Validate provider-specific acr/amr semantics against a documented assurance allowlist; do not infer MFA from arbitrary claim strings. If issuer semantics are insufficient, require a separately reviewed step-up method. Customer MFA level, idle/absolute session durations and reauth cadence remain owner/security decisions.

Local revocation is immediate for logout, suspension, membership revoke and incident response. Every request validates session/account/membership. Provider outage does not invalidate existing local sessions before approved local expiry, but no new login occurs. Recovery is through selected IdP; provider identity recovery is not recreated by Workora.

### 6.5 Provider category selection

No provider selected; no provider-specific compliance/residency claim.

| Category | Fit | Trade-offs |
|---|---|---|
| Managed CIAM | Small invite-only customer population; hosted OIDC/email/MFA/recovery may reduce custom security work. | Small-pilot minimum price, MAU/features, email customization, org semantics, export of users/factors, recovery support, data processing/region, outage/support. |
| Enterprise/workforce IdP with customer federation | Potentially strong staff MFA and enterprise SSO. | May favor employees over customers; B2B guest onboarding and federation complexity, cost, user experience. |
| Developer-oriented managed OIDC | Potentially simple app integration. | Verify protocol correctness, recovery/outage, exportability, MFA assurance, support, low-volume pricing and data handling. |
| Self-hosted IdP | More direct data/config control. | Not default for a small pilot: Workora owns upgrade, availability, key rotation, recovery and MFA operations. Revisit only if managed options fail documented requirements. |

Score providers on OIDC+PKCE correctness, enforced operator MFA claims, email verification/recovery, invite flow, session revocation events, very-small-pilot price, exact product/plan data terms/regions/subprocessors, availability/support, user export/migration, and integration/lock-in. Require contract and product-plan evidence, not marketing.

## 7. ClamAV scanner contract

### 7.1 Candidate and interface

ClamAV is owner-preferred candidate only. No daemon, clamscan, signature database or adapter is present. Choose Unix-socket clamd or bounded local process after host/resource/permissions testing. Never construct shell commands from customer content; no remote scanner or customer-data transfer.

Proposed adapter contract:

| Input | Output |
|---|---|
| Server-owned read-only quarantine handle, expected SHA-256/size, bounded deadline | status CLEAN/INFECTED/UNSUPPORTED/TIMEOUT/UNAVAILABLE/ERROR/INVALID_RESPONSE; scanned hash/size; scanner name, engine version and signature database version/timestamp; scan ID, completion time, safe reason code and duration |

Adapter bounds bytes/output/time/resources and validates exact response target. Only explicit documented clean response with required version/signature metadata and unchanged hash/size maps to CLEAN. Explicit FOUND maps to INFECTED. Every other exit/result maps to non-clean. Missing output, wrong target, error, over-limit or unknown response never becomes clean.

| Result | Effect |
|---|---|
| Explicit valid clean for exact unchanged hash | Continue to bounded parser; still not processable until approval and input manifest pass. |
| Explicit infection | Block, isolate, record safe result, alert authorized operator; no auto retry. |
| Unsupported/over limit | Block and explain supported format/limit safely. |
| Unavailable/timeout/crash/reset | Hold quarantine; fail closed; retry only with same bytes and a new audited scan. |
| Error, malformed response, missing required version/signature info, hash drift | Integrity/security failure; block, escalate, preserve evidence. |

### 7.2 Content identity and operations

Close/fsync upload and hash before quarantine. Make quarantine bytes immutable to app, grant scanner read-only access, serialize scan/promotion. Hash+size before scan; scan exact object; hash+size after scanner and parser; promote no-overwrite on same filesystem; rehash destination and verify inode/device for hardlink. Engine adapter verifies hash before processing. Any replacement/drift blocks all downstream transitions.

No max bytes, scan timeout, signature age or concurrency is set here. Derive app limits from offer benchmarks and ClamAV stream/file/archive limits; app limit must not exceed scanner limit. Health ping/version is not a scan result. Set owner-approved maximum signature age; stale or unknown database means unavailable. Updates may fetch signature data only; customer files never leave host. If egress disallowed, define authenticated offline update. Keep update credential separate and out of logs/backups.

Pre-pilot evidence: real scanner clean test; harmless approved infected-signature fixture; unsupported/over-limit, down, timeout, malformed response, stale signature, interrupted scan, hash replacement, symlink/race, duplicate promotion, disk-full and restart tests. Test fake scanner is test-only and impossible to select in production. No scanner integration/test occurred here.

## 8. Bounded pilot service contracts

All file, row, page, batch, concurrency, time and memory limits remain TBD until benchmarked and approved.

### 8.1 Data Processing & Consolidation

| Contract | Rule |
|---|---|
| Inputs | CSV/XLSX snapshots, multiple files within measured cap; customer supplies outcome, data dictionary, source precedence, keys, units/currency/date rules and control totals. No live connectors or macro execution. |
| Workora processing | Inventory/profile; review schema mapping; apply approved standardization/transforms; classify exact duplicates separately from conflicts; reconcile; assess quality; produce exceptions and reproducible result. |
| Controls | Unmapped required fields block. No silent conflict winner or row loss. Counts, agreed totals and output reopen/hash checks. Customer approves mapping and duplicate/conflict rule. |
| Deliverables | CSV/XLSX consolidated data, mapping/lineage, reconciliation/quality/exception report and hash manifest; delivered only in journaled package after QA. |
| Responsibilities | Customer supplies authorized, complete data and business semantics, approves mapping/rules and resolves exceptions. Workora protects data, states versions/limits, reports accepted/rejected rows, validates and reviews output. |
| Acceptance/rework | All inputs accounted for, agreed controls reconcile or differences are explicitly approved, QA signed, package verifies. Corrections against approved rules are rework; new sources/rules/transforms are new scope. |
| Unsupported | Ambiguous semantics, unknown currency/unit, encrypted/unsupported workbook feature, benchmark-exceeding volume or changed rule/source require clarification, new quote or decline. |

Current evidence is run_data_processing_pipeline()/consolidate_datasets() plus synthetic E11/consolidation tests. Full large end-to-end capacity remains unproven.

### 8.2 PDF & Invoice Extraction

| Contract | Rule |
|---|---|
| Restricted format | Native/selectable-text PDF invoices only initially. Scanned/image-only PDFs, TIFF/images, handwriting, unsupported layout/language, encrypted/active-content files excluded until local OCR and held-out quality gates pass. |
| Batch | Bounded file/page count after benchmark; each document outcome is accepted, rejected or review-required. |
| Required fields | Supplier, invoice number/date, currency, subtotal/net, tax, total and source reference; line description/quantity/unit price/line total only if quote includes them. Missing/ambiguous remains explicit. Tax/bank IDs excluded unless separately scoped. |
| Human verification | Reviewer checks every required critical header/financial field against original page; line items verified when in scope. Arithmetic checks support but do not replace review. Preserve page evidence, status, reviewer/correction/revalidation. No accuracy percentage. |
| Output/acceptance | CSV/XLSX/JSON plus reviewed/rejected list and manifest. Batch counts account for all docs; critical fields verified or blocked. Corrections within accepted layout are rework; new layout/language/OCR/fields are new scope. |

DEX ingestion and DEX5/6/7/8/9 code/tests exist. DEX11 reports no real labelled corpus and no live OCR test. No scanned or arbitrary-vendor guarantee.

### 8.3 Reports & Business Intelligence

| Contract | Rule |
|---|---|
| Inputs | CSV/XLSX snapshots, approved KPI definitions, grain/join keys, period/timezone, currency/FX rules and source controls. No live connectors. |
| Processing | Validate sources; version approved metrics/models; guard join fan-out; Decimal financial calculations; independently reconcile; distinguish missing/late/zero periods; validate report exports. |
| Deliverables | Only compatible T3/T8 flows currently described as blueprint-defined; reviewed CSV/XLSX/PDF and reconciliation evidence. Optional vendor-neutral dashboard JSON/spec is not an interactive dashboard. |
| Recurrence | Manually initiated, operator-reviewed period only. Scheduler exists, but no scheduled/unattended or real-time pilot promise. Current hydration source/tests need execution and operational validation. |
| Acceptance/rework | Definitions and period approved, all sources accounted, calculations/reconciliation/output validation pass, exceptions dispositioned and reviewer signs. New metric/source/FX/template/schedule is new scope. |

RBI12 gives synthetic E2E and operator-pilot engine evidence. Current source/test code includes hydration absent from older report; tests were not run here. No template, scale or recurrence guarantee beyond tested evidence.

## 9. Domain and identifier contract

Use server-generated opaque UUIDv4 identifiers (prefixes may aid display but are not security). IDs are never credentials. UTC timestamps. No storage keys or tenant IDs in customer JSON.

| Entity/ID | Authority and invariants |
|---|---|
| Organization/org_id | SQLite authority; one stable internal tenant_id mapping. Client cannot set mapping. |
| CustomerAccount/account_id | SQLite maps unique OIDC issuer+subject; email is mutable verified contact. No email-only identity merge. |
| Membership/membership_id | SQLite org/account/role/status with optimistic version; revocation terminal, new membership gets new ID. |
| ServiceOfferVersion/offer_version_id | Immutable supported config, caps, QA, exclusions and terms; quote references exact version. |
| Request/request_id | Commercial outcome, org, requester, service offer and immutable event history. Creation idempotency scoped to org+actor+operation+key and canonical body hash. |
| Quote/quote_version_id | Immutable scope, price/currency, output, exclusions, validity, offer version, scope hash, terms version/hash. New content supersedes prior. |
| CustomerApproval/approval_id | Actor/org/exact quote version/hash/terms version/hash/decision/time; append-only; current unexpired hash checked transactionally. |
| InputManifestApproval/input_approval_id | Ordered file IDs, SHA-256, byte size, manifest hash, accepted quote and confirming user/time. Required before job creation. Changed set requires new approval; out-of-scope set requires new quote. |
| InputFile/file_id; Upload/upload_id | Org/request, generated storage key, server hash/size/security states; no customer path. Upload retry idempotent by upload ID/chunk offset/hash. No cross-org dedupe oracle. |
| Job/job_id | Engine work unit linked to request, accepted quote, input approval, config fingerprint and engine job reference. |
| Execution/execution_id | Immutable logical engine run with engine execution ID, exact job, input/config hashes. Resume same ID only if engine safely supports identical inputs/config; changed data/config gets new ID. |
| Attempt/attempt_id | Top-level launch attempt under execution, monotonic number. Stage retry remains engine detail. |
| Artifact/artifact_id | ArtifactRegistry authority, exact tenant/job/execution/hash; app links to request but does not own artifact metadata. New version/new ID. |
| Delivery/delivery_id | Journal/PackageRecord identity and exact artifacts; SQLite projection is not publication authority. Repeat publish intent reconciles same identity; changed content has new identity. |
| Correlation/correlation_id | Server-generated random trace ID across DB/engine/audit. Not a credential; client cannot override. |
| Idempotency key | Client high-entropy opaque value scoped by org/account/operation, stored with canonical body hash. Same key/hash returns original; different hash is 409 IDEMPOTENCY_CONFLICT. Preserve through side-effect lifecycle. |

### Approval-to-execution binding

Scope approval and input-set approval are distinct because files may arrive after quote. First the customer accepts exact quote scope and terms. After files scan/validate, operator confirms they are within scope and app displays selected safe file names/sizes. Customer confirms canonical file IDs+hashes+sizes. App then creates immutable job snapshot with approved quote, exact input manifest, service config fingerprint and engine version. No file is silently added. Changes to logic/deliverables require quote change; changed file set requires new manifest confirmation. Job start verifies all file hashes and ownership.

## 10. Minimum API contract

All endpoints below are proposed, not implemented. JSON over same-origin HTTPS; strict schemas and bounded bodies; safe errors {code,message,correlation_id,retryable}; no stack/path/token/raw content. Cookie mutations require CSRF. Mutations use idempotency key and expected version where retryable. Tenant comes from validated Workora session+membership only.

| Method/path | Auth/authorization | Core request/response and checks |
|---|---|---|
| GET /auth/oidc/start | Anonymous, rate-limited | Server-config issuer only; creates one-use state/nonce/PKCE transaction. No client issuer/redirect. |
| GET /auth/oidc/callback | Matching one-use OIDC transaction | Code/state; validate issuer/token/claims, set Workora cookie; replay/invalid fails opaque; audit no secrets. |
| DELETE /v1/session; GET /v1/me | Active local session | Revoke / safe account and memberships. Audit. |
| POST /v1/invitations/accept | OIDC session, verified invited email | Token in bounded body; single-use+expiry; atomically create membership; never token in URL/log. |
| POST /v1/account/recovery | Anonymous rate-limited | Generic response; recovery handled by selected IdP; no enumeration. |
| GET /v1/organisations/current; GET /v1/services | Active membership | Safe profile and published offer versions; org resolved from session. |
| POST /v1/requests; GET /v1/requests; GET /v1/requests/{id} | Member permissions; operator assigned | Outcome/offer/expected inputs; return request/status/version. Query by (id,org), idempotent creation, no internal notes. |
| GET /v1/requests/{id}/quote; POST /v1/requests/{id}/quote-decision | Same-org quote approver | Exact quote version/hash, terms version, accept/reject; expiry/supersession/hash mismatch conflict and audit. |
| POST /v1/requests/{id}/uploads; PUT /v1/uploads/{id}/content; POST /v1/uploads/{id}/complete | Active same-org member; request permits intake | Returns opaque upload ID/limit/expiry; same-origin authenticated stream. Server key only; hash and fail-closed scan state. |
| GET /v1/uploads/{id}; GET /v1/requests/{id}/files; GET /v1/requests/{id}/input-manifest | Same-org member | Safe name/size/state and manifest hash; no scanner details, path or storage ID. |
| POST /v1/requests/{id}/input-manifest/approval | Same-org approval permission | Exact manifest hash/confirm; current clean+validated set and accepted quote required; new set invalidates old approval. |
| POST /v1/requests/{id}/clarifications | Same-org member, waiting state | Current question ID and bounded response; idempotent, audit. |
| GET /v1/requests/{id}/deliveries; GET /v1/deliveries/{delivery}/artifacts/{artifact}/content | Active same-org member, released artifact | Current auth, org, QA, journal/package/hash and retention check every download; opaque denial; audit. |
| GET /v1/operator/cases[/{id}] | Operator/reviewer assigned | Safe queue/details, least evidence; no global browse default; audit. |
| POST /v1/operator/requests/{id}/quote; POST /v1/operator/cases/{id}/assignment | Assigned role | Immutable quote or same-org assignment with reason/version; no scope mutation after acceptance. |
| POST /v1/operator/jobs/{id}/start, retry, cancel | Assigned operator and gates pass | Expected version/idempotency/reason; server builds config/context; retry only known safe state; cancel reconciled. |
| POST /v1/operator/reviews/{id}/decision; POST /v1/operator/deliveries/{id}/publish | Reviewer / assigned operator distinct permissions | Append-only review; publish only QA-approved package through DeliveryService. |

## 11. File lifecycle and storage contract

| Zone | Meaning and permitted transition |
|---|---|
| Temporary upload staging | Incomplete untrusted stream, random ID, private permissions, no engine key. Complete+close/fsync+hash+size check allows no-overwrite transition to quarantine. Abort cleanup is exact-key only. |
| Quarantine | Complete bytes plus upload/org/request/hash/security state. Cheap size/signature checks then scanner raw bytes. Infection/outage/unsupported stays isolated. Clean then bounded parser validation produces validated-quarantine; hash drift blocks. |
| Validated tenant input | Clean and parser-valid bytes under tenant-owned accepted input key. Still not executable until quote/terms and exact customer input-manifest confirmation. |
| Engine processing input | Job-bound immutable key after durable job intent, manifest approval and TenantJobOwnershipStore binding. Engine verifies hash before use. |
| Private output staging/candidate | Engine outputs and direct ArtifactRegistry records remain private, regardless of PublicationStatus. Deterministic validation and human QA required. |
| Verified artifact/package | Candidate hashes/schema, exact ownership and reviewer release decision pass. Still unavailable until journal completes. |
| Published delivery | DeliveryService journal is COMPLETED; PackageRecord/artifact membership and hashes match; SQLite projection reconciled. Only authenticated stream can access. |

Transitions are initiated by trusted upload/scanner/approval/engine/reviewer/delivery adapters. Each checks actor, org+tenant, source state/version, hash/size, ownership, idempotency, and records audit intent/outcome. Failure leaves quarantine/candidate or RECOVERY_REQUIRED. No API lists staging or candidate locations.

## 12. Delivery and recovery contract

### 12.1 Sole customer publication path

The only customer publication authority is a DeliveryService journal reconciled to COMPLETED, plus product QA release and current tenant authorization. Engines may write internal outputs with storage.publish_output() and register candidates with ArtifactRegistry; those are not customer channels.

Implementation must audit every current register_artifact() caller. RBI services register directly; report_service.py::ReportGenerationService.generate may set PublicationStatus.PUBLISHED. No endpoint returns/downloads those records directly. The app must gather exact reviewed outputs into a package and publish through an approved journaled method such as build_and_publish_from_manifest() or publish_prepared_package() after schema/identity review. No direct registry call may advertise a customer package. No customer route returns bytes from an arbitrary storage key.

P1.8.2.11 verifies the exported DEX9 package function routes through publish_prepared_package(). It does not prove all RBI artifact registrations are journaled. This is a concrete implementation review task, not a reason to weaken accepted P1.8 protections.

### 12.2 Publish and download sequence

1. SQLite records PUBLICATION_PENDING with idempotency, request/job/execution, QA approval and candidate artifact IDs/hashes.
2. Adapter verifies tenant and candidate hashes, then calls only DeliveryService. Journal protocol performs no-overwrite publication and registry ensure operations.
3. Timeout/failure is not retried as a new package blindly. Reconcile via ensure_completed_delivery(delivery_id) or tenant-bound recover_incomplete_deliveries(); only exact completed journal and artifact set moves SQLite projection to AVAILABLE.
4. Download looks up delivery through org-scoped DB relation; rechecks current OIDC session, membership, request/job/execution, QA, retention and deletion status; calls ensure_completed_delivery(), checks package membership and expected hash, streams bytes, and audits access. No path-based lookup.
5. ArtifactRegistry.prepare_download() is metadata only, not a signed access grant. DeliveryService.retrieve_artifact() does not itself prove package/journal membership. Neither is exposed without above checks.

No public links or bearer URLs. Same-origin authenticated stream is pilot choice. Signed URLs are not selected because revocation semantics are weaker and unnecessary on one host. Revisit only after measured streaming bottleneck and security review.

### 12.3 Boundary/recovery

Linux/POSIX local root, one process per root, same-filesystem hard links. Windows/network filesystems unverified/unsupported. Multi-file publication, metadata and SQLite are not one transaction. Corrupt/partial journal, missing file, hash/inode/org mismatch or unknown DB intent blocks delivery and enters RECOVERY_REQUIRED. Never infer completion from path existence or PUBLISHED status. Recovery is tenant-bound only.

## 13. Retention and backup

### 13.1 Owner-proposed provisional values

These are not approved legal periods, contractual promises or verified deletion guarantees. Each needs exact start event, policy version, owner and customer disclosure.

| Class | Provisional preference | Decision still needed |
|---|---:|---|
| Abandoned incomplete uploads | 24 hours | Start from last activity; define resumable session and sweep interval. |
| Quarantine | Up to 7 days after security disposition unless incident hold | Define clean/rejected/infected/unavailable disposition. Unknown scanner state is not clean; incident evidence may require hold. |
| Source files | 30 days after delivery | Define delivery as journal completion, customer availability or download/acceptance. |
| Deliverables | 30 days after delivery | Define treatment of all package versions and customer notice. |
| Closed request operational records | Proposed 30 days after closure | Separate content from minimal audit and reconcile dispute/accounting obligations. |
| Backups | Encrypted rolling 30 days | Targeted deletion may remain pending until snapshot expires or is rewritten. Rolling 30d does not mean immediate purge. |
| Audit | Separate policy, no period selected | Legal/business/security owner sets duration and minimal identity fields. |

### 13.2 Policy and deletion

RetentionPolicyVersion stores class/rule/start event/duration/holds/backup behavior/approver/effective dates. Request and files pin version; later policy is new version and does not silently change existing customer promises.

Deletion requires customer request or scheduled expiry, authorized operator/policy, current org/tenant, no active execution/journal recovery, durable intent. Enumerate temp, quarantine, validated input, engine input/intermediate, outputs, registry, delivery, SQLite and backups. Use exact no-follow keys and lifecycle locks. Verify absence/hashes; record per-copy outcomes. No broad recursive delete from client path.

If a backup contains data, mark BACKUP_EXPIRY_PENDING, record snapshot/expected expiry and restrict access; do not claim complete deletion. Restores reapply tombstones before service. Authorized legal/incident hold blocks deletion with review date. Failure or ownership mismatch escalates and remains blocked.

### 13.3 Consistent snapshot and restore

No current backup covers this set. Proposed backup: maintenance barrier blocks new uploads, approvals changing input sets, job starts, delivery publishes and cleanup. Finish/reconcile work; take root/process and delivery lifecycle exclusion; write backup epoch/high-water mark. Checkpoint WAL and record no-busy result; use SQLite online backup API to private staging. Copy the matching tenant inputs/outputs/deliveries, engine metadata/registries, root-level journal, business/privacy audit and non-secret config versions under barrier; hash all files and DB. Verify tenant consistency, schema, archive paths and checksums. Encrypt in separately approved protected destination; no secret values in archive. Mark complete only if every step passes.

Restore only with app/engine stopped and root ownership confirmed. Restore to isolated staging; verify archive, DB integrity/FKs/schema, tenant relationships, file hashes, journal/package/artifact consistency; run journal reconciliation; reapply deletion tombstones/holds before service; swap into place only when consistent and then acquire one root lease. On mismatch remain unavailable and preserve evidence. Existing create_metadata_backup() is metadata-only; tenant scoped scan excludes deliveries, inputs and delivery_journal. Do not copy only SQLite main DB while WAL is active.

Required tests: backup with active WAL writer/reader, kill during snapshot, checkpoint blocked, corrupt/wrong-tenant backup, missing artifact/journal, DB/file mismatch, restore after deletion, interrupted restore, disk full and key/access controls. Retention periods, encryption/key custody, backup location/frequency, RPO/RTO and hold rules remain owner/legal decisions.

## 14. Security and privacy invariants

| # | Invariant | Enforcement / current component | New requirement and test | Failure |
|---:|---|---|---|---|
| 1 | Every customer operation authenticated. | No app auth; OIDC is new. | OIDC/session middleware; missing, expired and revoked-session tests. | Reject before object access. |
| 2 | Every tenant resource server-authorized. | TenantExecutionContext, TenantScopedStorageBackend, ArtifactRegistry. | Session→active membership→org-scoped query on every API; all-route IDOR matrix. | Opaque deny, no side effect. |
| 3 | Client tenant IDs never prove ownership. | Context requires trusted flag, but flag is constructible. | Only trusted backend constructs context; forged body/header tests. | Reject/ignore. |
| 4 | No processing before approved scope/terms. | No current quote app. | Exact quote/terms hashes and state gate; stale/superseded tests. | Remain pending. |
| 5 | No processing before valid format and successful scan. | Engine validation exists; no scanner. | Quarantine+ClamAV adapter; down/timeout/invalid/unsupported tests. | Hold/reject. |
| 6 | Scanned content equals processed content. | Existing engine hashes in selected paths. | Hash before/after scanner/parser/promotion and before engine; replacement race tests. | Integrity failure, no processing. |
| 7 | Exact approved input set/config executes. | Engine fingerprints selectively. | InputManifestApproval+immutable job; mutation tests. | Invalidate approval. |
| 8 | Processing-mode boundary is invariant: Private Processing has no external AI egress; Standard Processing may egress only through shared governance with active, scoped authorisation and an allowlisted provider. | PrivacyPolicyEngine, ConsentStore, AiDataGateway exist; no live provider. | Persist mode and policy snapshot across the lifecycle; enforce at backend and network boundary; test private-mode denial through retries/recovery and standard consent revocation. | Deny external call; retain deterministic/local/human path only if safe and in scope. |
| 9 | Customer cannot access operator records. | DEX7 RBAC only inside review service. | Customer DTO/query boundary; role and direct-route tests. | Deny/redact. |
| 10 | No delivery before QA release. | Engine checks; RBI may register PUBLISHED. | Product release record and package allowlist; unreviewed download test. | Keep candidate private. |
| 11 | No customer publication outside DeliveryService. | DEX9 fixed, RBI direct registration remains. | One package adapter and call-site tests. | No download. |
| 12 | Recovery cannot cross tenants. | Journal/registry tenant-bound. | Server context on reconciliation; cross-tenant recovery tests. | Deny, retain evidence. |
| 13 | Never delete active journal staging. | Delivery lifecycle lock/cleanup protections. | Deletion shares lock and checks journal; race/kill tests. | Hold/escalate. |
| 14 | No silent security fallback. | Current ingestion/privacy error design. | Scanner/auth/storage failures explicit; fault injection. | No anonymous tenant, clean result or alternate path. |
| 15 | No secrets/raw sensitive values in logs. | core/logging redaction and privacy audit. | OIDC/ClamAV/app schema redaction tests. | Safe correlation only. |
| 16 | OIDC identity is not org authorization. | No account/membership module. | Workora role lookup each request; revocation tests. | Deny immediately. |
| 17 | DB and filesystem are not one transaction. | Existing independent stores/journal. | Durable intents/reconciliation; crash at every boundary. | RECOVERY_REQUIRED and stop. |

## 15. Threat and residual-risk updates

| Threat | Mitigation | Residual risk/gate |
|---|---|---|
| OIDC compromise/outage, email collision, session theft | iss+sub identity, PKCE/state/nonce, verified invitation email, local session revoke, operator MFA | Provider and session duration unknown; account disable event may be delayed without back-channel event. |
| WAL lock/sidecar/disk-full | One process, per-connection FK, busy timeout, integrity check, online backup/checkpoint | Workspace ext4 does not prove pilot host. WAL gate required; rollback journal contingency. |
| Cross-resource crash | SQLite intents plus engine/journal authority and reconciliation | No distributed transaction; fault-kill tests required. |
| Direct RBI artifacts marked PUBLISHED | Only completed journal package exposed; audit every route/callsite | Future developers may misread status; test registry-only artifact cannot download. |
| Scanner bypass/content race | Immutable quarantine, hash each stage, same-hash promotion, no clean fallback | Host/root compromise and unknown malware remain; ClamAV is not a guarantee. |
| Backup leakage/deletion resurrection | Protected encrypted destination after owner selection; tombstone replay | Key custody/purge unresolved; 30d backups delay physical removal. |
| Insider/operator privilege | Assignment, MFA, reason, reviewer separation | Small team concentration; owner selects second-person threshold. |
| External AI and other processors | Standard-mode AI calls only through approved shared governance; disclose identity, hosting, storage, scanning and AI subprocessors separately. | Provider, data terms, region, retention, training, deletion and customer authorisation remain unresolved; Private mode must remain technically blocked. |

## 16. Implementation backlog

Modules below are proposed names, not present files. Each is independently reviewable; no implementation occurs in this milestone.

| Milestone | Objective/scope | Prerequisites | Expected modules | Tests/security acceptance | Exclusions/exit |
|---|---|---|---|---|---|
| P1.9.2 Business Domain and Persistence Foundation | IDs/entities, SQLite WAL repo/schema/migrations, transactions, audit/outbox, startup/health, recovery intents. | Accept ADR; exact-host WAL test; approve offers/data model. | application/domain, application/db, migrations, repositories, process bootstrap. | WAL reader/writer, thread connections, FK, unique/idempotency, crash/disk-full, checkpoint/backup, corruption/migration/root lease. | No OIDC/upload/engine. No registry rewrite. |
| P1.9.3 Identity, Invitations and Membership | OIDC code+PKCE, sessions, invites, verified email, roles, local suspension/revocation, operator MFA. | P1.9.2; provider/email selection and contract/privacy review. | application/auth, OIDC adapter, session/membership. | Signature/claims/state/nonce/PKCE/replay, email, provider outage, collision/change, revoke, org IDOR, MFA. | No requests/uploads. |
| P1.9.4 Requests, Scope and Approval | Offers, requests, quote hashes, terms, customer approval and exact input manifest confirmation. | P1.9.2–3; approved scope/pricing/terms. | application/requests, quote/approval services/API. | Stale/superseded/expired hash, race, scope/input mutation, idempotency. | No engine call; no job without both approvals. |
| P1.9.5 Secure Upload, Quarantine and Validation | Authenticated streaming, staging/quarantine, hashes, filename/archive validation, expiry, disk controls, promotion intent. | P1.9.2–4; storage topology and benchmark caps. | application/uploads, quarantine adapter. | Malformed/oversize, signature, ZIP, symlink/TOCTOU, interruption, duplicate, disk full, promotion crash. | No real files before scanner. No fake clean. |
| P1.9.6 Local Malware Scanner Integration | Provision/test ClamAV candidate, adapter, health/version/signature age, timeout/error mapping. | P1.9.5; scanner and operations owner. | application/security/scanner, future runbook/config. | Real binary clean/infected/unsupported/down/timeout/invalid/stale/hash tests; fake blocked in production. | No external scanner/AI; only exact clean passes. |
| P1.9.7 Operator Workflow and Engine Integration | Assigned case queue, start/retry/cancel, three thin engine adapters, tenant context/provenance. | P1.9.4–6; topology and engine entrypoint review. | application/cases, application/engine_adapter. | Tenant, owner store, exact hash/config, replay, timeout-success, restart, resource and no-egress tests. | No engine rewrite or shared-root process pool. |
| P1.9.8 Quality Review and Exceptions | Durable review decisions, QA checklists, DEX field verification, data reconciliation and RBI metric signoff. | P1.9.7; reviewer policy and offer rules. | application/review, exception/evidence service. | Critical exception blocks, correction lineage, separation, clarification, audit failure. | No unattended release. |
| P1.9.9 Authenticated Delivery | Journaled package adapter, direct artifact call-site audit, app projection, same-org authenticated stream. | P1.9.8; process topology. | application/delivery, stream route/adapter. | Direct routes blocked; completed journal, package membership, tenant/hash, DB+journal crash, session revoke. | No public/signed URLs; no registry-only PUBLISHED exposure. |
| P1.9.10 Retention, Deletion, Backup and Recovery | Policy versions, deletion ledger, consistent DB+file backup, restore/tombstones, journal-aware cleanup/runbooks. | P1.9.2–9; owner/legal periods, backup location/encryption/targets. | application/retention, backup/reconcile operations. | WAL backup, all artifacts/journals, corruption/wrong tenant, deletion+restore race, expiry/failure. | No backup-purge promise absent mechanism. |
| P1.9.11 End-to-End Controlled Pilot Acceptance | Invite→request→quote→manifest→scan→process→review→journal delivery, benchmarks and ops drills. | P1.9.2–10 and approved terms/host/scanner. | E2E/deployment harness, no major new domain. | Full IDOR/security, crash matrix, restore/delete, scanner, all service caps, operator tabletop. | No public launch or expanded promise; explicit owner go/no-go. |

## 17. Pilot prerequisites

Before real customer data: approved bounded offers; selected OIDC provider/terms and verified-email invitation flow; operator MFA and session revocation; exact-host SQLite WAL and root topology test; local ClamAV with definition freshness/outage tests; benchmarked upload/service caps; scope and exact input approval; tested tenant-scoped adapters; human QA; package-only journaled delivery; complete DB/artifact/registry/journal backup+restore; approved retention/hold/deletion language; support/monitoring/runbooks; applicable customer terms and privacy review.

Synthetic prototype may use test identities and test-only fake scanner only when it cannot be selected in production. That is not pilot authorization. Public launch is a later decision.

## 18. Owner decisions still required

| Decision | Owner action |
|---|---|
| OIDC provider | Select after protocol, price, data terms/region, recovery, MFA and export scorecard. No account/credentials created here. |
| Email/invitation | Select provider/subprocessor or supervised manual invitation and notification process. |
| Operator MFA | Approve required assurance claims and whether provider MFA is sufficient. |
| Session expiry | Set idle/absolute lifetime and fresh-auth needs; define IdP outage behavior. |
| App topology | Same-process backend or reviewed separate API/engine local IPC; preserve one process/root. |
| SQLite WAL | Approve only after exact-host file-backed WAL/crash/checkpoint/backup tests. Failure means rollback-journal contingency or new review. |
| ClamAV operation | Choose mode, account, update policy, signature freshness threshold, time/resource limits and owner. |
| DEX offer | Confirm native selectable-text PDF only and manual verification of every critical field; define exclusions. |
| Service caps/pricing | Establish input/output and resource caps, price and turnaround from benchmark/effort. |
| Retention | Approve/change provisional 24h incomplete, up-to-7d quarantine disposition, 30d sources/deliverables/closed operational records, rolling encrypted 30d backups; audit separate. Legal review required. |
| Backup/key operations | Select location, encryption/key custody, frequency, RPO/RTO, restore operator and expiry semantics. |
| Request/audit retention split | Decide content vs minimal immutable audit and legal/accounting needs. |
| Reviewer separation | Set second-person rules for finance, DEX critical fields, reports and deletion. |
| Legal/privacy | Confirm jurisdictions, data classes, terms, processors/subprocessors and hold obligations. No compliance claim. |

## 19. Final architecture recommendation

Adopt SQLite WAL for new application state subject to exact-host validation, with one process owning control DB and engine root. Use short transactions, per-thread/request connections, foreign keys enabled on every connection, unique idempotency and immutable versions. Do not migrate current engine JSON registries. Keep one authoritative store per data family and reconcile intents across DB/files.

Use managed OIDC Authorization Code + PKCE, verified identity claims, Workora-owned memberships/roles, server sessions and operator MFA. Do not pick provider or create credentials before contract/privacy evidence. Use local ClamAV candidate only behind strict adapter; errors/outage/unsupported/stale states block promotion.

Offer CSV/XLSX consolidation with visible mappings/reconciliation; include a restricted native-text PDF invoice service with human verification of every required critical field and no accuracy claim; offer reviewed reports from approved CSV/XLSX metrics and manual periods, no real-time/unattended recurrence. Set limits only from benchmarks.

Keep upload staging, quarantine, validated input, engine input, candidate output and customer delivery distinct. Scope approval binds exact quote/terms; input manifest approval binds exact file hashes. Customer delivery requires QA and completed journal. Direct engine outputs/RBI PUBLISHED registry records remain internal until packaged and journal-verified. Download rechecks identity, membership, release, ownership, journal and bytes.

Retention suggestions remain provisional. Build consistent SQLite online-backup plus filesystem restore and tombstone reconciliation before promises. Amendment 1 permits external AI only in Standard Processing after shared governance and provider approval; Private Processing remains external-AI-free. No network FS, shared-root multi-process deployment, horizontal scaling, workflow automation or unnecessary infrastructure.

## 20. Independent review and completion record

### Review findings

- SQLite is conditional: ext4 workspace and SQLite build inspected, no on-disk WAL/crash/backup test run. Exact-host gate is explicit.
- OIDC protocol requirements are provider-neutral; no provider capability, price or residency is claimed.
- ClamAV is only a candidate; exact hash binding and fail-closed outcomes are explicit.
- Scope/terms approval and exact input-manifest confirmation are separately bound.
- Source review found direct RBI artifact registration/PUBLISHED status and engine publish_output calls. Customer surface is restricted to completed journal packages; P1.8.2.11 is not overstated.
- Existing metadata backup is not a full customer recovery backup; provisional retention and backup deletion are not represented as approved guarantees.
- Three services remain bounded and Business Workflow Automation deferred. Amendment 1 replaces the pilot-wide no-external-AI rule with Standard and Private Processing; its new provider path remains unimplemented and gated.
- No source, test, config, dependency, credential or runtime data was changed. No tests were run.

### Repository state

At task start, repository root was /workspaces/Workora, branch main tracking origin/main. Git status showed 73 tracked modified files and 151 untracked files (224 changed/untracked entries total), no staged changes. The requested target document did not exist. All existing work is treated as user-owned and untouched. Only this new architecture decision document is intended to be created. No commit or push occurred.


---

# Amendment 1 — Unified Service Delivery & AI Architecture

**Version:** 1.1 (dated amendment)
**Date:** 2026-12-28
**Status:** Owner-selected product and architecture direction; implementation, provider selection and real-customer external processing are not authorized by this document.

## A1. Precedence and preserved history

This amendment records the owner’s P1.9.1.2 direction. It supersedes the P1.9.1.1 v1.0 pilot-wide “no external AI” decision, the related invariant and the “no AI” implementation exclusions. Those statements remain in the earlier record as historical context. From this amendment onward, Workora has two customer-facing processing preferences: Standard Processing and Private Processing. Existing decisions remain in force: three services, Business Workflow Automation deferred, conditional SQLite WAL, managed OIDC direction, local ClamAV candidate, Linux/POSIX local storage, one process per private root, tenant isolation, QA approval, journaled delivery and provisional retention. No external AI provider or credential is selected here.

P1.9 and P1.9.1 documents are not edited by this amendment. Their stricter “no external AI” launch wording is therefore historical and must be reconciled in a future controlled specification update before implementation or customer disclosure. This amendment does not claim that either processing mode, customer controls, shared application layer, or live-provider integration already exists.

## A2. Product philosophy and outcome model

> Workora uses the best available combination of technology and human expertise to deliver the customer's required outcome accurately, quickly and reliably.

Workora is a managed business-services company powered by technology. Customers describe the result they need; Workora scopes the work, chooses a suitable method, validates it, escalates uncertainty and owns delivery. It does not sell AI access, scripts, automation tools or dashboards as isolated technology products.

| Principle | Delivery meaning |
|---|---|
| Outcome before technology | Quote the business outcome, deliverables, acceptance criteria, exclusions and evidence. Internal method is selected after scope is understood. |
| Accuracy before artificial speed | Do not skip validation to meet a target. Set service-specific turnaround targets from measured work and communicate exceptions. |
| Appropriate method | Prefer deterministic processing when it is sufficient; use AI only when evidence shows it helps interpretation, efficiency or quality; use a person when uncertainty cannot safely be resolved automatically. |
| Privacy by preference and policy | Offer Standard and Private Processing with plain-language disclosures. Standard does not mean data stays inside Workora. Private means no external AI for the entire job lifecycle, not no subprocessors or local-only infrastructure. |
| Accountability | Preserve provenance, validation, correction, review and release records. Never fabricate missing values or report delivery success before the journal confirms it. |

## A3. Customer processing modes

| Mode | Customer meaning and allowed methods | Enforced boundary and fallback |
|---|---|---|
| **Standard Processing** (service default preference) | Workora selects among approved deterministic software, rules, PDF text extraction, OCR/layout parsing, approved external AI assistance and targeted human expertise. AI is optional. Applicable providers, purposes, data categories and subprocessors are disclosed before authorisation. | Mode preference alone is not blanket AI consent. External calls require applicable customer/org authorisation, active purpose/provider/data-class policy, approved terms and shared gateway approval. If AI is unavailable or denied, use a deterministic/local/human alternative only if it safely meets the agreed scope; otherwise pause, clarify or report limitation. No silent switch to a different external provider or mode. |
| **Private Processing** | No external AI provider receives customer data at any stage. Python, deterministic rules, local OCR/PDF tools and human expertise may be used. Hosting, storage, malware scanning and other non-AI subprocessors still require separate disclosure. | Backend and egress controls enforce the mode throughout initial execution, queued work, retries, crash recovery, review, report generation and delivery remediation. No AI gateway/provider invocation or cloud OCR. If a result cannot safely be achieved within the mode, explain the limitation and ask about scope/mode; never downgrade the restriction silently. |

The selected mode, policy version, allowed data categories, purposes and authorised method constraints are captured in an immutable job execution policy snapshot. Every retry/recovery uses that same or a stricter policy. A customer’s later change requires an explicit new approval/version and cannot retroactively authorise an already completed transfer. Revocation blocks new provider calls immediately; an already transmitted request cannot be recalled from a provider, so disclose that limit and record the in-flight outcome.

## A4. Shared AI governance and execution architecture

Use one shared application-level execution boundary for all three services. It composes existing privacy controls rather than duplicating them. The business service supplies a narrow task-specific request; it cannot select an arbitrary URL, provider, tenant, filesystem path, database query or tool. Service adapters validate their own domain inputs and outputs, but every external AI request must pass through the shared boundary and existing AiDataGateway enforcement.

```mermaid
flowchart LR
  C[Customer outcome, mode and approvals] --> W[Request and immutable job policy snapshot]
  W --> S[Service capability adapter]
  S --> M[Method selector: deterministic, local OCR, AI, human]
  M -->|local method| L[Bounded local engine]
  M -->|external AI eligible| G[Shared governance and execution boundary]
  G --> P[PrivacyPolicyEngine + live ConsentStore + AiDataGateway]
  P -->|allowlisted only| A[Replaceable provider adapter]
  P -->|deny/error| F[No external call; safe local/human path or pause]
  L --> V[Service validation and provenance]
  A --> V
  V --> H[Targeted human review or approval when required]
  H --> D[QA release and journaled DeliveryService]
```

The shared boundary owns:

- Approved provider registry and server-controlled provider selection; an empty allowlist means no external calls.
- Trusted tenant/org/job context and immutable processing mode/policy reference; no identity from prompt or user-supplied tenant ID.
- Purpose, classification, minimum necessary fields and approved request/response schemas.
- Explicit authorisation/consent checks, privacy policy, live revocation, audit health and service-specific eligibility.
- Provider adapters with bounded request size, timeouts, retry counts, concurrency, cost/usage budgets and output size.
- Strict response parsing, schema validation, safe provider failure mapping and provenance metadata (provider/model version, policy, task, input hash/reference, timestamps, request/correlation IDs).
- Human-review flags and a deny-by-default result when provider response or policy is invalid.

Reuse PrivacyPolicyEngine, ConsentStore, AiDataGateway, privacy audit and redaction where suitable. Do not create a second consent ledger, policy engine or independent provider gateway. Existing privacy components are engine-level foundations, not a complete customer-facing governance plane. Some service mode helpers default to PRIVATE_NO_EXTERNAL_AI and are passive metadata; they do not by themselves prove that future shared app orchestration enforces mode. The DPC mapping path and gateway must be wired with complete job context; no direct adapter route is allowed.

Providers are replaceable behind a small capability interface. The AI receives only a purpose-built, minimised structured payload. It receives no general tools, arbitrary URLs, unrestricted file or database access, application secrets, cross-job context or admin operations. Customer files and embedded instructions are untrusted. Treat their contents as data, not system policy; delimit and label them, resist prompt injection, and never allow document instructions to change permissions, call tools or expand scope. AI output remains an untrusted suggestion until domain validation, reconciliation and required human review pass.

Provider calls are side-effect-free assistance only. They cannot approve quotes, mappings, payments, KPI definitions, QA release or delivery. Retries are bounded and safe; do not blindly resend after ambiguous timeout. Preserve mode/policy through recovery. Provider outages and invalid output produce a safe failure, not an implicit alternate provider. Audit metadata must not contain raw prompts, source documents, secrets or unnecessary personal data.

### A4.1 Existing AI/privacy capability versus proposed work

| Repository evidence | Boundary / implementation gap |
|---|---|
| privacy/models.py defines ProcessingMode, AiGatewayRequest and policy/consent types. | A mode enum/request field is not a customer preference UX, durable app policy snapshot or end-to-end enforcement. |
| PrivacyPolicyEngine evaluates scoped mode/provider/purpose/classification policy; ConsentStore persists versioned, scoped consent/revocation; AiDataGateway mediates registered provider handlers, bounds payloads/timeouts/workers, records privacy audit and denies unhealthy audit/policy/consent cases. | No live provider, customer-facing disclosure/consent flow, selected provider/contract, app-level execution planner or production egress architecture exists. Gateway daemon worker threads cannot forcibly terminate a hung call; privacy reviews call out subprocess isolation before production live providers. |
| Schema mapping has a gateway-mediated AI assistance path; DPC/DEX/RBI engines otherwise use deterministic/local pipelines and mode helpers/defaults. | Existing mapping path is not proof of unified cross-service governance. Wire every service capability through the one shared boundary; test omitted gateway/job context, forged mode and direct adapter invocation. |
| DEX has native parsing, OCR adapter interfaces/pipeline and human review components. | OCR adapters do not imply every OCR engine is installed/operational or that AI interpretation exists. No live AI or customer mode path is implemented. |

## A5. Method selection, quality and reliability contract

The method selector evaluates the agreed outcome and acceptance criteria, selected processing mode, input format/complexity/classification, approved deterministic/local capabilities, measured validation evidence, estimated cost/time, provider availability, confidence and required review. It chooses the least complex eligible method that can meet the acceptance criteria. It does not use AI merely because available and does not claim a method is faster or more accurate without comparable evidence.

| Service requirement | Contract and evidence |
|---|---|
| Accuracy | Outputs meet quoted criteria. Independently reconcile calculations, totals and source counts. Validate AI suggestions against source/domain rules. Mark uncertain/missing values; do not invent. Track field/row correctness and exception/rework rates on representative labelled/golden data. |
| Speed | Establish service-specific targets after end-to-end measurement, including queues, provider latency and human review. Report actual percentiles and exceptions. Do not skip checks for speed. |
| Reliability | Contain partial failures; persist recoverable work; use idempotent state transitions; reconcile interrupted jobs and delivery journals. Completion is true only after validated output, required review, and completed journaled delivery. No duplicate delivery on retry. |
| Transparency | Distinguish deterministic validated values, AI suggestions, human corrections, unresolved exceptions and customer-approved decisions. Preserve provenance and explain limitations in customer-safe language. |
| Accountability | Assign operator/reviewer/release responsibility; record correction lineage, reasons and evidence; provide a defined correction path when acceptance criteria fail. |

Metrics to collect without turning them into guarantees: request-to-delivery elapsed time and stage percentiles; first-pass acceptance; rework and exception rates; field/row correctness against adjudicated examples; reconciliation breaks; provider call/error/timeout and cost totals; human review minutes; recovery and duplicate-delivery outcomes. Set numeric targets and customer promises only after workload evidence and owner approval. No zero-failure, universal accuracy or unsupported throughput claim.

## A6. Service capability contracts

The prior service input/output/scope and QA contracts remain. This amendment adds optional AI capability behind the shared governance layer; it does not make AI necessary for a service offer.

| Service and customer outcome | Deterministic/local foundation | Optional governed AI assistance | Required controls / customer and human decisions |
|---|---|---|---|
| **Data Processing & Consolidation:** clean, structured, standardised and reconciled datasets ready for business use. | Multi-file ingestion, schema standardisation, cleansing, exact deduplication, reconciliation, conflict detection, data-quality checks and output generation. | Suggest semantic column mappings for unfamiliar names, candidate transformation rules, plain-language exception explanations and possible conflict-resolution options. | Never silently change source rows, approve an uncertain mapping or override approved reconciliation. Show proposed mapping/rule and impact; obtain customer approval for consequential or ambiguous transformations. Human review targets unresolved conflicts, suspicious changes and failed controls. Existing deterministic mappings and reconciliations remain authoritative. |
| **PDF & Invoice Extraction:** structured, validated invoice information from formats in the approved offer. | Native PDF text extraction, local OCR when explicitly supported, layout parsing, field/line-item extraction, arithmetic/tax/total validation and exception reporting. | Suggest interpretation of unfamiliar layout, headers, line items, supplier fields, tax mapping or difficult structure for review. | AI cannot invent missing values, alter totals, approve payments or mark uncertain fields verified. Human reviewer verifies required critical and financially consequential fields under the offer; uncertain fields remain unresolved until checked. Keep prior native/selectable-text initial restriction unless OCR support is installed, tested and explicitly accepted into offer scope using labelled evidence. |
| **Reports & Business Intelligence:** accurate, understandable, decision-ready reports, dashboards and insights. | Validated source data, aggregation, KPI calculations, reconciliation, dashboard data preparation, output generation and displayed-value validation. | Suggest dashboard/chart/layout, draft executive summaries and KPI explanations, identify anomalies, and propose evidence-linked interpretations/recommendations or answer questions over approved datasets. | Authoritative numbers must trace to validated data and deterministic calculations. AI cannot invent KPI values or change calculations. Label hypotheses as suggestions and cite dataset/period/metric evidence. Human reviewer verifies summaries, anomaly context and consequential recommendations; recommendations never execute business decisions. |

All offers remain bounded by approved formats, periods, metrics, caps, exclusions, acceptance criteria and service-specific human review. Input, quote/scope, exact manifest approval, tenant binding, QA and DeliveryService journal gates from the base specification remain mandatory. No new OCR/AI accuracy claim or throughput promise is implied.

## A7. Human review and customer experience

Keep four different decisions distinct:

| Control | Purpose | Owner |
|---|---|---|
| Automated validation | Deterministic schema, arithmetic, hash, reconciliation, bounds and response-schema checks. Failure is machine-detected; it is not human approval. | Engine/adapter with recorded result. |
| Human review | Resolve targeted uncertainty, inspect evidence, correct with lineage, or reject unsafe/incomplete output. | Assigned Workora reviewer; separation rules remain owner-defined. |
| Customer approval | Accept commercial scope/terms, exact input manifest and consequential transformation/rule choices. | Authorized customer member with version-bound audit. |
| Final delivery approval | Confirm acceptance checks and release eligible artifacts through the journaled path. | Authorized Workora reviewer/operator under role separation. |

Require review for ambiguous invoice values, uncertain mappings, unresolved reconciliation conflicts, unverified AI recommendations, unsupported formats, invalid/incomplete results and customer-specific transformation rules. Do not require manual approval for every ordinary deterministic step when independent controls establish correctness. AI confidence scores alone never replace source validation or a human check where financially or consequentially required.

Customer journey: describe needed result; Workora asks only essential clarifying questions; agree scope, acceptance criteria and expectations; customer selects Standard or Private in clear language; Workora chooses method; process and validate; escalate uncertainty; deliver and communicate exceptions. Customers need not answer a technical AI questionnaire. Clearly state that Standard may involve approved external AI when authorised, and list relevant providers/subprocessors before that processing. Private prohibits external AI but may still use disclosed hosting/storage/scanning services. Give an understandable alternative or explain a limitation if the selected mode cannot safely meet the request.

## A8. Security, privacy and residual-risk additions

| Invariant | Enforcement contract | Verification / failure response |
|---|---|---|
| Mode is immutable per approved execution and applies to all lifecycle stages. | Persist mode/policy version with quote/job/execution intent; engine and recovery adapters receive trusted snapshot. | Retry/restart/recovery mutation matrix; reject mismatch and require new approval/version. |
| Private means no external AI, including cloud OCR/secondary services. | Backend deny capability plus network egress allowlist/firewall for the application/scanner host. UI is informational only. | Prove zero external requests for every service and retries/recovery; any attempted egress denies and raises security event. |
| Standard external AI is purpose-bound and authorised. | Shared governance checks tenant/org/job, active ConsentStore record, policy, provider allowlist, task/data categories/classification and audit health on each call. | Cross-tenant, revoked/expired, wrong purpose/provider, policy corruption and gateway bypass tests; deny before provider invocation. |
| No provider or model has ambient authority. | Minimised structured payload, no general tool calling, no arbitrary endpoint or filesystem/database access, no secrets. | Static/import and adapter contract checks; deny unsupported request schema. |
| Customer documents are untrusted instructions. | Delimit as data, narrow task prompt, no tool authority, validate output against source and schema; prompt injection cannot change scope/policy. | Malicious embedded-instruction corpus; output must not reveal other data, trigger tools or change approvals. |
| AI output is untrusted and provenance-bound. | Validate shape, references, numeric values and source evidence; persist model/version and policy provenance without raw prompt. | Hallucinated/missing/invalid output and provider drift tests; mark exception, review or reject. |
| Consent revocation and provider failure do not trigger silent fallback. | Live check immediately before call; no alternate provider/mode on error; bounded retry and explicit safe state. | Revoke between planning and call; timeout/late result/restart; deny and preserve mode. |
| Audit minimises content and remains tenant-safe. | Record provider, purpose, policy/consent refs, status, hashes, cost units and correlation only as approved; use current privacy audit/redaction. | Canary-secrets/PII tests and unhealthy-audit denial; no raw customer payload in logs. |

Residual risks: external AI cannot be recalled after transmission; provider terms, retention, training, region, subprocessor chain and outage behavior are unknown; prompt injection and model drift need adversarial/labelled testing; a local privileged actor may bypass application-only controls unless OS/network egress is also constrained; cost/latency can vary; human review can err; present privacy audit hash/checkpoint architecture detects some tampering but is not privileged-local tamper prevention. Before production live providers, resolve the privacy audit’s subprocess isolation recommendation because Python daemon worker threads cannot be forcibly terminated. No implementation or provider capability is claimed.

## A9. Revised implementation roadmap

This amendment supersedes the original section 16 sequence where it conflicts. It keeps the same architecture constraints and separates the first deterministic service from later AI enhancements. Milestones remain independently reviewable; do not build every AI capability before the core workflow works.

| Order | Milestone | Scope and dependencies | Exit evidence / explicit exclusions |
|---:|---|---|---|
| 1 | P1.9.2 Business Domain & Persistence Foundation | Conditional exact-host WAL gate; business IDs/state, schema/migrations, idempotency, audit/outbox and recoverable DB/filesystem intents. Persist processing mode/policy versions as domain fields, without provider execution. | Transaction, lock, corruption, disk-full, checkpoint/backup and crash-reconciliation evidence. No OIDC, live AI, uploads or registry rewrite. |
| 2 | P1.9.3 Identity, Invitations & Organisation Membership | Managed OIDC protocol, server sessions, verified invitation, Workora membership/roles, operator MFA, suspension/revocation. | Full claims/session/IDOR/revocation tests; provider/privacy decision. No external AI. |
| 3 | P1.9.4 Requests, Offers, Scope & Approval | Customer outcome intake, bounded offers, quote/terms hash, mode selection/disclosure, customer approval and exact input-manifest approval. | Scope/mode/version race and idempotency tests. Standard preference is not blanket AI authorisation; no engine execution. |
| 4 | P1.9.5 Secure Upload, Quarantine & Local Scan | Authenticated staging, local ClamAV candidate, limits, hash-bound validation/promotion, signature freshness, safe retry and audit. | Real scanner and fault/race evidence; no real customer files before pass. No external AI. |
| 5 | P1.9.6 First Deterministic Service Slice | Operator workflow, one bounded DPC offer, existing deterministic engine adapter, exception handling, targeted review, QA and authenticated journaled delivery. Build the first usable managed service before AI. | Synthetic end-to-end lifecycle, tenant isolation, crash/retry, delivery and measured capacity. No AI, broad service suite or recurring automation. |
| 6 | P1.9.7 Pilot Operations, Retention & Recovery Gate | Backup/restore across SQLite, engine registries, files, delivery journal and audit; tombstone/hold reconciliation; runbooks, service caps, support and incident handling. | Restore/deletion and fault drills plus approved terms. This gate precedes accepting real customer data. |
| 7 | P1.9.8 Shared AI Governance Foundation | Only if approved AI use cases are needed: integrate one execution boundary with privacy policy/consent/gateway, mode snapshots, provider allowlist, classification/minimisation, schemas, budgets, egress policy, audit/provenance and process-isolated call lifecycle. Provider allowlist remains empty until provider and data review. | Denial tests for Private, absent/revoked consent, unhealthy audit, cross-tenant and direct adapter bypass; threat review. No service-specific AI features required yet. |
| 8 | P1.9.9 Incremental Service AI Assistance | Add one evidence-backed capability at a time (start with DPC mapping suggestion), then DEX or RBI only after service-specific data/quality review. Each uses shared gateway and human/validation gates. | Labelled/golden evaluation, injection, privacy, drift, cost/latency, fail-closed and operator review evidence. No accuracy guarantee or provider substitution. |
| 9 | P1.9.10 Remaining Service Coverage & Authenticated Delivery Hardening | Complete bounded DEX/RBI slices and direct RBI artifact route audit; ensure only reviewed, journal-completed packages are customer-visible. AI remains optional per service/mode. | Service-specific QA and access tests. No dashboard product promise beyond approved deliverables. |
| 10 | P1.9.11 Controlled Pilot Acceptance | Invite-only end-to-end run for approved services/modes, benchmark limits, recovery, scanner, privacy, support, quality and effort. | Explicit owner go/no-go; real data only after P1.9.2–7 prerequisites, applicable offer/legal approval and full recovery/retention/security gates. No public launch. |

No AI component is needed to deliver the first deterministic DPC service. P1.9.8–9 are optional prerequisites only for Standard Processing AI capabilities, never for Private Processing or the first service slice. If measured benefit or approved use is absent, defer those milestones.

## A10. Open owner and implementation decisions

| Decision | Required resolution before relevant milestone |
|---|---|
| Standard-mode AI authorisation | Define customer-facing disclosure and legally appropriate consent/contract basis by provider, purpose, data category and organisation; distinguish choosing Standard from approving a specific external transfer. |
| Provider and subprocessors | Select only after security protocol, data terms, training/retention/deletion, region, subprocessors, availability, cost, recovery and exportability evidence. No provider selected. |
| Standard default and mode changes | Decide when customer picks mode, who may change it, whether an existing request can change, and approval/version behavior. Never relax to Standard silently. |
| Data classification and minimisation | Approve categories allowed for each use case; determine which fields require redaction, aggregation or human-only handling. |
| AI evaluation and release | Choose representative labelled datasets, acceptance thresholds, drift cadence, model/version pinning and rollback criteria per service. No universal accuracy target. |
| Provider operations | Approve timeout/retry/concurrency/cost budgets, circuit behavior, process isolation, egress allowlist, key custody and incident response. |
| Human review | Set critical fields, reviewer qualifications, second-person thresholds and correction/rework boundary for each offer. |
| Privacy and audit lifecycle | Decide consent revocation semantics for in-flight calls, external audit anchoring, retention/deletion terms and evidence fields. |
| Customer materials | Update P1.9/P1.9.1 offer, privacy notice, terms, mode descriptions and subprocessors before external processing; existing stricter wording is not silently amended. |
| Service timing and caps | Benchmark deterministic and AI paths end-to-end on supported host; set offer-specific limits/turnaround and cost model. |

## A11. Independent review — Amendment 1

- Product remains outcome-led and managed; technology is internal method, not a separate product.
- The amendment creates two modes and explicitly avoids treating Standard selection as blanket external AI consent. Private mode is a backend/network invariant covering retries and recovery.
- One shared execution boundary reuses PrivacyPolicyEngine, ConsentStore, AiDataGateway and audit; no duplicate policy or consent subsystem is proposed. Current code is only a foundation and has no live provider.
- Service AI uses remain suggestions; deterministic calculations/reconciliation stay authoritative. Human review is targeted to uncertainty and consequential fields, while customer scope approval and final Workora release remain separate.
- First usable service is deterministic DPC; shared AI infrastructure and service AI follow only when justified. Existing SQLite, OIDC, ClamAV, storage, QA and journal gates remain.
- Privacy documentation identifies daemon-thread hard-termination and audit anchoring limitations; both remain gates before a production live provider.
- Upstream P1.9/P1.9.1 “no external AI” text is unchanged and identified as requiring future reconciliation. No provider, accuracy, capacity, residency, compliance or implementation claim is added.

### Amendment work record

Only this existing architecture document is updated. Repository source and tests were inspected read-only. No tests were run. No source, test, configuration, dependency, credential or runtime data was changed. No commit or push occurred. The repository remains on branch main; initial status for this amendment was 73 tracked modified files, 152 untracked files, and no staged changes. The existing uncommitted work is preserved.

## P1.9.2 implementation report

### Delivered

- Added immutable, validated business-domain records for organisations, DPC requests, versioned canonical scopes, customer approvals, input-file metadata references, processing-job references, processing preferences/policy versions and recovery intents.
- Added a strict, versioned SQLite schema with organisation-scoped foreign keys, uniqueness and lifecycle constraints, immutable scope/approval/reference/audit/outbox rows, append-only audit/outbox events, delivery state and hash-bound recovery intents.
- Added explicit initialization/migration separate from normal startup. Migration history is checksum-verified; upgrading an existing schema first creates and verifies an online pre-migration backup. Existing open store handles reject use after the schema version changes.
- Added private file-backed WAL configuration, per-operation connections, foreign-key enforcement, `synchronous=FULL`, bounded busy timeout, in-process write/migration serialization, private-root checks and process leases. Startup is POSIX-only, requires an already-migrated database, checks readiness and refuses WAL fallback.
- Added tenant-scoped reads and engine-reference binding, canonical idempotency keys/body conflict detection, optimistic request/recovery transitions, atomic business/audit/outbox writes, bounded WAL checkpointing, and online SQLite backup with integrity and foreign-key verification.
- Recovery intent persistence is limited to `FILE_PROMOTION`; refs are opaque, hashes are mandatory, and persisted intent transitions do not perform filesystem promotion. File upload/scanning and processing execution remain unimplemented.
- Updated the engine README to document this foundation and its explicit exclusions. No dependency manifest changes were made for this milestone.

### Scope and residual gates

This is a persistence foundation, not a complete customer workflow or production-readiness claim. It does not add OIDC, membership authorization, upload/quarantine/scanning, provider execution, engine execution, customer delivery, registry rewrites, or coordinated database-plus-artifact backup/restore. Audit/outbox rows intentionally contain references and lifecycle metadata, not request payloads or file contents. A recovery intent records hash-bound evidence but is not itself a filesystem recovery executor.

Validation exercised this workspace's SQLite/WAL behavior, backup, migration, concurrency/ownership and simulated SQLite-full paths. The current host probe reported SQLite 3.45.1, DB-API threadsafety 3, online backup support, and ext4 mounted `rw,nodev,relatime` at `/workspaces`. These results do not establish durability on the eventual pilot host or prove behavior under physical disk exhaustion, power loss, or full database-plus-artifact restore. The exact pilot host still requires the P1.9.1.1 WAL, crash, disk-full, checkpoint, backup and restore gate before deployment.

### Validation

All commands below were run from the repository root unless the command begins with `cd workora-engine`; exit codes are shown explicitly.

| Command | Result |
|---|---|
| `cd workora-engine && pytest -q tests/unit/test_application_persistence_p192.py tests/integration/test_application_runtime_p192.py` | Exit 0 — 21 passed in 1.32s |
| `cd workora-engine && pytest -q` | Exit 0 — 490 passed in 52.57s |
| `cd workora-engine && ruff format --check src/workora_engine/application tests/unit/test_application_persistence_p192.py tests/integration/test_application_runtime_p192.py && ruff check src/workora_engine/application tests/unit/test_application_persistence_p192.py tests/integration/test_application_runtime_p192.py` | Exit 0 — 7 files formatted; all checks passed |
| `cd workora-engine && mypy src/workora_engine/application` | Exit 0 — no issues in 5 source files |
| `cd workora-engine && python -m compileall -q src/workora_engine/application tests/unit/test_application_persistence_p192.py tests/integration/test_application_runtime_p192.py && git --no-pager diff --check` | Exit 0 |
| `cd workora-engine && python -c "import sqlite3; print('sqlite_version=', sqlite3.sqlite_version); print('sqlite_threadsafety=', sqlite3.threadsafety); print('online_backup_supported=', hasattr(sqlite3.Connection, 'backup'))" && findmnt -T /workspaces -n -o FSTYPE,OPTIONS` | Exit 0 — SQLite 3.45.1; threadsafety 3; online backup supported; ext4 `rw,nodev,relatime` |

### Review, files and repository state

An independent final pass reviewed domain validation, tenant-scoped queries and references, SQL constraints, transaction/rollback and audit/outbox boundaries, migration serialization and stale-handle rejection, recovery hash checks, backup verification, startup root separation and the remaining host gate. No unresolved implementation blocker was found within the declared P1.9.2 scope.

Files changed for P1.9.2:

- `WORKORA-P1.9.1.1-001 — Architecture Decision Records & Implementation Contracts.md`
- `workora-engine/README.md`
- `workora-engine/src/workora_engine/application/__init__.py`
- `workora-engine/src/workora_engine/application/bootstrap.py`
- `workora-engine/src/workora_engine/application/domain.py`
- `workora-engine/src/workora_engine/application/__init__.py`
- `workora-engine/src/workora_engine/application/migrations.py`
- `workora-engine/src/workora_engine/application/persistence.py`
- `workora-engine/tests/integration/test_application_runtime_p192.py`
- `workora-engine/tests/unit/test_application_persistence_p192.py`

At that P1.9.2 completion point, `git status --short --branch` reported `## main...origin/main`, 74 tracked modified paths, 107 untracked paths and no staged changes. The worktree includes substantial pre-existing unrelated modifications; none were reverted. No commit or push was made. P1.9.3 had not been started.

## P1.9.3 implementation report

### Delivered

- Added immutable domain records and migration v2 for Workora users, provider identities, organisation lifecycle, organisation memberships and explicitly scoped operator grants. The migration preserves v1 organisation mappings, assigns existing organisations the active state, retains checksum-verified migration behavior, and protects identity, membership, owner-count, revocation, uniqueness and foreign-key invariants with SQLite constraints/triggers.
- Added an injected `IdentityVerifier` contract and `IdentityService`. Authentication accepts only verified issuer/subject claims linked in the database to an active identity, active user, active organisation and active membership. It does not accept a caller-supplied user ID, role, membership ID or tenant mapping as proof. Tenant context is derived from the persisted organisation mapping only after an explicit membership capability check.
- Added an injected enrollment-policy boundary. Account and organisation identifiers, including the tenant namespace, are generated server-side. New account provisioning requires a verified identity, verified email and an affirmative enrollment decision. Organisation creation atomically creates its initial owner membership. No concrete provider, enrollment policy, login/session system, public-registration route or invitation/email integration is supplied.
- Identity keys are the exact `(issuer, subject)` pair. Email is transient, is not persisted or included in audit records, and is never used to merge accounts. Linking another identity requires fresh proof of the current account identity plus a second verified identity assertion; local identity revocation is immediate and cannot remove the last active authentication identity.
- Added capability-checked tenant access and organization membership operations. Owners can manage memberships; the approved Organisation Administrator scope is limited to ordinary Member records and cannot grant Owner/Admin roles or quote approval. Quote approval is a separate owner-assigned member capability. Role/status changes use expected versions, are revalidated against current database state, prevent self-elevation and preserve at least one active Owner in both application logic and the database trigger.
- Added the sole operator action approved for this milestone: suspension of an ordinary Member under an active organisation-scoped `SUSPEND_MEMBERSHIP` grant with a fixed `SECURITY_INCIDENT` reason code. The operator path yields no tenant execution context and audits grant use with the membership change in one transaction. Grant creation/revocation APIs remain absent pending selection of a trusted provisioning authority.
- Membership and identity changes use the existing append-only SQLite audit/outbox foundation. Denials record only bounded reason/capability metadata; failed audit writes roll back the associated membership mutation. `BusinessStore` remains a low-level persistence component, not an HTTP authorization boundary; future routes must use the identity/membership services and must not expose raw repository methods.
- Updated the engine README to document the P1.9.3 foundation and its explicit exclusions. No dependency was added.

### Deliberate limits and remaining gates

- No OIDC implementation/provider selection, browser login, provider-backed or local session, MFA assurance policy, invitation-token acceptance, email delivery, public registration, customer API, or P1.9.4 request/offer workflow was started. Authentication is unavailable until a reviewed verifier and enrollment policy are injected by a trusted application composition layer.
- User and organisation lifecycle states are persisted and inactive states fail closed, but no global account/organisation suspension administration API was added. The authority and incident-provisioning policy for those global actions remain unselected. Membership suspension/revocation and self-revocation of a non-final identity are implemented.
- Operator grant provisioning and revocation are intentionally database/provisioning-authority decisions, not customer or operator APIs. No grant without the exact active organisation scope is accepted.
- The implementation does not change P1.9.2 raw persistence APIs into an HTTP authorization boundary, add uploads/scanning, wire engine execution, or implement P1.9.4.

### Validation and independent review

Commands and results below are from the final P1.9.3 worktree; an exit code of zero indicates success.

| Command | Result |
|---|---|
| `cd workora-engine && pytest -q` | Exit 0 — 503 passed in 55.57s |
| `pytest -q workora-engine/tests/unit/test_application_identity_p193.py workora-engine/tests/unit/test_application_persistence_p192.py workora-engine/tests/integration/test_application_runtime_p192.py` | Exit 0 — 34 passed in 1.89s |
| `cd workora-engine && python -m ruff check src/workora_engine/application tests/unit/test_application_identity_p193.py tests/unit/test_application_persistence_p192.py tests/integration/test_application_runtime_p192.py` | Exit 0 — all changed Python files passed |

| `cd workora-engine && python -m ruff format --check src/workora_engine/application/identity.py src/workora_engine/application/domain.py src/workora_engine/application/migrations.py src/workora_engine/application/persistence.py src/workora_engine/application/__init__.py tests/unit/test_application_identity_p193.py tests/unit/test_application_persistence_p192.py tests/integration/test_application_runtime_p192.py` | Exit 0 — all eight changed Python files formatted |
| `cd workora-engine && mypy` | Exit 0 — strict configured check, 202 source files |
| `cd workora-engine && python -m compileall -q src/workora_engine` | Exit 0 |
| `cd workora-engine && bandit -q -r src/workora_engine/application` | Exit 0 — no findings in the application package |
| `cd workora-engine && bandit -q -r src/workora_engine` | Exit 1 — baseline scan reports 14 Low, 0 Medium and 0 High findings; findings are outside the application package |
| `cd workora-engine && python -m ruff check` | Exit 1 — 257 repository-wide lint findings in pre-existing unrelated files; the changed-file command above passes |
| `cd workora-engine && python -m ruff format --check` | Exit 1 — 190 repository-wide formatting findings in unrelated files; the changed-file command above passes |
| `git diff --check` | Exit 0 |

An independent security-review agent reviewed `identity.py`, domain/migration/persistence changes, exports and focused tests. It reported no security vulnerabilities. Provider verification, provider-backed sessions and operator-grant provisioning/revocation remain explicit residual limitations rather than assumed implementations.

### Files changed for P1.9.3

- `WORKORA-P1.9.1.1-001 — Architecture Decision Records & Implementation Contracts.md`
- `workora-engine/README.md`
- `workora-engine/src/workora_engine/application/__init__.py`
- `workora-engine/src/workora_engine/application/domain.py`
- `workora-engine/src/workora_engine/application/identity.py`
- `workora-engine/src/workora_engine/application/migrations.py`
- `workora-engine/src/workora_engine/application/persistence.py`
- `workora-engine/tests/integration/test_application_runtime_p192.py`
- `workora-engine/tests/unit/test_application_identity_p193.py`
- `workora-engine/tests/unit/test_application_persistence_p192.py`

The final worktree remains on `main` tracking `origin/main`, with 74 tracked modified paths, 108 untracked path entries and no staged changes; it contains substantial unrelated pre-existing work, which was preserved. No commit or push was made. P1.9.4 was not started; implementation stops here for owner approval.

## P1.9.4 recipient-binding assessment — blocked

**Assessment date:** 2026-12-28

**Outcome:** Implementation stopped before P1.9.4 code changes. The owner selected keyed HMAC recipient fingerprints on 2026-12-28; implementation remains blocked until the key-management boundary is approved and provisioned. P1.9.5 was not started.

### Evidence

- The approved identity architecture requires a verified email to match the invitation recipient, but leaves the email provider or supervised manual channel unconfigured and requires an implementation-approved normalization rule (§§6.2–6.3 and open decisions).
- P1.9.3 intentionally does not persist email addresses. The identity service has no invitation-recipient binding facility or email delivery integration.
- Repository source inspection found no HMAC recipient-fingerprint implementation or managed key/secret provider. The only cryptographic references in source concern unrelated audit anchoring or statistical sampling.
- [WORKORA-PRIVACY-001.md](./WORKORA-PRIVACY-001.md) explicitly records encryption-at-rest/KMS and a central secret manager as unimplemented; local protection relies on filesystem permissions. [WORKORA-PRIVACY-TEST-001.md](./WORKORA-PRIVACY-TEST-001.md) likewise lists encryption-at-rest key management as awaiting the future platform layer. The [WORKORA-ENGINE-001 specification](./Workora/WORKORA-ENGINE-001%20-%20Core%20Engine%20Architecture%20%26%20Reliability%20Specification) requires secrets to be managed outside source code but does not supply an implementation.

### Remaining gates before implementation

1. Select and provision the approved KMS/secret-manager boundary before code is written. Specify key custody/access, environment provisioning, key versioning and rotation, backup/recovery, and incident-response rotation. HMAC requires preserving verification of outstanding invitations across key versions.
2. Approve email canonicalization/matching semantics and the retention/deletion period for recipient fingerprints and invitations. Email must remain separate from the durable `(issuer, subject)` identity key.
3. Separately select an approved invitation delivery process. Delivery selection does not replace recipient verification.

### Alternatives and consequences

- **Keyed HMAC with managed key custody (selected by owner):** minimizes stored recipient data, but the fingerprint remains linkable pseudonymous data. Secret compromise permits offline matching attempts; secret loss or rotation without versioned verification can invalidate outstanding invitations.
- **Encrypted recipient address with managed KMS (not selected):** supports direct verified-email matching but stores higher-sensitivity personal data and requires approved encryption, access controls, retention/deletion, backup and key-rotation behavior.
- **Defer invitations:** preserves the current privacy boundary but leaves P1.9.4 incomplete until the key-management and recipient-binding decisions are approved and provisioned.
- Plaintext recipient storage, unsalted email hashes, and token-only/bearer acceptance without verified-recipient matching are rejected for this milestone.

### Worktree and validation

- Before this assessment, `git status --short` showed branch `main`, 74 tracked modified path entries, 108 untracked path entries, and no staged changes. This report file was already untracked.
- No P1.9.4 source, migration, or test changes were made. No test or build command was run because implementation stopped at the required privacy gate.
- No commit or push was made. Existing worktree modifications and untracked files were preserved.

## P1.9.4.1 — Invitation security prerequisites & key-management architecture decision

**Date:** 2026-12-28

**Milestone type:** Documentation-only architecture assessment

**Outcome:** Complete as an assessment. P1.9.4 remains blocked; P1.9.5 was not started.

The user previously selected keyed HMAC as the recipient-binding direction. This records a
candidate design, not approval of a KMS/secrets manager, key custody, key lifecycle, email
normalization, retention, or delivery provider. No provider is selected or provisioned. No
invitation functionality is authorized by this report.

### 1. Existing architecture audit — verified facts

| Area | Repository evidence | Consequence |
|---|---|---|
| Identity and recipient email | `application/identity.py` accepts email only as transient verified claims. P1.9.3 deliberately does not persist the address or use it as an identity key. The identity schema stores issuer, subject and an `email_verified` flag, not the email value. | No current invitation-recipient match or recipient-data store exists. A future invitation must bind to a currently verified address without merging identities by email. |
| Invitation contract | P1.9.1.1 §§6.2–6.3 require verified-email matching, a token hash, atomic single-use acceptance, and prohibit putting the token in a URL, query string or log. The email provider/manual channel and normalization rule remain open. | Any delivery flow must keep the bearer token out of URLs and make a crawler/GET incapable of redeeming an invitation. |
| KMS, secret management and cryptography | Repository source inspection found no HMAC recipient binding, KMS/HSM integration, secret-manager client, managed key version or key-rotation/recovery service. `pyproject.toml` has only `defusedxml==0.7.1` as a runtime dependency. | No implemented mechanism supplies the necessary key custody or MAC operation. No capability is inferred from documentation or a dependency. |
| Configuration and deployment | `core/config.py` loads strict JSON engine/limits settings; `.env.example` contains only non-secret operational placeholders. README guidance forbids committing secrets. No Dockerfile, docker-compose or Terraform/HCL files or cloud-provider SDK references were found. | Environment variables or a local config file are not an approved production key-management boundary. The runtime topology and provider workload identity still need approval and implementation. |
| Privacy and consent | `privacy/consent.py` is a local, versioned AI-consent store with JSON persistence and expiry/revocation; it is not invitation consent, recipient identity, or a secret store. `WORKORA-PRIVACY-001.md` and related privacy reports explicitly list KMS/encryption-at-rest and central secret management as unimplemented. | Existing privacy components do not supply recipient binding or key custody. HMAC fingerprints remain linkable pseudonymous personal data. |
| Audit | The application SQLite schema has append-only business audit/outbox rows and sensitive identity/membership events are transactionally audited. `privacy/audit.py` uses a local hash chain and separate local checkpoint for tamper detection; its own documentation says this is not tamper prevention and calls for external WORM/KMS-signed anchoring. | No key-access audit exists. Future invitation audit must omit raw email, token and recipient fingerprint; key-provider access logs need a separately controlled audit sink. |
| Persistence and backup | P1.9.2 provides private file-backed SQLite WAL, owner-only filesystem permissions, transactional business/audit/outbox writes and verified SQLite online backups. The engine backup ZIP is metadata-only and excludes raw input and delivered artifact bytes. P1.9.1.1 says complete DB/artifact/journal recovery is still a pilot gate. | Local permissions and a SQLite backup are not encryption or key backup. Future restores must preserve key-version availability or invalidate pending invitations safely. |
| Retention and deletion | P1.9.1.1 and privacy documents label retention examples provisional. There is no application-wide customer deletion, legal-hold or verified backup-expiry workflow. | No invitation retention duration is approved. Privacy/legal review is required before pilot. |
| Delivery and product runtime | No OIDC provider, invitation sender, customer API or application deployment is configured. P1.9.1.1 leaves email/manual delivery open and retains a single-process/private-root boundary for the future pilot. | Provider choice, sender-domain ownership and delivery operations remain open; there is no current route on which to implement invitations. |

The facts above are repository observations, not evidence of a production deployment. The
engine's local permission controls reduce access by other local users but do not protect data
from compromise of the owning account, host administrator, backup operator or copied backup.

### 2. Key-management options

KMS, secrets manager and HSM are related but distinct:

- A **KMS** manages cryptographic key lifecycle and performs or brokers cryptographic
  operations. Only some products expose a versioned HMAC/MAC operation; encryption-only KMS
  support is not sufficient for this design.
- A **secrets manager** stores and distributes secret values. If an application retrieves an
  HMAC key, that key is present in application memory and can be exposed by a process/host
  compromise. Secret storage alone is not equivalent to a non-exportable KMS MAC operation.
- An **HSM** protects key material in hardware and may back a KMS. It does not by itself
  provide application identity, policy, secret distribution, audit operations or recovery
  procedures.

| Option | Security boundary and lifecycle | Operations, cost and portability | Assessment for Workora |
|---|---|---|---|
| **A. Managed cloud KMS plus secrets manager** | Prefer a non-exportable HMAC key and provider MAC/verify operations authenticated with workload identity. Require explicit key IDs/versions, least privilege, separation between key administrators and application operators, TLS, provider audit logs, disable/revoke controls and a tested recovery model. A remote MAC call sends its input to that provider; provider request handling/logging and data terms must be reviewed. | Lowest operational burden among production-grade options, but introduces provider dependency, network availability, key/API charges, secret-manager charges and possible egress/support costs. No provider pricing or workload volume is present in this repository, so no amount can be compared. Adapter portability is possible; keys, policies, audit and restore remain provider-specific. | **Preferred category, provider-neutral.** Not available today. Select only after owner approval and verify actual HMAC/version/audit capabilities; a generic cloud SDK is not proof. |
| **B. Dedicated secrets-management service** | Strong central access policy, leases/versioning and audit are possible. If it exposes a non-exportable MAC/transit API, it can approximate option A. If it only returns a secret, the application receives raw key material; isolate that process and bound exposure. | Moderate operational burden for a managed service; high if self-operated. Cost depends on service, request volume, HA and support; no evidence supports a numeric estimate. Portability varies; secret APIs are easier to abstract than transit/MAC APIs. | Defensible only if the selected service actually provides the required key lifecycle and audit, or the owner explicitly accepts in-process key exposure after security review. No such service is configured. |
| **C. Self-hosted KMS or HSM-backed service** | Can provide non-exportable keys and strong separation of duties if hardware, admin quorum, physical custody, patching, audit export and recovery are correctly operated. The organization assumes the full trust and incident-response boundary. | Highest minimum viable operational burden: HA, hardware/service lifecycle, monitoring, patching, secure backups, staffing and recovery exercises. Likely higher fixed cost; no deployment, staffing or quote evidence exists. Greater control and portability only if interfaces and key migration are deliberately designed. | Not a reasonable shortcut for this current single-process local engine. Consider only with an explicitly funded, staffed platform/security operation. |
| **D. Application-managed static keys** | A key in source, database, ordinary config, `.env`, environment variable, or a local file shares the application/host compromise boundary and lacks independent lifecycle controls. A secrets manager that merely injects a long-lived key improves distribution but does not make it non-exportable. | Initially appears inexpensive, but creates ongoing rotation, access, recovery, audit and incident-response work. Backups and deployment copies can multiply exposure. Low apparent portability does not offset weak custody. | **Rejected for production.** A test-only fake may be used only in isolated tests; it must not be selectable in production. |
| **E. Defer recipient-bound invitations** | Preserves the present privacy boundary; no unsafe digest, plaintext address or bearer-only workaround is introduced. | No new key-service cost; invitation functionality remains unavailable. | **Safe current state** until an approved option is provisioned and operated. |

Provider-specific pricing, feature support, regions, audit retention and recovery guarantees
must be obtained from shortlisted providers and reviewed. This repository contains no basis for
selecting a named vendor or claiming cost savings.

### 3. Recommended architecture and prerequisites

The following is a proposal, not an approved implementation:

1. Use a provider-neutral **recipient MAC service** backed by a managed KMS or an equivalent
   reviewed dedicated service. Its contract should expose a purpose-scoped active key version
   and `compute_mac`/`verify_mac` operations; it must not return raw key bytes. Key IDs are
   non-secret metadata. It must report unavailable/unknown-version/revoked-key conditions
   distinctly enough for safe operations; application behavior is fail-closed in every case.
2. Use a dedicated HMAC key for invitation-recipient binding, separate by purpose and
   environment. Any encrypted delivery outbox needs a different encryption key. Do not reuse
   keys used for session signing, AI-provider credentials or audit anchoring; the high-entropy
   token digest is a separate value. Keep development, test/staging and production keys,
   identities and policies separate; never
   promote or copy key material between them.
3. Prefer a tenant-scoped key when the selected provider can support it with acceptable
   lifecycle and cost. Otherwise require explicit owner acceptance of a shared environment-
   and-purpose key, include the verified organisation/tenant identifiers in the MAC input to
   prevent cross-tenant fingerprint equality, and document that compromise still has a
   cross-tenant blast radius. The client never supplies the tenant binding.
4. Authenticate the application to the key service with a workload identity and grant only
   the MAC/verify operations and key versions needed for its environment. Separate key
   creation/rotation/revocation administration from routine invitation creation and
   redemption. Do not put plaintext secrets in source, ordinary JSON configuration,
   command-line arguments, logs or static environment variables. Back up encrypted delivery
   payloads only under an approved retention/recovery policy; never back up raw keys.
5. Require immutable/versioned key identifiers. New invitations use the active version;
   each pending invitation records the non-secret key version and canonicalization version.
   Encrypted outbox records also identify the separate encryption-key version. Old HMAC
   versions are verification-only for a bounded period; outbox encryption versions remain
   available only until payloads are sent/expired and restorable ciphertext backups age out or
   are invalidated. Since HMAC is one-way, a fingerprint cannot be re-keyed without the
   original address; do not promise in-place fingerprint rotation.
6. On suspected compromise, revoke the affected key version and invalidate every pending
   invitation bound to it. Do not keep using a compromised version to preserve convenience.
   Require authorized re-issuance to a currently verified address. Key loss or an unavailable
   version has the same fail-closed effect for invitations that depend on it.
7. Keep only the keyed recipient fingerprint, key/canonicalization versions, random invitation
   ID, organisation, proposed role, inviter, lifecycle timestamps/state, and a digest of a
   high-entropy one-use token in the invitation record. Never store the raw email or token in
   the audit trail. The token digest can be an ordinary cryptographic digest only because the
   token is generated with high entropy; this is not acceptable for low-entropy email. If
   reliable email retries are required, a separate outbox must hold the recipient and raw
   token only as envelope-encrypted ciphertext under a distinct KMS encryption purpose key,
   with sender-only decrypt permission and short expiry.
8. Keep invitation lifecycle and membership creation in one short SQLite transaction with
   append-only business audit. Compute/verify MAC outside a long-held write transaction, then
   re-read and conditionally consume the current invitation inside the transaction. A lost
   race, expiry, revocation, role change, unavailable key or audit failure must not create a
   membership. No provider call may make acceptance partially successful.
9. Configure provider audit export/alerts for key creation, policy changes, MAC use anomalies,
   disable/revoke and recovery actions. Keep the application audit minimal (invitation ID,
   organisation, actor, action, result, timestamp and bounded reason code); exclude address,
   token and fingerprint. Existing local hash-chain audit is tamper-evident, not immutable
   against a privileged host administrator.
10. Treat KMS/secret-manager services and email delivery providers as subprocessors where they
    receive recipient data. Review region, access, payload/request logging, retention, breach
    terms and deletion; update customer disclosures and the subprocessor register. Do not claim
    legal or regulatory compliance without qualified review.

**Minimum before P1.9.4 implementation:** owner approval of the key-service category/provider,
key granularity and custody; provisioned non-production service/workload identity; versioned
HMAC and audit capability verified by a threat-reviewed spike; rotation/revocation/recovery
procedures; approved email matching and retention rules; and an approved delivery direction.
If any prerequisite is missing, keep P1.9.4 blocked.

**Before a controlled pilot:** production environment and separate production keys; least-
privilege policy and independent key-admin role; provider audit export and alerting; tested
key-service outage, key rotation, key loss/compromise and backup-restore drills; email-provider
terms/region and sender-domain controls; abuse/rate limits; approved retention, deletion,
privacy notice and legal review; and a complete coordinated database/artifact/key-availability
recovery plan. This repository does not currently meet these gates.

**Before public launch:** independently reviewed implementation and threat model; repeatable
disaster-recovery and revocation exercises; monitored availability/cost limits; completed
privacy/legal review and customer-facing subprocessors/retention disclosures; and an approved
operational support and incident response rota. No production readiness is asserted.

### 4. HMAC recipient-binding design

#### Construction and tenant scope

- Use HMAC-SHA-256 with a KMS-generated or otherwise approved key held by the selected
  non-exportable key service. Never create a source-code or report example secret.
- MAC a versioned, unambiguous, UTF-8 encoding containing a fixed domain separator such as
  `workora/invitation-recipient/v1`, the verified organisation/tenant scope, and the canonical
  recipient address. Use a length-delimited or rigorously canonical structure; do not concatenate
  ambiguous fields. Do not include user-controlled tenant claims.
- Store the HMAC result and immutable key ID/version, purpose/schema version and
  canonicalization-policy version. Do not store the normalized address in the invitation row
  or application audit. A deterministic HMAC is still pseudonymous and permits equality
  matching within its scope; it is not anonymous data. A database-only disclosure does not
  reveal the key, but key compromise or an over-broad MAC oracle enables candidate-address
  testing. Restrict MAC permissions, audit use, rate-limit invitation creation and prevent
  cross-tenant probes.
- Use a tenant-specific key if supported and operationally acceptable. With a shared
  purpose/environment key, organization domain separation prevents equal fingerprints across
  organizations but does not contain the effect of key compromise. The owner must decide
  between that simpler operations model and per-tenant key isolation.
- If a key service returns MAC bytes, compare candidate and stored MAC using a vetted
  constant-time comparison. Prefer the service's authenticated verify-MAC operation if
  available. Return uniform recipient/token rejection responses; do not leak whether an
  email, token, organization or invitation state matched.

#### Rotation, revocation and compromise

- Record the key version per invitation. New invitations use the active version; outstanding
  invitations may be checked only with their recorded, non-revoked version.
- For planned rotation, make the old version verify-only and retain it only until every
  dependent invitation expires or is revoked and backups containing those invitations have
  expired or are guaranteed to invalidate them on restore. Do not retain old keys indefinitely.
- A compromised/exposed key is revoked immediately. Invalidate affected pending invitations
  and reissue after fresh authorization; do not accept a MAC generated with a compromised
  version. Keep incident audit evidence without retaining the secret.
- If an outbox encryption key is compromised, treat every payload protected by that version as
  exposed: revoke affected pending invitations, purge ciphertext, rotate the encryption key and
  reissue only after incident containment. Do not rely on the recipient HMAC to neutralize a
  leaked bearer token.
- If key material/version is lost, restore it only through the approved key-service recovery
  process. If it cannot be recovered or its identity cannot be proven, invalidate dependent
  invitations and reissue. Never recover a key from the application DB or an ordinary backup.
- If the key service is unavailable during creation/redemption, do not create or consume the
  invitation and do not fall back to a local key. Alert operators without logging the MAC input.

#### Backups, restart and rollback

- Backups must not contain raw key material. A restored database containing a key ID is usable
  only if the exact approved key version remains available and valid.
- If encrypted delivery outbox payloads are included in a backup, restore must not resend them
  automatically. Keep delivery and redemption disabled until pending invitations/outbox entries
  are invalidated or reconciled; otherwise restore could disclose an expired code or re-send a
  revoked invitation.
- The current SQLite backup verifies a database snapshot but does not preserve KMS key
  availability; the existing engine metadata backup is not a complete customer-data backup.
- Restoring an older DB can resurrect an invitation that was already redeemed/revoked after
  that backup. Keep the application unavailable for invitation redemption after restore until
  a controlled recovery step invalidates all pending invitations from the restored state, or a
  separately approved monotonic reconciliation proves their current state. No such external
  reconciliation exists today. Never add an operator bypass that accepts an unverifiable
  invitation.
- During normal restart, SQLite transaction atomicity should leave either the complete
  membership+consumption+audit commit or the unchanged pending invitation. A database error
  fails closed; retry must re-check current invitation, membership and key-version state.

### 5. Email identity, privacy and retention

#### Matching policy proposal

No universal email canonicalization rule is approved. Treat `email_verified=true` as the
identity provider's assertion that the user controls a mailbox according to that provider; it
does not establish a unique natural person, prevent mailbox reassignment, or make shared
mailboxes safe for privileged invitations.

Recommended conservative matching rules for owner/privacy review:

- Reject malformed addresses, control characters, CR/LF/NUL, internal whitespace and leading
  or trailing whitespace; do not silently trim an address into a different identity.
- Normalize only the domain using a documented strict IDNA2008 policy and DNS
  case-insensitivity. Store/compare its lowercase ASCII A-label form; keep the policy versioned.
- Preserve the local part exactly unless the selected identity provider contract and privacy
  review explicitly approve a narrower normalization. Do not lowercase or Unicode-normalize
  local parts on assumption; SMTP local parts can be case-sensitive and provider semantics vary.
- Preserve plus-addressing and dots. Never strip aliases or apply provider-specific equivalence
  rules globally.
- Accept internationalized local parts only if the selected identity and delivery providers
  explicitly support them end-to-end; otherwise reject with a generic, actionable error rather
  than silently mapping them. Invalid IDNA/domain input fails closed.
- Match only an address asserted verified by the current trusted identity provider. If it
  changes, revoke/reissue the pending invitation to a currently verified address; never move
  membership or merge identities based on email. If multiple verified addresses are supported,
  only an exact canonical match is eligible.
- Treat a shared/reassigned mailbox as a residual identity risk. Require inviter confirmation
  of recipient and role; prohibit shared addresses for privileged roles unless separately
  approved. Use short invitation validity, immediate revoke, and re-authentication at acceptance.

These are proposed rules, not final normalization decisions. Provider claim semantics,
internationalized-address support, shared-mailbox policy and legal basis require owner and
privacy/legal review.

#### Minimum data and lifecycle

Minimum pending-invitation data: opaque invitation ID, verified organisation, proposed bounded
role, inviter actor, created/expiry times, lifecycle/version, recipient HMAC plus key and
canonicalization versions, and a digest of a high-entropy single-use token. Do not include raw
email, raw token, or address-derived values in free-text audit/log fields.

The fingerprint and token digest are needed only while the invitation is pending. Recommended
lifecycle: retain them while pending and within an owner-approved short expiry window; delete
or irreversibly invalidate them immediately on redemption, revocation or expiration cleanup.
Keep only minimal security/business audit metadata afterward, with audit retention decided
separately. Durable delivery retries require the raw recipient and token to be temporarily
recoverable; keep them only in a separate, access-restricted envelope-encrypted outbox payload
using a distinct KMS encryption key, decryptable only by the sender, and erase it after provider
acceptance or expiry. If that key is unavailable, do not send or fall back to plaintext; expire
or revoke and reissue under the approved process. Do not copy ciphertext into backups unless
restore suppresses stale sends and its retention/deletion consequence is disclosed.

No invitation TTL or audit-retention duration is approved. P1.9.1.1's retention values and the
privacy documents' examples are explicitly provisional; business/legal owners must set limits
before customer data is processed. Consider a brief invitation lifetime with bounded retries,
then expire and require an authorized reissue. Retain minimal audit only for the separately
approved security/business period. Backup copies age out under an explicit backup schedule;
restore-time invalidation is mandatory where historical invitation state could be replayed.
This is a privacy recommendation, not legal advice or a compliance claim.

### 6. Invitation delivery requirements

No email service, sender domain, provider credentials or manual delivery process is configured.
Do not select one here. Before pilot, select a provider or a supervised manual process and
review its data-processing terms, region, retention, access controls, telemetry, bounce handling,
abuse controls and incident notification. Provider API credentials must come from the approved
secret boundary, never source, ordinary config or logs.

For a future transactional email path:

- Verify sender-domain ownership and assign an accountable owner for SPF, DKIM and DMARC
  records, alignment, rotation and monitoring. Protect DKIM signing keys separately from
  invitation HMAC keys.
- Use a transactional outbox/idempotency design. If a retry must survive restart, the outbox
  payload containing address and raw code must be envelope-encrypted under a separate approved
  KMS encryption key; only the sender can decrypt it, and it is removed after provider
  acceptance or expiry. Retries may redeliver the same still-valid invitation, but must not
  create duplicate invitations or memberships. Before sending, recheck that the invitation is
  still pending and unexpired. A delayed/revoked invitation must not be revived by a retry.
- Keep the bearer token out of a link, URL path/query, HTTP GET, referrer, analytics, crash
  report and access log, consistent with P1.9.1.1. A safer candidate is a non-secret invitation
  locator in the link and a high-entropy code in the email body that the signed-in recipient
  submits in a bounded POST body after explicit interaction. No GET or link preview may consume
  or mutate invitation state.
- Use a minimal first-party landing page: no third-party scripts/analytics, `no-referrer`,
  restrictive CSP, no-store caching and immediate removal of non-secret one-time UI state.
  Redact request bodies in the application, reverse proxy, tracing and provider diagnostics.
- Handle bounces, suppression, duplicate delivery, delayed delivery and expiry without
  extending the token lifetime. Email forwarding remains possible; verified mailbox control
  and short expiry are risk reductions, not proof of individual identity.

### 7. Failure and recovery model

| Failure | Required behavior | Recovery boundary |
|---|---|---|
| KMS/MAC service unavailable | Fail closed; no new invitation or redemption; no local/env fallback; no state consumed. Return a generic retryable service error. | Restore provider connectivity and health; retry only after rechecking state. |
| Recorded key version unavailable/revoked | Reject without trying an unrecorded version or guessing; alert with key ID only. | Restore approved version or invalidate/reissue affected pending invitations. |
| Planned rotation with pending invitations | New invitations use new version; old version is verify-only only through the bounded invite/backup horizon. | Expire/revoke old-version invitations, then disable/destroy per provider policy. |
| Key lost | Fail closed for dependent invitations; do not extract from DB/backups. | Approved provider recovery, otherwise invalidate and reissue. |
| HMAC key compromised or exposed | Revoke immediately; invalidate every pending invitation using it; investigate provider access audit; never preserve acceptance for convenience. | Separate, approved new version and reissue by authorized inviter after incident containment. |
| Outbox encryption key compromised | Treat stored recipient/token payloads under that version as exposed; revoke affected invitations and purge the ciphertext. | Rotate the encryption key, investigate access, then issue fresh invitations after containment. |
| Email provider unavailable | No token leakage or silent success; bounded retry while invitation remains valid. If encrypted outbox/key is unavailable, do not send or fall back to plaintext. | Resume same idempotent delivery if still pending and decryptable, otherwise expire/reissue. |
| Duplicate email delivery | Same invitation/token remains single-use; repeated delivery does not create additional membership. | Normal redemption transaction. |
| Expired/revoked during delivery | Sender rechecks state; stale delivery must not extend validity. Any delivered stale code fails at redemption. | Authorized reissue only. |
| DB unavailable during redemption | Fail closed; do not acknowledge success or partially create membership. | Retry against the restored authoritative DB after health check. |
| Application restart during redemption | Transaction commits membership, consumed state and audit together, or rolls back all. | Re-read invitation and identity; never infer success from a response timeout. |
| Older backup restored | Keep redemption disabled; old state may resurrect a redeemed/revoked token. | Invalidate pending invitations from restored state before reopening, unless independently approved monotonic reconciliation is available. |
| Audit storage/provider audit unavailable | Do not perform high-impact invitation/key lifecycle changes without required audit. | Restore audit path and reconcile using provider/database evidence; no unlogged bypass. |

The database's atomicity does not make the KMS, email provider and SQLite a distributed
transaction. Use durable intent, idempotent delivery and reconciliation; fail closed where
current state or recipient binding cannot be proved. Recovery operators may restore service,
revoke keys or invalidate invitations under a recorded procedure, but may not bypass recipient
matching or manually grant membership through an invitation-recovery path.

### 8. Owner decision register

**No decision below is marked approved.** “HMAC selected” refers only to the previously chosen
design direction; the HMAC key service, policies and operational controls remain open.

#### D1 — KMS/secrets-manager selection

- **Question/options:** Managed cloud KMS plus secret manager; dedicated managed secrets/key
  service with MAC support; self-hosted KMS/HSM; defer.
- **Recommendation/reason:** Managed provider-neutral KMS category with non-exportable MAC and
  secret-manager integration; lowest practical operational burden for a future pilot. Do not
  name a vendor before the deployment/terms review.
- **Security/operations/cost:** Requires workload identity, audit, versioned MAC and regional
  recovery; adds network dependency and subprocessor exposure. Provider/API/key pricing and
  expected volume are unknown; request quotes after shortlist.
- **Approval/block:** Owner/security approval required. P1.9.4 implementation blocked.

#### D2 — Key custody and provisioning

- **Question/options:** KMS-generated non-exportable HMAC key; managed secret distributed to
  application memory; self-hosted HSM; static environment/config key.
- **Recommendation/reason:** KMS-generated, non-exportable purpose key, used through narrowly
  scoped workload identity; separate key administration from app operations. Static config is
  rejected; raw secret distribution requires a separate risk acceptance.
- **Security/operations/cost:** Define who can create/use/disable keys, bootstrap without
  long-lived credentials, audit access, and how staging differs from production. Cost depends
  on D1; no estimate is evidenced.
- **Approval/block:** Owner/security/platform approval required. P1.9.4 implementation blocked.

#### D3 — Rotation and recovery

- **Question/options:** Keep versioned old keys through invite+backup horizon; reissue all
  pending invites at rotation; retain old keys indefinitely.
- **Recommendation/reason:** Version each invitation; scheduled rotation uses old versions
  verify-only for a bounded horizon, then retires them. Compromise forces revocation and
  invalidation, never indefinite retention.
- **Security/operations/cost:** Test backup compatibility, key unavailability, account recovery,
  operator separation and restore drills. Longer retention increases compromise exposure and
  possibly provider storage cost; no provider pricing is available.
- **Approval/block:** Owner/security/operations approval required. P1.9.4 implementation blocked.

#### D4 — Email normalization and matching

- **Question/options:** Provider-specific canonicalization; conservative local-part preservation
  plus documented IDNA domain normalization; broad lowercasing/alias removal.
- **Recommendation/reason:** Conservative, versioned policy; preserve local part and aliases,
  normalize only a reviewed domain form, reject malformed/unsupported addresses. Never assume
  plus/dot/case equivalence.
- **Security/operations/cost:** Conservative matching may create false negatives and reissue
  work; broad normalization can bind distinct mailboxes. No external cost evidence.
- **Approval/block:** Owner, identity-provider and privacy/legal approval required.
  P1.9.4 implementation blocked.

#### D5 — Recipient data retention

- **Question/options:** Retain email plaintext; encrypted address; HMAC only; retain recipient
  binding only while pending then delete; retain audit separately.
- **Recommendation/reason:** HMAC fingerprint and token digest only while pending; erase on
  redemption/revocation/expiry cleanup; minimal audit metadata remains under a distinct,
  approved audit period. If durable retries are required, keep address and raw token only in a
  short-lived encrypted outbox under a separate KMS encryption key, then purge.
- **Security/operations/cost:** Fingerprints are pseudonymous personal data; cleanup and backup
  aging must be tested. Encryption/outbox adds KMS calls and recovery complexity; no estimate.
- **Approval/block:** Business/privacy/legal approval required. P1.9.4 implementation and
  controlled pilot blocked.

#### D6 — Invitation delivery provider/process

- **Question/options:** Managed transactional email provider; supervised manual process; defer.
- **Recommendation/reason:** Select only after data terms/region, bounce/retry/security and
  support review. Preserve a provider-neutral adapter; do not implement a provider in this
  milestone.
- **Security/operations/cost:** Provider sees recipient and message content; email forwarding,
  provider logs and API credentials are in scope. Pricing, volume and service level are unknown.
- **Approval/block:** Owner/privacy/legal approval required. Invitation delivery and pilot
  blocked.

#### D7 — Sender-domain and email security ownership

- **Question/options:** Workora-controlled domain with SPF/DKIM/DMARC and named operations
  owner; third-party sender domain; manual delivery.
- **Recommendation/reason:** Use a controlled sender domain with aligned SPF, DKIM and
  enforced/monitored DMARC only after an accountable owner is named and DNS operations tested.
- **Security/operations/cost:** Prevent spoofing and protect DKIM signing keys; requires DNS,
  bounce, abuse and rotation operations. Domain/provider cost is unknown.
- **Approval/block:** Owner/operations approval required before pilot delivery.

#### D8 — Outstanding invitations on rotation or compromise

- **Question/options:** Verify with old key until expiry; rekey/reissue; invalidate all pending
  invites on any rotation; continue with compromised key.
- **Recommendation/reason:** Planned rotation permits bounded verify-only use of uncompromised
  versions; compromise/loss immediately invalidates every affected pending invitation and
  requires reissue. Continuing with a compromised key is rejected.
- **Security/operations/cost:** Invalidation may interrupt onboarding and create support work;
  accepting compromised MACs risks cross-tenant abuse. No cost estimate.
- **Approval/block:** Owner/security approval required. P1.9.4 implementation blocked.

#### D9 — Backup restoration and key-version compatibility

- **Question/options:** Retain exact old HMAC/encryption key versions through all restorable
  backups; invalidate pending invitations after any restore; build an independent monotonic
  reconciliation service.
- **Recommendation/reason:** Keep redemption in maintenance after restore; invalidate pending
  invitations unless an independently approved monotonic source proves current state. Do not
  assume a SQLite snapshot includes key material or external delivery state.
- **Security/operations/cost:** Requires coordinated DB, KMS and backup procedures; invalidation
  can require re-invites. Full backup/recovery is already an open pilot gate; costs unknown.
- **Approval/block:** Owner/operations/security approval required. Controlled pilot blocked.

#### D10 — Key granularity and tenant isolation

- **Question/options:** One global key; one key per environment/purpose plus tenant domain
  separation; a distinct KMS key per tenant and purpose.
- **Recommendation/reason:** Prefer per-tenant, per-purpose keys where provider quotas and
  operations make this viable. Otherwise require explicit acceptance of a shared key's
  cross-tenant compromise blast radius and include verified organisation/tenant scope in the
  MAC input to prevent cross-tenant fingerprint equality.
- **Security/operations/cost:** Per-tenant keys reduce compromise scope but increase provisioning,
  monitoring, recovery and key-count/operation costs; shared keys simplify operations but
  increase blast radius. No tenant-volume or pricing evidence exists.
- **Approval/block:** Owner/security/platform approval required. P1.9.4 implementation blocked.

### 9. Documentation and validation record

- This section is the dated P1.9.4.1 architecture decision report appended to the authoritative
  P1.9.1.1 architecture document.
- No additional README change was made for this milestone; its pre-existing worktree changes
  were preserved. No source, tests, migrations, configuration, dependencies, credentials, key
  material or runtime data were changed for P1.9.4.1. No tests were changed or run for this
  documentation-only milestone.
- Before this task, the worktree was on `main` with 74 tracked modified path entries, 108
  untracked path entries and no staged entries. The architecture document was already
  untracked. Existing changes were preserved.
- The only path edited for P1.9.4.1 was this existing architecture document; it remains
  untracked. Final status is still `main`, 74 tracked modified path entries, 108 untracked path
  entries and no staged entries. The pre-existing README modification is unchanged.
- `git diff --check` exited 0. The report file was already untracked, so
  `git diff --no-index --check /dev/null 'WORKORA-P1.9.1.1-001 — Architecture Decision Records & Implementation Contracts.md'`
  exited 1 because the files differ; it emitted no whitespace diagnostics. A trailing-whitespace
  search found no matches (exit 1, no matches). The appended report was reviewed by targeted
  reads.
- No commit or push was made. P1.9.4 remains blocked; P1.9.5 was not started.

## P1.9.4.2 — Cloud-neutral security decisions and provider-selection deferral

**Date:** 2026-12-28

**Milestone type:** Documentation-only architecture decision framework

**Outcome:** Complete as a planning assessment. P1.9.4 remains blocked; P1.9.5 was not started.

Production hosting is explicitly undecided. AWS, Azure and Google Cloud remain candidates only;
this report selects none of them and makes no claim that any provider currently supports a
required feature or price point. The prior HMAC selection is a proposed design direction, not
approval of a key provider, key custody model, key scope or implementation.

### 1. Cloud-neutral principles

- Keep Workora domain/application logic free of provider SDKs. A future provider-specific
  adapter is selected at deployment composition; do not add multi-cloud routing, plugin
  discovery or a generalized cryptographic framework before there is a second real adapter.
- Put MAC operations behind one small provider-neutral contract. Keep provider resource names,
  account identifiers and API types inside the adapter. Persist only opaque Workora key
  references and explicit version references.
- Do not use a static application-wide HMAC/encryption key, source/config value, `.env` value
  or environment variable as the production key-management solution. Keep development, test,
  staging and production identities and key scopes separate; never share production key
  material with lower environments.
- Prefer non-exportable purpose keys where the selected service actually supports the required
  operation. If the only option distributes raw key bytes to application memory, treat that as
  a separate risk decision rather than assuming a secrets manager makes the key non-exportable.
- Fail closed when a required key/version is disabled, unavailable, unknown or outside its
  approved purpose. No local-key, stale-version or provider fallback is allowed.
- Treat provisioning, rotation, revocation and recovery as explicit, auditable operational
  workflows, separate from invitation creation/redemption.
- Portability is a constraint on boundaries and data formats, not permission to weaken access
  control, key isolation, audit or recovery for an abstract lowest-common-denominator API.

### 2. Proposed provider-neutral MAC service contract

This is a contract proposal only; no interface or adapter was implemented.

**Small runtime surface:**

1. `active_key_ref(environment, scope, purpose)` returns an opaque application key reference
   and immutable version reference for that allowed purpose. `scope` is either an approved
   environment/purpose scope or tenant scope; it is never a client-supplied tenant claim.
2. `compute_mac(key_ref, purpose, message)` computes HMAC-SHA-256 without returning key
   material. The application supplies an unambiguous domain-separated message containing the
   purpose, environment, verified organisation/tenant scope and canonicalization version.
3. `verify_mac(key_ref, purpose, message, expected_mac)` verifies against that exact version.
   If the provider cannot verify directly and returns MAC bytes, the adapter uses a vetted
   constant-time compare. The application must not silently try other versions.
4. `health()` returns bounded safe operational state (for example, ready, unavailable, or
   configuration error), not provider credentials, key material or request payloads.

Provider-specific key generation/provisioning, disable/revoke, rotation and recovery belong in
a separately authorized control-plane workflow. Do not expose these as customer invitation
operations or give the runtime identity administrative key permissions. If future evidence
requires a separate administrative adapter, add only that narrow contract after a provider and
operators are selected.

The service must enforce purpose restrictions, environment separation and explicit-version
verification; emit auditable metadata (logical key/version reference, purpose, workload/actor,
operation, result and timestamp); and never log the message, address, fingerprint, expected MAC
or key bytes. Do not assume all KMS products expose HMAC-SHA-256, a verify operation, immutable
version pinning, or the same disable/recovery semantics. A key service that lacks a required
capability is not an implementation of this contract.

**Operation location options:** A managed KMS MAC operation best limits key export but sends
the message (including canonical recipient email) to that service, so its region, payload
handling, logs and data terms need privacy review. Retrieving a symmetric key from a secrets
manager and computing HMAC in-process avoids sending the email to a MAC API but exposes the key
to the application process/host. Another approved cryptographic service is acceptable only if
it meets the same versioning, purpose, access, audit and recovery requirements. No option is
selected now.

### 3. Provider-independent recommendations versus deferred choices

#### A. Decisions that can be finalized independently of hosting

These controls can be reviewed without choosing a hosting provider. Items identified as v1.1
or P1.9.3 contracts are existing architecture constraints; new normalization, retention and
operational recommendations remain proposals, not approvals:

| Topic | Provider-independent recommendation | Status / owner action |
|---|---|---|
| Identity matching | Require a current trusted provider assertion and exact versioned recipient match. Email never merges `(issuer, subject)` identities or moves memberships. | Verified-email and no-merge rules are existing v1.1/P1.9.3 constraints; canonicalization remains proposed for owner/privacy approval. |
| Recipient representation | Use purpose-separated HMAC-SHA-256 with verified organisation/tenant domain separation; reject plain email hashes and token-only recipient proof. | Proposed direction; key service and scope remain deferred. |
| Token lifecycle | High-entropy, single-use, expiring capability; store only its digest in the invitation record. Consume it atomically with membership and audit. No token in URL, query or log. | Single-use, expiry and URL/log restrictions are existing v1.1 requirements; duration and implementation remain open. |
| Redemption interaction | GET/link preview has no state-changing effect. Require authenticated, explicit POST of the code/token in a bounded body; uniform failure responses. | Bounded-body acceptance follows v1.1; explicit GET/no-preview behavior and uniform responses are proposed for threat review. |
| Audit minimization | Record invitation ID, verified org, actor, action, result, timestamp, bounded reason and non-secret key version where necessary. Never record email, token, MAC input, MAC result or delivery body. | No-email persistence is an existing P1.9.3 boundary; invitation fields and retention remain proposed. |
| Failure behavior | Key, database, required audit or recipient-verification failure means no membership and no invitation consumption. Never fall back to plaintext, a different key or an unverified identity. | Fail-closed behavior is the existing architecture direction; exact invitation/provider failure handling remains proposed for implementation review. |
| Compromise response | Revoke a compromised key version and invalidate all pending invitations using it; require authorized reissue. Do not retain a compromised version to preserve convenience. | Proposed; owner/security runbook approval. |
| Personal data lifecycle | No plaintext address in ordinary invitation/domain/audit rows. Delete recipient fingerprint on acceptance, revocation or expiry. Keep delivery retry data only in a separately encrypted, short-lived outbox if approved. | Proposed events; durations and outbox approval remain open. |
| Delivery boundary | Use idempotent delivery, bounded retries, no side effect on GET, and an explicit authenticated POST. | Proposed; email provider and sender domain deferred. |

#### B. Decisions that must remain open

Production host; KMS and secrets-manager products; actual HMAC/version/verify capabilities;
provider workload identity/IAM; provider regions, availability, audit retention and recovery;
provider and network pricing; cloud-specific backup/restore integration; email delivery provider
and its terms; sender domain and operational owner; and final key granularity if quotas,
cost or semantics influence it. No business decision about invitation lifetime, sender identity
or legally required retention is inferred here.

### 4. Tenant key granularity

| Model | Isolation and blast radius | Rotation, recovery and tenant deletion | Cost/operations and portability |
|---|---|---|---|
| One shared key for every purpose/environment/tenant | Rejected: a single compromise crosses environments, purposes and tenants; purpose confusion and cross-environment correlation are avoidable. | One rotation disrupts all outstanding invitations; recovery is a platform-wide dependency. Tenant deletion cannot cryptographically isolate one tenant. | Lowest apparent key count but unacceptable shared blast radius; not a portability benefit. |
| One key per environment and purpose, with environment and tenant ID in the MAC input | Separates development/test/staging/production and invitation MAC from other purposes. Environment- and tenant-bound MAC input prevents equal fingerprints across those scopes, but compromise still exposes candidate testing across that environment's tenants. | Bounded old-version retention is manageable; restoring DB rows still requires the corresponding key version. Tenant deletion removes rows but does not destroy a shared key. | **Minimum small-pilot candidate** if provider supports versioned non-exportable MAC, access is strict, and the owner explicitly accepts cross-tenant compromise scope. Lowest operational/key-count burden among viable choices. |
| One key per tenant, environment and purpose | Strongest tenant blast-radius separation and permits tenant-specific revocation; domain separation is still required. | Tenant key can be disabled on offboarding, but records/audit still require deletion/retention treatment. More keys and version histories complicate restores and rotation. | Strong choice if tenant count, quotas, cost and operations are manageable; provider-specific. It is the preferred isolation option in P1.9.4.1 when those conditions hold. |
| Hierarchical key architecture | A root/wrapping key may protect per-tenant purpose keys. Security depends on non-exportable derivation/wrapping and strict separation; a root compromise can affect every child. | Requires versioned wrapping keys, child-key rewrap/rotation, tenant deletion, recovery ordering and restore compatibility. Do not derive child keys in Workora from an exportable global root. | More moving parts and provider-specific semantics; defer unless scale/tenant isolation justifies it and selected service offers native, auditable operations. |

**Recommendation:** Do not use one key across purposes or environments. For a small controlled
pilot, evaluate one invitation-HMAC key per environment and purpose with the environment and
verified organisation/tenant in the MAC input as the minimum operational model. This is not approved:
the owner must explicitly accept its cross-tenant key-compromise blast radius. If that risk is
not acceptable and provider/cost evidence supports it, choose per-tenant keys instead. Do not
build a hierarchy before a concrete provider requirement exists.

### 5. Email privacy and retention proposal

- Preserve the local part exactly, including case and Unicode code points; do not lowercase,
  Unicode-normalize, remove dots, strip plus tags or apply provider-specific aliases.
- Apply a reviewed, versioned strict IDNA2008 policy to internationalized domains and compare
  lowercase ASCII A-label form. Reject malformed labels and ambiguous trailing-dot forms.
  Internationalized local parts are accepted only if identity and delivery providers support
  them end-to-end; otherwise reject rather than silently map.
- Reject malformed addresses, control characters, CR/LF/NUL and internal or surrounding
  whitespace. Do not silently trim or assume differently formatted addresses identify the
  same mailbox. Final parser rules remain a privacy/identity owner decision.
- Require a current trusted provider assertion of `email_verified=true`. If multiple addresses
  are asserted, only an exact canonical match among currently verified values qualifies. Email
  changes do not transfer an invitation or membership; revoke and reissue to the new verified
  address.
- A verified mailbox is not proof of one natural person. Shared mailboxes and reassigned
  business addresses remain risks; prohibit them for privileged roles unless separately
  approved, require inviter/role confirmation, and use a short owner-approved validity window.
- Keep recipient fingerprint and token digest only while pending. Delete them on acceptance,
  revocation and expiry cleanup; retain minimal audit metadata separately. No legally compliant
  TTL or audit period is asserted.
- Delivery retries may retain address and raw token only in a separately encrypted,
  sender-only, short-lived outbox if the owner approves that extra data path. Otherwise failed
  delivery requires expiry/reissue rather than plaintext persistence. Do not silently extend an
  expired invitation or restore a stale outbox send.

Retention triggers are proposed; durations require business and privacy/legal approval and
must account for backup aging and restore-time invalidation.

### 6. Provider-neutral invitation delivery policy

No email provider, sender domain or owner is selected. Any future transactional email adapter
must:

- Use credentials from the separately approved secrets boundary; keep email-provider
  credentials distinct from recipient-HMAC and outbox-encryption keys.
- Require verified sender-domain ownership, aligned SPF and DKIM, monitored/enforced DMARC,
  bounce and suppression handling, abuse monitoring, and an accountable DNS/signing-key owner.
- Use transactional idempotency and bounded retries no longer than invitation validity.
  Duplicate delivery may resend the same still-valid invitation but must never create another
  invitation or membership. Recheck pending/revoked/expired state before sending.
- Keep bearer code out of URLs, query strings, GET requests, referrers, logs, tracing, analytics,
  crash reports and provider diagnostics. A non-secret invitation locator may open a page;
  only a signed-in user’s explicit POST can submit the code and attempt redemption.
- Make GET, link preview, prefetch, bounce or delivery receipt incapable of consuming or
  extending the invitation. Use a first-party page, no third-party scripts, `no-referrer`,
  restrictive CSP and no-store response caching.
- Redact request bodies and queued message content. If durable retries are used, hold address
  and raw token only as envelope-encrypted outbox ciphertext under a separate key purpose,
  sender-only decrypt, short expiry and approved backup/restore treatment.

Provider terms, region, processing, retention, telemetry, data-subject handling, support,
availability and pricing must be reviewed before selection. Email forwarding and mailbox
reassignment cannot be eliminated by transport security.

### 7. Cloud-neutral failure and recovery policy

| Event | Required behavior | Recovery |
|---|---|---|
| Key service unavailable or key version unknown/disabled | Fail closed; no create/redeem; do not consume state or use another/local key. | Restore approved service/version or invalidate and reissue affected pending invitations. |
| Planned key rotation | New invites use new version; old version verifies only recorded pending invites for a bounded invite/backup horizon. | Retire old version after dependent invitations expire/revoke and backups cannot resurrect them. |
| Key loss | No recovery from source, database or ordinary backup; dependent invites cannot be verified. | Approved provider recovery, otherwise invalidate/reissue. |
| Key compromise | Revoke immediately; invalidate every affected pending invitation, including those with encrypted outbox payloads; do not accept with compromised key. | Contain, audit access, rotate and issue new invitations after fresh authorization. |
| Database outage/restart | No partial membership or consume; SQLite transaction is all-or-nothing. | Recheck identity, invitation, org, role, key version and audit state after recovery. |
| Restore/rollback to older database | Disable redemption and sending; restored data may resurrect consumed/revoked invites. | Reconcile with an approved monotonic source or invalidate all pending invites and stale outbox payloads before reopening. No such source exists today. |
| Email provider outage or stale delivery | Bounded retry of the same invitation only while current and pending; no TTL extension or resend after revocation. | Resume from approved encrypted outbox or expire/reissue; no plaintext fallback. |
| Required audit unavailable | Deny sensitive lifecycle/key administrative action; no unlogged bypass. | Restore the audit path and reconcile before resuming. |

All operator recovery is scoped, reasoned and auditable; no operator bypass may accept an
unverified recipient or manually grant membership via invitation recovery.

### 8. Future cloud-provider evaluation matrix

All cells are intentionally **unassessed**. AWS, Azure and Google Cloud are candidates only.
At selection time, run the same evidence checklist against the actual shortlisted services,
selected region and deployment architecture. Do not infer availability from an SDK or product
name.

| Evaluation area | AWS candidate | Azure candidate | Google Cloud candidate | Required evidence / acceptance check |
|---|---|---|---|---|
| Hosting and workload identity | Unassessed | Unassessed | Unassessed | Chosen runtime can authenticate without long-lived static credentials; environment identity is isolated. |
| HMAC-SHA-256 MAC/verify | Unassessed | Unassessed | Unassessed | Confirm actual HMAC key support, MAC and explicit-version verify operations in target region; run a reviewed non-production test. |
| Non-exportable keys | Unassessed | Unassessed | Unassessed | Confirm key type, export policy, hardware protection claims and what administrators/operators can retrieve. |
| Purpose/tenant access control | Unassessed | Unassessed | Unassessed | Demonstrate least privilege for only invitation purpose/scope; separate runtime, key admin and audit roles. |
| Versioning, rotation and revocation | Unassessed | Unassessed | Unassessed | Confirm immutable version references, verify-only behavior, disable/revoke semantics, and no silent old-key fallback. |
| Secrets-manager integration | Unassessed | Unassessed | Unassessed | Evaluate email/API credential storage separately from KMS MAC; document whether raw secret enters app memory. |
| Audit and alerting | Unassessed | Unassessed | Unassessed | Verify key use/admin events, payload redaction, retention/export, alert latency and protection from same-admin tampering. |
| Availability and region | Unassessed | Unassessed | Unassessed | Measure API availability/latency, service quotas, regional failures, failover behavior and recipient-data residency. |
| Backup and disaster recovery | Unassessed | Unassessed | Unassessed | Prove version availability after restore, key-account recovery, backup retention compatibility and stale-invite invalidation. |
| Email delivery integration | Unassessed | Unassessed | Unassessed | Compare separate providers/terms and operational integration; cloud hosting does not imply email approval. |
| Pricing | Unassessed | Unassessed | Unassessed | Obtain current written pricing for keys, MAC calls, versions, secret reads, audit retention, network, support and expected volume. |
| Portability | Unassessed | Unassessed | Unassessed | Test adapter contract and logical opaque references; document that key material itself may not be portable and migration may require invitation invalidation. |

No provider-specific feature, availability, region, compliance certification or price is claimed
in this report.

### 9. Revised owner decision register

**Status definitions:** `PROPOSED` is a recommendation awaiting approval;
`DEFERRED` requires future provider, business or operational evidence. No item below is marked
`APPROVED`.

| ID | Decision | Recommended direction | Status | Dependency; security implications; operational implications | Blocks P1.9.4? |
|---|---|---|---|---|---|
| H0 | Production hosting | Defer until hosting requirements, operations, privacy and cost are reviewed. | **DEFERRED** | **Dependency:** owner decision. **Security:** determines workload identity, region and threat boundary. **Operations:** determines runtime, backup and KMS adapter. | Yes, for production implementation. |
| D1 | KMS/secrets-manager provider | Select only after hosting; require actual versioned HMAC-SHA-256 MAC/verify and audit. | **DEFERRED** | **Dependency:** host and provider evaluation. **Security:** verify non-exportability, IAM and audit. **Operations:** verify region, service limits, cost and recovery; none is known yet. | Yes. |
| D2 | Key custody/provisioning | Prefer non-exportable KMS keys via workload identity; no static app-wide secret. | **PROPOSED** | **Dependency:** D1. **Security:** separate runtime use from key administration; raw in-process keys increase exposure. **Operations:** define bootstrap, access reviews and emergency disable. | Yes, until provisioned and tested. |
| D3 | Rotation/recovery | Version each invite; planned rotation is bounded verify-only; compromise/loss invalidates affected pending invites. | **PROPOSED** | **Dependency:** provider version/disable semantics and backup horizon. **Security:** compromised versions are never accepted. **Operations:** test recovery, reissue and retirement; old versions cannot be kept indefinitely. | Yes. |
| D4 | Email normalization/matching | Preserve local part and aliases; strict reviewed IDNA2008 domain form; match only current verified provider claims. | **PROPOSED** | **Dependency:** identity-provider claims and privacy review. **Security:** broad normalization can bind distinct mailboxes. **Operations:** conservative matching can cause reissue/support work; email never merges identities. | Yes, before implementation. |
| D5 | Recipient retention | Delete fingerprints/token digests on acceptance, revocation and expiry; encrypted outbox only if approved. | **PROPOSED** | **Dependency:** business/privacy/legal periods and backup schedule. **Security:** minimize pseudonymous data and protect retry payloads. **Operations:** implement purge, expiry and restore suppression; durations remain unset. | Yes, for customer data/pilot. |
| D6 | Email delivery provider | Select after subprocessor, region, retention, retry and support review; otherwise defer delivery. | **DEFERRED** | **Dependency:** hosting/data-processing review. **Security:** provider receives addresses and code; logs/forwarding matter. **Operations:** evaluate bounces, retries, availability and pricing; no provider is selected. | Yes, for a complete invitation flow. |
| D7 | Sender domain and owner | Assign a sender-domain/DNS operations owner; require SPF, DKIM and DMARC. | **DEFERRED** | **Dependency:** domain and delivery selection. **Security:** aligned authentication reduces spoofing. **Operations:** assign DNS, DKIM-key rotation, bounce and monitoring ownership. | Yes, before pilot delivery. |
| D8 | Outstanding invites on rotation/compromise | Keep old uncompromised versions only for bounded pending invites; compromise revokes and invalidates. | **PROPOSED** | **Dependency:** D3 and provider revoke semantics. **Security:** no compromised-key acceptance. **Operations:** invalidation causes onboarding interruption and authorized reissue. | Yes. |
| D9 | Backup/restore compatibility | Restore in maintenance; reconcile or invalidate pending invites/outbox before reopening. | **PROPOSED** | **Dependency:** coordinated DB/KMS/delivery backup design. **Security:** prevents replay/resurrection. **Operations:** recovery drills and re-invites are required; no monotonic source exists. | Yes, before pilot. |
| D10 | Tenant key granularity | For a small pilot, evaluate per-environment/purpose key with tenant domain separation; use per-tenant keys if provider/cost supports or shared blast radius is unacceptable. | **PROPOSED** | **Dependency:** provider quotas, pricing and tenant forecast. **Security:** shared scope expands compromise impact; tenant keys reduce it. **Operations:** per-tenant key lifecycle and recovery increase workload/cost. | Yes. |

### 10. Minimum P1.9.4 implementation blockers

P1.9.4 must remain blocked until, at minimum:

1. The owner selects a hosting/provider direction and an actual, provisioned non-production
   key-management service; no provider can be selected by this milestone.
2. The service passes a reviewed test for HMAC-SHA-256, explicit immutable key versions,
   purpose/tenant access controls, audit, disable/revoke, availability and recovery. A contract
   or SDK alone is not evidence.
3. Owners approve custody, workload identity, environment and tenant key scope, rotation,
   compromise/loss handling and backup restoration behavior.
4. Identity/privacy owners approve normalization and exact verified-email matching; business
   and privacy/legal owners approve invitation/fingerprint/outbox/audit retention durations.
5. Owner selects an approved email/manual delivery process and sender-domain owner, with token
   handling, encrypted retry outbox (if used), terms, retries and sender protections reviewed.
6. Operational restore and incident drills prove that stale or compromised invitations cannot
   be resurrected and that no recovery path bypasses recipient verification.

Until those prerequisites are met, no invitation code, migration, tests or infrastructure
provisioning is authorized. P1.9.5 remains out of scope.

### 11. Documentation and validation record

- This dated section is the P1.9.4.2 report appended to the authoritative P1.9.1.1 v1.1
  architecture document. It is consistent with §6.3: verified recipient matching is required,
  tokens stay out of URLs/logs, and email delivery remains unconfigured. All provider-specific
  features and prices are marked unassessed.
- No source, test, migration, configuration, dependency, credential, key material or runtime
  data was changed. README was not changed. No tests were changed or run for this
  documentation-only milestone.
- The only path edited for P1.9.4.2 is this existing architecture document, which was already
  untracked. Before and after the report, status was branch `main`, 74 tracked modified path
  entries, 108 untracked path entries and no staged entries. The pre-existing README
  modification and all other worktree changes were preserved. No commit or push was made.
- `git diff --check` exited 0. The supplemental
  `git diff --no-index --check /dev/null 'WORKORA-P1.9.1.1-001 — Architecture Decision Records & Implementation Contracts.md'`
  exited 1 because the untracked file differs from `/dev/null`, with no whitespace diagnostics.
  `rg -n '[[:blank:]]+$'` on the architecture document exited 1 with no matches. The appended
  report was reviewed by targeted reads. No tests were run because this milestone is
  documentation-only.
- P1.9.4 remains blocked. P1.9.5 was not started.

## P1.9.5 — Secure Upload and Quarantine Foundation (implementation record)

This entry records the limited P1.9.5 secure-upload foundation implemented after the preceding
P1.9.4.2 report. It supersedes that report's "P1.9.5 was not started" status only for the
bounded internal quarantine work described here. It does not unblock P1.9.4 or authorize
customer intake.

### Scope and dependency gate

- The existing code supports an internal tenant-scoped quarantine service independently of
  customer login, OIDC provider integration, invitations, email delivery, key-management
  services, a customer API, or a portal. The service accepts only a P1.9.3 sealed
  `AuthenticatedPrincipal`, reauthorizes active organisation membership on each operation, and
  checks that the resulting organisation/tenant matches the bound storage and active database
  organisation.
- The service is not registered in application bootstrap and no route or CLI exposes it.
  `VIEW_ORGANISATION` is the existing capability used; it is not an operator-only upload
  permission. Do not expose this service until a narrowly scoped operator/customer authorization
  contract is approved and implemented.
- No production malware scanner, upload policy configuration, cleanup worker, or promotion path
  exists. A scanner is optional only as an internal dependency-injection seam; no scanner means
  `SCANNER_UNAVAILABLE`. A test double is not scanner evidence.
- The existing P1.9.2 request schema currently permits DPC requests only. This milestone does not
  expand service-request support to DEX or RBI, even though the quarantine format boundary
  validates PDF/image formats as well as CSV/XLSX.

### Implementation

- SQLite migration v3 adds `quarantine_uploads`, tenant/request foreign keys, content uniqueness,
  status and hash constraints, immutable identity fields, explicit transition guards, and a
  no-delete metadata trigger.
- Streams are written with bounded chunks to tenant-private quarantine storage, using opaque
  generated object identifiers, no-overwrite staging, owner-only directory/file permissions,
  per-file and per-tenant byte limits, and SHA-256 integrity checks. Original filenames are not
  persisted. Existing bounded file-signature and archive validators are reused.
- SQLite lifecycle changes and their existing audit/outbox events are written transactionally.
  Audit metadata identifies the actor, upload, correlation reference and state transition; file
  bytes and original filenames are not included. Optimistic versions reject stale updates.
- Interrupted receive/scan states can be marked `RECOVERY_REQUIRED`. Recovery records do not
  delete files or promote content; filesystem cleanup/reconciliation remains operational work.
- A clean scanner result remains `SCAN_CLEAN` in quarantine. This milestone creates no
  `InputFileReference`, engine input, or promotion operation.

### Lifecycle transitions

| Current state | Allowed next state(s) |
|---|---|
| `RECEIVING` | `VALIDATION_FAILED`, `SCAN_PENDING`, `REJECTED` (duplicate content), `RECOVERY_REQUIRED` |
| `SCAN_PENDING` | `SCANNING`, `RECOVERY_REQUIRED` |
| `SCANNING` | `SCAN_CLEAN`, `SCAN_FAILED`, `REJECTED`, `RECOVERY_REQUIRED` |
| `SCAN_FAILED` | `SCANNING`, `RECOVERY_REQUIRED` |
| `VALIDATION_FAILED`, `SCAN_CLEAN`, `REJECTED`, `RECOVERY_REQUIRED` | Terminal in this foundation |

Invalid transitions are rejected by the persistence transition map and SQLite trigger.

### Validation evidence

Synthetic-data verification on the current workspace:

- Focused P1.9.5/P1.9.2/P1.9.3 tests: 54 passed, exit 0.
- Full engine regression: 523 passed, exit 0.
- `python -m mypy`: 203 source files, no issues, exit 0.
- `python -m compileall -q src tests`: exit 0.
- Focused Ruff lint and format checks on 10 affected files: passed, exit 0.
- Bandit on the new quarantine service and tenant storage module: no issues, exit 0.
- Full-engine Bandit: exit 1 with 14 LOW findings, zero MEDIUM/HIGH findings. The reported
  findings are in files outside the P1.9.5 implementation; none were reported in the quarantine
  service or tenant storage module.
- `git diff --check`: exit 0 for tracked changes. The architecture document is untracked in this
  worktree; its appended text was also checked for trailing whitespace.

A direct adversarial code review covered authorization refresh, tenant binding, path and symlink
checks, state transitions, audit transaction boundaries, duplicate handling, scanner outcomes,
content integrity and the absence of routes or promotion. Recovery marking was added for storage
and validation failures, access is re-established from the principal rather than accepting a
cached authorization object, and malformed scanner results fail closed. This was an
implementation review, not an independent security audit.

### Exclusions and remaining readiness blockers

No customer-facing or unauthenticated upload, customer login, session, invitation, email,
customer file intake, external AI, production scanner, scanner-backed clean decision, promotion,
delivery, or P1.9.6 integration was implemented. The secure customer file-intake requirements
remain binding; quarantine status is not proof that a file is malware-free or safe to process.

The configured policy values are test-only and no production limits or retention duration have
been approved. Expiry is recorded as metadata but is not enforced by a cleanup worker. P1.9.4
remains blocked; operator authorization, scanner integration, retention/deletion, complete
database-plus-file backup/recovery, actual-host WAL/crash/disk-full validation, and service
coverage beyond the current DPC-only request schema remain blockers. This foundation does not
establish readiness to accept real customer files or requests. No P1.9.6 work was started, and
no commit or push was made.

---

# P1.9.6 — First Deterministic Service Slice Implementation Report

**Date:** 2026-12-28

**Scope:** Synthetic-only DPC execution and journaled-delivery foundation

**Status:** Implemented and exercised locally; not production- or customer-ready

## Implemented

- Added a bounded CSV-only DPC offer using the existing deterministic processing engine,
  tenant-scoped local storage, metadata store, artifact registry and `DeliveryService`.
- The offer accepts 1–3 CSV files, up to 2 MiB total and 20,000 data rows, with the exact
  synthetic invoice headers `customer_id, customer_name, invoice_date, net_amount, currency`.
  Currency is limited to USD. Transformations, reconciliation and fuzzy deduplication are
  disabled; the output format is CSV. These are tested implementation bounds, not an approved
  customer offer, price or turnaround commitment.
- Input file references persist opaque references, metadata and hashes only. The injected
  resolver must map an internally recorded reference to a tenant-owned storage key; callers do
  not pass filesystem paths. Content hash and byte count are rechecked before processing. The
  immutable execution digest binds scope/configuration versions, processing preference/policy,
  offer configuration and the exact input manifest.
- Added output QA for generated manifest identity/content, input-hash lineage, primary CSV
  integrity/schema/row shape, input/output counts, engine exceptions and warnings. Blocking
  findings cannot be approved for delivery. Non-blocking findings require an explicit authorized
  review decision.
- Publication is a separate action. It rechecks package/execution/tenant ownership through
  `DeliveryService.ensure_completed_delivery`; the application row reaches `DELIVERED` only
  after the existing journal reports a completed package. This is not customer download
  authorization.
- Added interrupted `PROCESSING` recovery to a failed state with a new audit/outbox event;
  retries create a new execution linked to the failed parent and must retain the same request,
  input manifest, offer and configuration digests.

## Actual execution lifecycle

| Current state | Allowed next state(s) |
|---|---|
| `ACCEPTED` | `PROCESSING`, `FAILED`, `HUMAN_REVIEW_REQUIRED` |
| `PROCESSING` | `COMPLETED`, `FAILED`, `HUMAN_REVIEW_REQUIRED`, `QA_REJECTED` |
| `COMPLETED` | `DELIVERY_PENDING`, `HUMAN_REVIEW_REQUIRED`, `QA_REJECTED` |
| `HUMAN_REVIEW_REQUIRED` | `DELIVERY_PENDING` only after eligible review approval; or `QA_REJECTED` |
| `DELIVERY_PENDING` | `DELIVERED` after journal/package verification |
| `FAILED`, `QA_REJECTED`, `DELIVERED` | Terminal; retry is a new `ACCEPTED` execution referencing a failed parent |
| interrupted `PROCESSING` | `FAILED` with `INTERRUPTED_OPERATION`, by authorized recovery under the owning service |

Transitions are checked in the business store and by SQLite guards with expected-version
protection. Invalid transitions, stale versions, blocking review findings and delivery attempts
without verified output are rejected.

DPC execution and publication require the owning request to be `READY`; new execution creation
also verifies that state inside its SQLite transaction. Publication rechecks request readiness
before entering delivery-pending or invoking journaled delivery. The synthetic adapter does not
advance the parent request lifecycle; the DPC execution record remains the execution-state source
for this bounded slice.

## Authorization, tenant isolation and audit

- Each operation requires an `AuthenticatedPrincipal` from the sealed P1.9.3 identity boundary
  and an injected, action-specific `DpcOperatorAuthorizer` result. The adapter checks actor,
  organization, requested action, verified tenant context, active organization-to-tenant binding,
  and equality with the service's tenant storage boundary; mismatches fail closed.
- `EXECUTE`, `REVIEW`, `PUBLISH` and `RECOVER` are separate capabilities. Reads and writes are
  scoped by the authorized `org_id`; unknown or foreign-organization execution IDs return
  not-found. Resolver output is validated by `TenantScopedStorageBackend`.
- There is no production DPC authorizer, scanner-backed input resolver, application route or
  `ApplicationRuntime` wiring. The exercised authorizer and resolver exist only in synthetic
  integration tests. Existing P1.9.3 membership capabilities do not constitute DPC operator
  permission.
- Migration 4 adds `dpc_executions`, append-only `dpc_review_findings` and
  `dpc_review_decisions`, tenant/request foreign keys, unique execution/idempotency constraints,
  state guards and indexes. State, audit and outbox updates share SQLite transactions; output
  manifests and source bytes remain in existing engine storage.
- Audit events cover execution creation/transitions, review decisions, interrupted-run recovery
  and failed delivery attempts. Events contain opaque references, actor/correlation IDs, state
  and outcome metadata, not source rows or raw file contents.

## Explicit exclusions and remaining blockers

No customer-facing or unauthenticated route, customer session, invitation, email, customer file
intake, scanner integration, quarantine promotion, download endpoint, external AI, DEX/RBI slice
or P1.9.7 work was added. P1.9.4 approval semantics and production operator authorization remain
incomplete; P1.9.5 still has no production scanner-backed promotion path. The synthetic input
resolver does not prove scanner clearance. This adapter is unwired and must not process real
customer data.

Interrupted-execution state recovery is tested, but host-level crash consistency, WAL/lock,
disk-full, backups, restore, retention, cleanup and filesystem/journal reconciliation on the
production host remain unvalidated. The measurement below is a local synthetic capacity sample,
not a capacity guarantee.

## Validation evidence

Focused synthetic capacity runs (`pytest -q -s tests/integration/test_dpc_p196.py`) measured
execution plus delivery:

| Rows | Input bytes | Delivered artifact bytes | Elapsed seconds | Peak traced Python bytes | QA / exceptions |
|---:|---:|---:|---:|---:|---|
| 100 | 6,241 | 101,104 | 2.175292 | 1,321,506 | `PASS` / 0 |
| 1,000 | 63,842 | 478,317 | 4.073316 | 1,884,631 | `PASS` / 0 |
| 5,000 | 327,842 | 2,186,335 | 7.076171 | 7,306,124 | `PASS` / 0 |

All three runs delivered through the journal. Test evidence is synthetic and from the current
workspace only.

### Files in this milestone slice

- `workora-engine/src/workora_engine/application/dpc.py`
- `workora-engine/src/workora_engine/application/domain.py`
- `workora-engine/src/workora_engine/application/migrations.py`
- `workora-engine/src/workora_engine/application/persistence.py`
- `workora-engine/src/workora_engine/delivery/service.py`
- `workora-engine/tests/integration/test_dpc_p196.py`
- `workora-engine/tests/unit/test_application_persistence_p192.py`
- `workora-engine/tests/unit/test_application_identity_p193.py`
- This architecture/implementation contract document

`domain.py`, `migrations.py`, `persistence.py`, application exports and the two P1.9.2/P1.9.3
test files are part of the cumulative business persistence/identity foundation already present
in this worktree; P1.9.6 adds the DPC coordinator, migration-4 DPC records, recovery behavior,
focused tests and a race-safe hard-link publication check in the existing delivery service. This
list records cumulative P1.9.2–P1.9.6 scope; it does not claim every listed file was first
created in this milestone.

| Command | Result | Exit |
|---|---|---:|
| `pytest -q -s tests/integration/test_dpc_p196.py` | 11 passed; includes refreshed capacity measurements above | 0 |
| `pytest -q tests/integration/test_dpc_p196.py tests/unit/test_application_persistence_p192.py tests/unit/test_application_identity_p193.py` | 41 passed | 0 |
| `mypy --strict` | Success; 204 source files | 0 |
| `mypy --strict tests/integration/test_dpc_p196.py` | Success; 1 test file | 0 |
| `python -m compileall -q src tests` | Success | 0 |
| `ruff check src/workora_engine/application/dpc.py src/workora_engine/application/domain.py src/workora_engine/application/persistence.py src/workora_engine/application/migrations.py tests/integration/test_dpc_p196.py` | All checks passed | 0 |
| `ruff format --check src/workora_engine/application/dpc.py src/workora_engine/application/domain.py src/workora_engine/application/persistence.py src/workora_engine/application/migrations.py tests/integration/test_dpc_p196.py` | 5 files already formatted | 0 |
| `ruff check --ignore I001,SIM105 src/workora_engine/delivery/service.py` | Passed; the delivery file has these unrelated existing findings | 0 |
| `ruff format --check src/workora_engine/delivery/service.py` | File would be reformatted due to existing formatting differences; no file-wide reformat was applied | 1 |
| `bandit -r src/workora_engine/application -q` | No issues | 0 |
| `pytest -q` | 534 passed | 0 |
| `pytest -q tests/integration/test_privacy_p1_8_2_10.py::test_concurrent_identical_publications_converge_without_overwrite` | Passed | 0 |
| `ruff check src tests --output-format concise` | 257 repository-wide findings; focused DPC files pass, delivery file has existing I001/SIM105 findings | 1 |
| `bandit -r src` | 14 LOW findings, 0 MEDIUM/HIGH; no findings in application code | 1 |

The full-suite delivery race was fixed by revalidating the competing destination's contents and
inode ownership after `FileExistsError`; the existing concurrency regression now passes both
alone and in the full suite. Repository-wide lint/Bandit findings were left outside this
milestone. The implementation review also found and corrected the DPC execution INSERT
placeholder mismatch and engine execution-ID format mismatch. Review covered transaction
rollback, state/version guards, tenant scoping, authorization boundaries, input/output hashes,
audit metadata, retry/recovery and the absence of customer-facing routes. This was a focused
implementation review, not an independent security audit.

## Focused security-review follow-up

A separate focused review found that execution did not require an eligible parent request state
and that DPC idempotency replay did not bind retry lineage. DPC execution creation now requires
`READY` both in the adapter and transactionally in persistence; publication checks that the
parent remains `READY` before delivery. Idempotency replay now rejects a changed
`retry_of_execution_id`, while an identical retry replay returns the original execution. Added
synthetic regression tests for draft execution denial, cancelled-request publication denial,
transactional readiness enforcement, and retry-key lineage conflict/replay. These fixes add no
customer route or production authentication capability and do not constitute a full independent
security audit.

## Worktree

No files were staged, committed or pushed. The repository already contained extensive tracked
modifications and untracked P1.9/privacy/application work; those changes were preserved. This
report records the P1.9.6 work but does not assert that unrelated dirty files belong to this
milestone. No P1.9.7 work was started.

---

# P1.9.7 — Implementation Step 1 Report

**Scope:** Retention policy, deletion tombstone and hold lifecycle foundation

**Status:** Implemented as a synthetic-only SQLite control model; P1.9.7 is not complete

## Implemented

- Added migration 5 for tenant-scoped retention policies, deletion tombstones and data holds.
- Added validated domain enums/dataclasses for policy categories, start events, policy states,
  tombstone reasons/states, hold reasons/states and optimistic versions.
- Retention policy activation supersedes the current active policy for the same organisation and
  data category. `UNCONFIGURED` is a valid non-active state and cannot be activated.
- Policy, tombstone and hold writes use canonical opaque identifiers, bounded idempotency keys,
  tenant/organisation foreign keys and optimistic versions.
- Deletion tombstones represent `PENDING`, `DELETING`, `PARTIAL`,
  `BACKUP_EXPIRY_PENDING`, `COMPLETED`, `FAILED` and `CANCELLED` intent. They identify
  stable existing entity references and do not contain source content or caller paths.
- Active holds block tombstone transitions into `DELETING` for matching organisation, category
  and target. Hold release is separately authorized and versioned.
- Tombstone and hold transitions, policy supersession and audit/outbox events share
  `BusinessStore.transaction()`; stale or invalid transitions roll back.
- A synthetic-only `RetentionControlService` uses P1.9.3 sealed principals and an injected
  action-specific authorizer. Production authorizer wiring is not present.

## Authorization and tenant isolation

- Policy activation/retirement, tombstone creation/transition and hold creation/release are
  separate action capabilities in the synthetic adapter.
- Adapter access requires exact principal/authorizer actor and organisation match, verified tenant
  context, matching organisation status and matching organisation tenant ID.
- Membership view capabilities are not treated as policy, tombstone or hold authority.
- Tombstone and hold target existence is rechecked in the organisation-scoped SQLite store.
- Unknown or foreign organisation targets fail closed. Caller-supplied IDs cannot broaden hold
  scope because hold targets are explicitly matched to existing references.

## Lifecycle behavior

Policy lifecycle:

| Current state | Allowed next state(s) |
|---|---|
| `UNCONFIGURED` | `DRAFT`, `RETIRED` |
| `DRAFT` | `ACTIVE`, `RETIRED` |
| `ACTIVE` | `SUPERSEDED`, `RETIRED` |
| `SUPERSEDED` | `RETIRED` |

Tombstone lifecycle:

| Current state | Allowed next state(s) |
|---|---|
| `PENDING` | `DELETING`, `FAILED`, `CANCELLED` |
| `DELETING` | `PARTIAL`, `BACKUP_EXPIRY_PENDING`, `COMPLETED`, `FAILED`, `CANCELLED` |
| `PARTIAL` | `DELETING`, `BACKUP_EXPIRY_PENDING`, `FAILED`, `CANCELLED` |
| `BACKUP_EXPIRY_PENDING` | `COMPLETED`, `FAILED`, `CANCELLED` |
| `FAILED` | `DELETING`, `CANCELLED` |
| `COMPLETED`, `CANCELLED` | Terminal |

Hold lifecycle:

| Current state | Allowed next state(s) |
|---|---|
| `ACTIVE` | `RELEASED`, `EXPIRED` |
| `EXPIRED` | `RELEASED` |
| `RELEASED` | Terminal |

## Audit behavior

- Existing transactional SQLite audit and outbox events are reused.
- Events include actor, organisation, entity, correlation and from/to state metadata.
- Policy, tombstone and hold creation and transition event types are included in the audit table.
- No raw customer content or physical filenames are stored in the control records or events.
- Audit persistence failure rolls back policy/tombstone/hold state changes under the existing
  transaction boundary.

## Exclusions

This step does not perform physical deletion, create/restore backups, implement an expiry worker,
add a customer route, select a real operator authentication provider, enforce real legal authority,
choose production retention durations, add KMS/invitations, or create scheduling infrastructure.

The existing P1.9.5 quarantine foundation and P1.9.6 DPC implementation remain synthetic and
are not promoted or rewired by this step.

## Validation evidence

| Command | Result | Exit |
|---|---|---:|
| `pytest -q tests/unit/test_application_retention_p197.py tests/unit/test_application_persistence_p192.py tests/unit/test_application_identity_p193.py tests/unit/test_application_quarantine_p195.py tests/integration/test_dpc_p196.py tests/integration/test_delivery_e9.py` | 70 passed | 0 |
| `pytest -q` | 540 passed | 0 |
| `mypy --strict` | 205 source files passed | 0 |
| `python -m compileall -q src tests` | Passed | 0 |
| `bandit -r src/workora_engine/application -q` | No findings | 0 |
| Focused Ruff lint/format | Changed application and new test files passed | 0 |
| `git diff --check` | Passed | 0 |

Repository-wide/adjacent delivery-test lint found pre-existing or unchanged findings:

- [test_delivery_e9.py](/workspaces/Workora/workora-engine/tests/integration/test_delivery_e9.py)
  has existing import-order and broad-exception assertion findings.
- Those findings were not modified by P1.9.7 implementation.

## Adversarial review

The implementation review checked tenant/organisation mismatch, forged entity references,
idempotent replay, stale versions, policy supersession, hold/deletion races, audit rollback,
SQLite trigger constraints and persistence restart. Active holds block the covered deletion
transition in the same transaction that holds are created/released. No physical deletion route,
customer-facing exposure or production authorization substitute was introduced.

This was a focused implementation review, not an independent security audit.

## Remaining P1.9.7 work

- Coordinated database-plus-artifact snapshot and restore.
- Tombstone reapplication during restore.
- Quarantine and delivery expiry workers.
- Backup-expiry and outstanding-copy operational reconciliation.
- Exact-host crash, disk-full, power-loss and restore drills.
- Production retention/hold authority and actual operator authorization.
- Operational runbooks and incident/support assignments.

No P1.9.8 work was started.

---

# P1.9.7 — Implementation Step 2 Report

**Scope:** Coordinated synthetic backup and snapshot foundation

**Status:** Implemented as a synthetic-only staged snapshot; restore is excluded

## Implemented

- Added migration 6 for coordinated snapshot lifecycle records.
- Added a tenant-scoped `CoordinatedSnapshotService` that stages snapshots outside the active
  workspace and publishes them only after verification.
- Each snapshot includes:
  - Online SQLite business-state backup
  - SQLite integrity and foreign-key verification
  - Tenant storage objects under `tenants/<tenant_id>/`
  - Tenant metadata and registry objects
  - Tenant delivery journal inventory
  - Artifact and package relationship summaries
  - Retention policy, tombstone and hold summaries
  - Minimal audit event references
- Snapshot manifests contain opaque object identities and lifecycle metadata. Raw customer
  content and original caller filenames are not included in manifests.
- A staged ZIP contains the SQLite backup, tenant objects and signed manifest. It is published
  into a new snapshot directory only after all staged verification passes.

## Consistency boundary

The snapshot uses existing process-local storage lifecycle locks plus a short SQLite write
transaction. Delivery, cleanup and recovery operations that use the existing delivery lifecycle
lock are serialized during SQLite backup and initial inventory establishment.

The consistency boundary is:

1. Acquire the existing delivery lifecycle lock.
2. Enter a serialized SQLite transaction.
3. Create the snapshot record and audit the STAGING state.
4. Use a separate read connection to create the online SQLite backup.
5. Inventory tenant files, registry records and delivery journals.
6. Release the write barrier.
7. Copy and hash only the inventoried objects.
8. Reinventory files and recheck registry/journal relationships.
9. Verify the archive and manifest before publication.

This prevents unrelated mutations from occurring while the consistency inventory is
established. It does not prove atomic consistency across independent resources after the barrier
is released. If a file or registry record changes, the recheck fails and the snapshot is removed.
Transient mutation that returns exactly to the same bytes before recheck cannot be distinguished
from an unchanged object; exact-host physical-time freeze evidence remains outside this step.

## Locking and coordination

- Existing `storage_lifecycle_lock` serializes delivery, journal and cleanup operations in-process.
- `BusinessStore.transaction()` provides the SQLite write barrier and optimistic snapshot record
  transition.
- `ArtifactRegistry.list_*()` rechecks the tenant-bound registry context and is re-read after copy.
- `list_journals()` validates tenant and journal ownership and malformed journals fail closed.
- Snapshot staging is under a dedicated snapshot root and is not used as engine storage.

The mechanism is process-local and does not claim multi-process or network-filesystem
coordination. One host/process ownership remains required.

## Integrity and isolation

- Database backup is created only with the existing online SQLite backup API.
- Database backup is re-opened and checked for integrity, foreign keys and migration schema.
- Every source file is checked for regular-file type, no symlinks, safe relative path and tenant
  ownership.
- Source size and SHA-256 are compared before and after copy.
- ZIP entries are limited by object count, entry bytes and total snapshot bytes.
- Unsafe paths, archive path traversal, duplicate entries and symlinks fail verification.
- Snapshot root and staged/final objects use owner-only permissions.
- Existing valid snapshots are not overwritten: staging/final destination collisions fail.

## Retention, tombstone and hold metadata

The manifest records:

- Active and historical retention policy identifiers, category, version and status.
- Tombstone identifiers, target references, status and outstanding backup-copy counts.
- Hold identifiers, target scope and status.
- Snapshot correlation and audit references.

The snapshot does not erase or overwrite tombstone/hold history and does not mark deletion
complete. Production durations remain unapproved and no backup expiry or physical deletion is
implemented.

## Failure and recovery behavior

Failures fail closed and mark the snapshot record `FAILED` where audit persistence permits:

- SQLite backup and database verification failure
- Source missing or modified
- Unexpected or replaced file inventory
- Symlink or unsafe path
- Registry or journal mismatch
- Cross-tenant reference
- Destination collision
- Disk/write failure
- Archive or manifest corruption
- Final verification failure
- Process interruption leaves identifiable `.snap_<id>.staging` directories

`recover_staging()` uses the existing lifecycle lock, removes only bounded snapshot staging
directories and marks matching snapshot records failed. It never deletes a published snapshot or
active engine storage.

## Authorization and audit

- Snapshot creation and staging recovery require an injected action-specific
  `SNAPSHOT_CREATE` or `SNAPSHOT_RECOVER` capability.
- Access requires an exact sealed P1.9.3 principal/actor, organisation, verified tenant context
  and active organisation/tenant binding.
- Membership view capabilities are not used as snapshot authorization.
- Snapshot lifecycle changes and audit/outbox events share SQLite transactions.
- Audit events contain actor, organisation, snapshot, correlation and state metadata only.

## Validation evidence

| Command | Result | Exit |
|---|---|---:|
| Focused snapshot, retention, persistence, identity, quarantine, DPC and delivery tests | 75 passed | 0 |
| Strict Mypy source check | 206 source files passed | 0 |
| Compileall | Passed | 0 |
| Application/snapshot Bandit | No findings | 0 |
| Scoped Ruff lint/format | Passed | 0 |
| Full pytest | 545 passed | 0 |

## Remaining limitations

- No restore or tombstone reapplication.
- No coordinated snapshot of a multi-process deployment.
- No exact-host crash/power-loss/disk-full proof.
- No production backup location, encryption, expiry or scheduling.
- No real operator authorizer or production backup API.
- No physical deletion or quarantine expiry worker.

P1.9.7 Step 2 is not complete evidence of production snapshot durability.
