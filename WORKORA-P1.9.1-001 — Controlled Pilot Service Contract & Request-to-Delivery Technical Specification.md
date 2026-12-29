# WORKORA-P1.9.1-001 — Controlled Pilot Service Contract & Request-to-Delivery Technical Specification

**Milestone:** P1.9.1
**Status:** Design only; no implementation or test execution
**Repository inspected:** `/workspaces/Workora`, branch `main`
**Date:** 2026-12-28
**Product boundary:** Three outcome-oriented managed services; Standard Processing default preference and Private Processing with no external AI

> Every statement about current functionality below is labelled or accompanied by source/test evidence. Everything under “proposed” is a design, not an implemented feature or passed test.

## 1. Executive summary

Workora currently has a Python engine package and CLI containing meaningful service processing, tenant-scoped local storage, artifact registries, privacy policy/consent components and journaled delivery. It does not have a customer application, HTTP API, account and membership system, request/quote workflow, product-level job database, operator portal, malware scanning integration or authenticated customer download path. Existing tenant context is a trusted engine execution object; it is not customer authentication.

The pilot should be one invite-only, operator-assisted workflow for the three existing services. Keep the existing deterministic engines; add a small application layer that creates immutable approved scope versions and durable requests, holds uploads in quarantine, requires local malware scanner success plus file validation and customer scope approval before processing, records human release review, then serves verified completed artifacts through authenticated organization-scoped downloads.

The current deployment contract remains binding: Linux/POSIX local storage, one process per private storage root, multiple threads within that process, same-filesystem hard-link support, and no Windows/network filesystem claim. File publication and metadata registration are recoverable sequences rather than one transaction. The application must not bypass `DeliveryService` or its journal.

**Recommended persistence decision:** use one SQLite database in WAL mode for the new application’s transactional business state, on the same supported local host but outside engine-owned artifact paths; serialize writes through one application process and use foreign keys, unique constraints and optimistic versions. Keep engine storage and registries on their existing interfaces. This is a proposed small-host choice, not current implementation; confirm SQLite `fsync`/locking and backup behavior on the actual supported filesystem before real customer data. JSON/JSONL remains suitable for existing bounded engine metadata but is a poor application source of truth for concurrent request, membership, approval and queue transitions.

**Important gates before real customer uploads:** choose/configure a real local scanner; prove fail-closed scan outcomes; approve retention and backup lifecycle; verify complete metadata-plus-artifact recovery; establish account/session/recovery and operator access controls; validate service-specific benchmark bounds; obtain appropriate business/legal approval for actual customer and data scope. Synthetic or test-double scan evidence does not satisfy the scanner gate.

## 2. Scope and non-goals

### In scope

- Invite-only accounts and organization membership; minimal customer request, quote, approval, file intake, status, operator review and delivery flows.
- Bounded pilot service contracts for Data Processing & Consolidation, PDF & Invoice Extraction, and Reports & Business Intelligence.
- Tenant and actor propagation to existing engines, fail-closed upload scanning, deterministic processing, review, journaled delivery, retention and recovery requirements.
- Proposed HTTP contracts and implementation/verification sequencing.

### Out of scope

- Business Workflow Automation; marketplace; generic workflow builder; chatbot; scripts or developer-facing service as the product.
- Live external AI/OCR provider integration is not implemented in this specification baseline. P1.9.1.1 v1.1 supersedes the pilot-wide prohibition with Standard and Private modes: Standard external AI requires applicable authorisation, approved provider/purpose/data scope, disclosure and shared governance; Private prohibits external AI for the full job lifecycle.
- Implementation, migrations, actual scanner integration, dependency installation, credentials, cloud selection, or testing in this design milestone.
- Microservices, Kubernetes, Redis, message brokers, multiple application processes sharing a private root, multi-host storage, or claims for Windows/network filesystems.
- A full public SaaS admin console, interactive BI platform, instant quotes, self-service custom pipelines, or unattended recurring reports.

## 3. Verified current architecture

### 3.1 Present components and boundaries

| Area | Verified in source | Verified by tests/docs | Limitation relevant to P1.9.1 |
|---|---|---|---|
| Execution and data processing | `processing/orchestrator.py::PipelineOrchestrator.run`, `processing/data_processing_pipeline.py::run_data_processing_pipeline`, service code under `services/data_processing/`, CLI in `cli/main.py` | `tests/e2e/test_e11_acceptance.py`; `tests/integration/test_consolidation_engine.py`, `test_e6_delivery_and_cli.py`; E11 report | Engine run IDs and metadata are not a customer request/quote lifecycle. E11 says no full 1M-row end-to-end benchmark. |
| Tenant identity | `storage/tenant.py::TenantExecutionContext`, `require_verified_tenant_context`, `TenantJobOwnershipStore` | Privacy test history includes missing/forged/context-mismatch and cross-tenant scenarios; `tests/integration/test_privacy_p1_8_2_11.py` covers delivery integration | The context accepts `verified_by_auth_layer=True` as a constructor flag. It is trusted only when created by a server-side identity boundary; never accept it, tenant ID or actor ID from a client payload. |
| Tenant storage | `storage/tenant_local.py::TenantScopedStorageBackend`; `storage/local.py::LocalStorageBackend`; `storage/process_guard.py::acquire_storage_root` | `tests/integration/test_privacy_tenant_storage_p1_5.py`, `test_privacy_storage_execution_p1_8.py`, `test_privacy_p1_8_2_7.py` and other P1.8 tests | Tenant namespaces and ownership guards protect engine storage operations. They do not decide whether a human user belongs to an organization. Storage process guard supports one process per canonical root in tested Linux/POSIX conditions. |
| Metadata | `storage/metadata.py::LocalMetadataStore`; JSON records and transition files under private directories | `tests/unit/test_checkpoints_and_metadata.py`, recovery tests | It is engine metadata, not an app-wide relational domain store. Do not overload engine job IDs as business request IDs. |
| Artifact registry | `delivery/registry.py::ArtifactRegistry`, `open_tenant_scoped`, `register_artifact`, `ensure_artifact`, `prepare_download`, package methods | `tests/unit/test_artifact_registry.py`, E9/DEX/RBI integration and E2E tests | Registry is bound to a tenant context/root and checks ownership/integrity. It does not authenticate a web user or enforce organization membership. |
| Delivery and recovery | `delivery/service.py::DeliveryService.publish_prepared_package`, `ensure_completed_delivery`, `recover_incomplete_deliveries`, `retrieve_artifact`, `run_cleanup`; `delivery/journal.py` state validation/persistence | `tests/integration/test_privacy_p1_8_2_11.py` and delivery tests; full acceptance details in `WORKORA-PRIVACY-011.md` P1.8.2.11 | Only verified on Linux/POSIX local root and same filesystem. Journal and registry operations are recoverable sequences, not a multi-file/database transaction. Use the delivery service and expose only completed, verified artifacts. |
| Process ownership | `storage/process_guard.py::acquire_storage_root` locks the canonical root and fails when another process owns it | P1.8.2.7 tests documented in `WORKORA-PRIVACY-011.md` | No second app/worker process may initialize a backend over the same root. A design that puts the root behind a multi-process web server/worker pool violates the contract. |
| Backup/recovery | `operations/backup.py::{create_metadata_backup,verify_backup,restore_metadata_backup}`; `operations/recovery.py` scans engine execution artifacts and cleans stale temporary resources | E10 runbooks and RBI12 recovery scenario; E11 assessment | `create_metadata_backup` is a metadata backup, not a customer file/archive lifecycle backup. It does not establish restore of the application database plus all uploads, outputs, quarantine and delivery state. |
| Retention/cleanup | `DeliveryService.run_cleanup`; service-specific cleanup including DEX; `ReportingIngestionService.cleanup_expired_sources`; `RecurringExecutionService.cleanup_executions` | E10, DEX10, RBI reports and privacy tests | These are component cleanup functions. There is no application-wide policy assignment, scheduled deletion request, deletion proof across backups, or customer-facing retention workflow. |
| Audit and redaction | `privacy/audit.py::PrivacyAuditLog` hash chain/checkpoint; `privacy/redaction.py`; DEX7 `AppendOnlyAuditLog`; artifact registry audit | Privacy unit/integration tests; docs note local hash chain detects tampering but does not prevent a privileged same-boundary rewrite | DEX7 audit log is in-memory in its current implementation. The application needs durable business lifecycle audit. Do not describe hash chaining as WORM/tamper-proof. |
| Policy and consent | `privacy/policy.py::PrivacyPolicyEngine`, `privacy/consent.py::ConsentStore`, `privacy/gateway.py::AiDataGateway`, privacy models | `WORKORA-PRIVACY-002` onward and P1.8 privacy tests; current service mode helpers resolve policy | Existing controls are foundations, not customer mode UX or complete shared orchestration. No live provider exists. P1.9.1.1 v1.1 governs Standard/Private; no direct provider path is allowed. |
| Scanner and platform app | No scanner implementation or app/API/auth/request/quote/upload/download application found in `workora-engine/src`; `docs/security.md` explicitly says no malware scanner | E11 report says unattended real customer workloads not production-ready | Pilot must not accept real customer files until a genuine local scanner and customer app gates exist. No fake scanner is a production option. |

### 3.2 Evidence and source references

Main references inspected: `WORKORA-P1.9-001 — Product Readiness Assessment & Next-Phase Architecture Plan.md`; `Workora/WORKORA-ENGINE-001 - Core Engine Architecture & Reliability Specification`, especially §§6–24; `Workora/WORKORA-TECH-001 - Technical Architecture & System Design.txt`, especially §§2–3, 5–8, 12, 14, 17–20; `Workora/Workora - Product Idea.txt`; `WORKORA-PRIVACY-001.md` through `WORKORA-PRIVACY-011.md`; `workora-engine/docs/security.md`; E11, DEX11 and RBI12 acceptance/readiness reports; and source/test paths named above.

The privacy history is chronological, not all simultaneously-current. `WORKORA-PRIVACY-001.md` contains pre-implementation statements that central privacy components did not exist; current source has `workora_engine/privacy/`. Earlier P1.8 reports document gaps before the later journal work. The current deployment and delivery conclusion is the P1.8.2.11 section at the end of `WORKORA-PRIVACY-011.md`, which accepts DEX9 journal integration inside the stated local POSIX boundary and explicitly preserves non-transactional publication/metadata semantics. Historical reports are evidence of findings and remediation, not current state where superseded.

### 3.3 Unverified or absent items

- No API contract or deployed web app is present to inspect. Endpoints below are new proposals.
- No email provider, account recovery channel, authentication/session store, web security middleware, customer support tooling, malware scanner, application database, product retention policy, or full backup of customer artifacts is configured or verified.
- The private engine path has `0o700`/`0o600` local permissions and path/symlink/archive protections in inspected code/docs; encryption-at-rest, host threat model and backup encryption are not established here.
- Application/engine adapter call topology must be resolved before implementation. Any engine process accessing a private root must respect the one-process guard. Do not make concurrent HTTP workers each open the same root.

## 4. Pilot service contracts

Contract values and limits in this section are **proposed offer boundaries**. Exact file size, file count, row count, page/document count, turnaround and concurrency are unset until benchmarked on the pilot host and approved by the business owner. Unsupported requests receive an operator explanation and a separate quote or decline; no automatic best-effort processing.

### 4.1 Data Processing & Consolidation

| Contract item | Pilot definition |
|---|---|
| Customer problem | Combine and reconcile customer-authorized business datasets into a dependable, documented result. Examples may include recurring sales, inventory, finance or operations extracts, but each request must identify its business outcome and decision use. |
| Inputs | Customer-provided CSV and XLSX workbooks, multiple files allowed within a benchmarked offer cap; data dictionary, column definitions, business rules, expected totals and source-of-truth precedence where available. SQL/live integrations are not offered in the first pilot. |
| Supported evidence | Shared CSV/XLSX ingestion, schema/profile, mapping and consolidation, deterministic standardization, deduplication, reconciliation, quality checks and delivery are implemented. Synthetic E11 and consolidation tests verify selected cases. Full end-to-end large-data capacity is not verified. |
| Processing | Inventory files and schema; profile data; propose/review mappings; preserve raw source; standardize formats; apply explicitly approved transformations; identify exact duplicates separately from conflicts; reconcile counts/totals/keys; assess quality; produce exceptions and validated outputs. Do not silently choose conflict precedence. |
| Deliverables | Agreed consolidated CSV/XLSX plus reconciliation summary, source/field mapping, quality/exception report and manifest with input hashes, config/version, counts and output hashes. Diagnostic detail may be operator-only if sensitive. |
| QA and human review | Operator approves mapping, transformation and duplicate/conflict policy before processing. Compare input/output row counts and agreed control totals; inspect rejected/unmapped/ambiguous rows; rerun deterministic golden checks; reviewer signoff for material finance or customer-defined critical totals. |
| Exceptions/unsupported | Unclear schema, conflicting business rules, encrypted/password files, unsupported workbook features, formula-dependent values not recalculated, malformed data, unknown units/currency, unbounded or benchmark-exceeding volume, or unexplained reconciliation deltas require clarification, scoped change, or decline. No silent omission. |
| Customer responsibilities | Authority to provide every file; explain source meaning, target outcome, units/currency/date formats, match keys, precedence and tolerances; identify sensitive columns; approve mapping/rules and output acceptance. |
| Workora responsibilities | Protect files, state the transformation/version, report rows accepted/rejected and unresolved exceptions, preserve traceability, disclose limits, validate outputs and deliver only the reviewed agreed package. |
| Acceptance/completion | Quote approved; all accepted inputs security-cleared and validated; agreed outputs produced; counts and controls reconcile or all differences are approved/documented; QA signed; package integrity verified; customer has authenticated delivery access. |
| Rework/change boundary | Defects against the approved mapping/rules are correction work. New source files, changed mappings, newly requested fields, new business rules or changed tolerance are a new quote/scope version. A rerun creates a new execution and provenance; never overwrite prior deliverables. |
| Exclusions | Data entry/correction of unknown truth, business/legal advice, integration setup, unbounded data cleansing, source-system changes, unsupported macro execution and unapproved transformations. |
| Retention | Inputs, mappings, exceptions and outputs have policy/version and request linkage. Operator must not copy customer files into local downloads or test fixtures. Retention duration is a business decision; deletion includes inputs, outputs and backup expiry conditions. |

### 4.2 PDF & Invoice Extraction

| Contract item | Pilot definition |
|---|---|
| Customer problem | Convert a bounded batch of customer-authorized invoices into structured records with visible validation and review outcomes. |
| Inputs | PDF files only for a first controlled offer; native/digital PDFs can be considered after workload validation. Scanned PDFs are blocked from an offer until an approved local OCR runtime and held-out labelled layout/language evaluation pass. Image/TIFF ingestion code does not imply a supported product promise. Bulk count/page/size caps are unset pending benchmark. |
| Supported evidence | DEX ingestion, native PDF processing, classifier/layout, header and line-item extraction, financial checks, confidence/review states, DEX7 correction/revalidation, DEX8 checkpoint/retry and DEX9 packaging are present. DEX11 synthetic E2E scenarios passed per report. It reports no labelled real invoice corpus and no live OCR/language test. |
| Processing | Quarantine/scan; validate PDF signature and parser safety; extract native text/layout; identify document type/vendor where supported; parse header and line items; record source page/field evidence; validate arithmetic/date/currency; preserve each document outcome. Never infer a missing financial field silently. |
| Deliverables | Agreed CSV/XLSX/JSON package with one row per invoice and line-item detail as scoped; original file references by opaque ID; field status/confidence and review outcomes; accepted/rejected/reviewed batch summary, manifest and hashes. No arbitrary layout guarantee. |
| QA and human review | All critical fields are validated. Any required field missing, ambiguous, below an agreed confidence threshold, arithmetic mismatch, unsupported layout, duplicate conflict or OCR uncertainty becomes `REVIEW_REQUIRED` or rejected. Human corrections retain old/new value, reason, reviewer and revalidation evidence. Operator approves export policy. Customer approval of quote is separate from Workora review. |
| Exceptions/unsupported | Live OCR not configured; untested language/layout, handwriting, complex tables, poor scan quality, encrypted PDFs, active content, unsupported object streams, ambiguous currency/date or line-item matching, and malformed/oversized files are rejected or reviewed under the exact offer. DEX11 notes parser limitations including `/ObjStm`/Type3 coverage. |
| Customer responsibilities | Provide lawful, complete source PDFs; identify expected fields, vendor classes, currency/date conventions and duplicate policy; supply labelled expected output for acceptance where applicable; clarify ambiguous document semantics. |
| Workora responsibilities | Keep original document linkage and exception status, state tested format scope, review uncertain results, prevent unapproved records from entering approved aggregates, validate every package and communicate exclusions. |
| Acceptance/completion | Agreed batch entirely accounted for as accepted, rejected or review-required; critical fields either pass defined validation or have signed human dispositions; line items/control totals reviewed as scoped; output package reopens and hash-verifies; no unresolved item is labelled approved. |
| Rework/change boundary | Correction of extraction mistakes within agreed layouts is rework. New vendor/layout/language, scanned OCR scope, different field taxonomy or additional batch changes are separately scoped. Reprocessing uses a new execution/config fingerprint; preserve earlier review decisions and package. |
| Exclusions | Accuracy percentage claims without a held-out labelled corpus; guaranteed extraction from arbitrary documents; OCR for scanned/image files before OCR gates; autonomous accounting decisions, payment authorization or legal interpretation. |
| Retention | Original invoices and derived personal/financial data receive restricted operator access. Private mode has no external AI/OCR transfer; Standard external processing requires applicable approval and disclosure. Retention/deletion must cover document images, OCR text, evidence snippets and backups; raw data must not enter logs. |

### 4.3 Reports & Business Intelligence

| Contract item | Pilot definition |
|---|---|
| Customer problem | Produce a reviewed, reproducible report or KPI package from approved customer data and agreed metric definitions. |
| Inputs | CSV/XLSX snapshots and a written metric glossary, business definitions, period/timezone, units, currency/FX source if relevant, grain/join keys, expected controls and audience. No live database/application connector in initial offer. |
| Supported evidence | RBI ingestion/profiling, model/metric registry, Decimal calculation, reconciliation, templates, CSV/XLSX/PDF output, dashboard data/spec packages, recurring scheduler and backup components exist. RBI12 reports E2E scenarios and a controlled operator-assisted single-node engine pilot for T3/T8. It reports 2/8 templates blueprint-defined, style limits and high-memory paths at 1M rows. RBI12 also reports a restart-hydration gap, but current uncommitted source has JSON `_load_from_disk` hydration methods in several registries/services (`metric_registry.py`, `model_registry.py`, `registry.py`, `template_registry.py`, `dashboard_registry.py`, `reconciliation_service.py`, `recurring_service.py`). Current test code includes reload assertions in `tests/integration/test_rbi_metric_registry.py` and restart hydration/tenant assertions in `tests/integration/test_privacy_remediation_p1_8_2.py`. The report is stale for source presence; tests were inspected but not run in this documentation milestone. |
| Processing | Validate source snapshots and grain; approve model and versioned metric definitions; calculate deterministically; independently reconcile; identify missing/late/zero periods separately; generate only compatible agreed T3/T8 report output; validate totals and exports; operator reviews. |
| Deliverables | Reviewed CSV/XLSX/PDF report and reconciliation/definition summary; optionally a vendor-neutral dashboard JSON package/spec. No interactive customer dashboard is included. |
| QA and human review | Customer approves metric definitions and source precedence. Check exact financial calculations/currency policy, join-fanout guards, period completeness, reconciliation status and output rendering. Block or label output with mismatch; reviewer approves financial or externally presented report. |
| Recurring consideration | RBI recurring scheduler exists (`services/reporting/recurring_service.py`), and current source loads persisted definitions/executions on initialization; current test code includes restart hydration assertions. RBI12 predates that source/test state. Pilot runs are manually initiated, reviewed reporting periods. No scheduled, unattended refresh or real-time promise until the current tests pass on the implementation baseline and recovery, notification and operations are validated. |
| Exceptions/unsupported | Ambiguous KPI definition, mixed currencies without approved FX, unsafe join fanout, missing source period, unapproved template, large data outside tested envelope, unsupported visual/format requirement, or request for live refresh is clarified, separately scoped or declined. |
| Customer responsibilities | Supply authorized snapshots, definitions, source ownership, currency and timing rules, metric owners, expected control totals and report audience; approve definition and final use. |
| Workora responsibilities | Version and trace source/config/metric definitions; surface missing/conflicting data; independently reconcile; explain whether output is diagnostic, warning or approved; keep the final approved report linked to its evidence. |
| Acceptance/completion | Approved definitions and period; all input sources accounted for; critical calculations independently reconcile; output validations pass; exceptions resolved or explicitly accepted; operator QA and delivery integrity pass. |
| Rework/change boundary | Correct output inconsistent with approved definitions is rework. New metrics, changed source grain, FX logic, periods, templates, connectors, interactive BI or automated schedules are new scope. Preserve all prior metric versions and report packages. |
| Exclusions | Real-time dashboards, embedded Power BI/Tableau, broad template catalogue, unapproved KPI invention, autonomous forecasts/advice, unattended recurring reporting and unsupported high-volume claims. |
| Retention | Store only agreed source snapshots, definitions, reconciliation evidence and delivered package for approved duration. Metrics/outputs may reveal sensitive small groups; restrict access and avoid raw rows in manifests/logs. |

### 4.4 Evidence classes used in contracts

| Label | Meaning |
|---|---|
| **Source implemented** | Code path exists in current inspected worktree; not alone proof it works for a customer workload. |
| **Synthetic tested** | Tests/acceptance reports verify constructed cases; not real-world quality evidence. |
| **Real-data validation required** | Requires appropriately authorized customer-like or customer-approved labeled evidence before a promise. |
| **Benchmark required** | Limit or SLA must be measured on a declared host/dataset before it is offered. |
| **Unverified** | No sufficient source/test/operational evidence found. |

No public pricing, throughput, accuracy, retention period, concurrency, supported maximums or completion SLA is created by this design.

## 5. Domain model

Use opaque UUID/ULID-like identifiers generated server-side (identifier format is an implementation decision); never derive IDs from customer filenames or accept them as authorization. Every customer-owned record carries `org_id`; files/artifacts also carry an engine `tenant_id` mapping. Keep relational foreign keys and unique constraints on organization-owned relationships. Use UTC timestamps and optimistic `version` for mutable state. Actor and event history are append-only; edits create versions/events.

| Entity | Purpose, principal fields and relationships | Persistence, visibility and invariants |
|---|---|---|
| **Organisation** | Tenant/account boundary: `org_id`, internal `tenant_id`, display name, status, created/closed timestamps. Owns memberships, requests, files, jobs and deliveries. | Durable DB; customer-visible own profile. Unique one-to-one `org_id` ↔ tenant namespace mapping. Only auth service creates trusted mapping. Do not expose `tenant_id` as a credential. |
| **CustomerAccount** | Human principal: `account_id`, verified login identifier, auth credential reference/hash, status, recovery state, timestamps. | Durable DB; user may see own profile. Login identifier unique normalized. Secrets/tokens hashed, never logged. |
| **OrganisationMembership** | `membership_id`, `org_id`, `account_id`, role, status, version, granted/revoked by/time. | Durable DB; organization owner sees own membership subset. Unique active membership per org/account. Revocation immediately blocks next request. |
| **Invitation** | `invitation_id`, org, normalized target address, role proposal, token hash, issued/expires/accepted/revoked timestamps, issuer. | Durable DB; operator/owner sees limited state. Single-use token stored hashed; acceptance transaction atomically creates/activates account membership. |
| **ServiceDefinition** | Stable service code, published availability and safety gates. | Versioned code/config or DB seed; customer-visible catalogue. Only three services, no workflow automation. |
| **ServiceOfferVersion** | `offer_version_id`, service code, inputs, outputs, caps, exclusions, QA, price approach, terms hash, valid dates, approval state. | Immutable version; customer sees active offer. Quote pins version; edits create new version. Benchmark-dependent caps cannot be published until measured/approved. |
| **ServiceRequest** | Business outcome request: `request_id`, org, requester, service/offer version, customer description, status/version, timestamps, idempotency key. | Durable DB; customer org and assigned operators. Not an engine job. Changes use events/version; scope re-quote supersedes approval. |
| **ScopeQuote** | Versioned scope, estimated fee/currency, delivery target/assumptions, input list, exclusions, validity, author, status, content hash. | Durable immutable versions. Customer can accept/reject current unexpired quote only; acceptance actor/time/hash recorded separately. Never edit accepted quote in place. |
| **CustomerApproval** | Acceptance/rejection of exact quote/terms/privacy version: actor, timestamp, quote hash, terms version, decision, request. | Durable append-only record, customer-visible. Revoke/expire does not delete history; scope change requires a new approval. |
| **ProcessingTermsAcknowledgement** | Versioned processing/privacy notice acknowledgment with actor, org, text/version hash, timestamp and purpose. | Durable append-only. Business/legal owner defines content. Not AI consent and not a substitute for legal contract. |
| **UploadedInputFile** | Logical customer file: `file_id`, org/request, original safe display name, detected type, bytes, SHA-256, ownership, upload ID, storage key reference, state and timestamps. | Durable metadata; source bytes in private tenant storage. Customer sees own safe name/state; operator sees scan and validation evidence. Never path-authorized by filename. |
| **UploadQuarantineRecord** | One upload attempt: random `upload_id`, request/org, expected size/hash optional, temp opaque key, received bytes, scan/parser result IDs, scanner identity/version, expiry and state. | Durable DB + quarantine bytes. Operator-only diagnostics; customer receives safe status. No engine input key until all promotion gates pass. |
| **OperatorCase** | Small work queue record for request, assigned operator/reviewer, stage, priority, next action, hold reason code, optimistic version. | Durable DB; assigned staff only. No broad admin override. Customer sees normalized status, not internal notes. |
| **Job** | Approved work unit: `job_id`, org/tenant, request and accepted quote, service code, immutable config fingerprint, input IDs/hashes, status, cancellation policy. | Durable DB linked to engine job ID. Created only after quote approved, terms acknowledged, all selected files clean/validated/promoted, offer still valid. |
| **Execution** | One logical processing run under a job: `execution_id`, engine execution ID, config/engine version, start/finish, state, result IDs. | Durable DB + engine metadata. Reprocess creates a new execution; resume is same execution only if engine contract says so. |
| **ProcessingAttempt** | One launch/retry attempt for an execution: number, start/end, reason code, operator/system actor, result and retryable flag. | Durable append-only. Stage-level retries remain engine internal. Never reset attempt history or reuse an ID with different input/config. |
| **Exception** | An unresolved schema, reconciliation, invoice field, report metric or infrastructure issue: service code, severity, source link, safe code, state and disposition. | Durable DB; customer gets sanitized clarification only; operator can see evidence under assignment. Preserve unresolved state; no “success” inference. |
| **ReviewDecision** | Human QA/correction/release result: reviewer, role, target/version, decision, reason, evidence reference, timestamp and optional corrected value hash. | Append-only DB; role-gated. DEX7 review evidence may be linked, but product decision persists independently and must not assume DEX7 in-memory audit survives restart. |
| **OutputArtifact** | Product-visible output reference and classification: artifact/package IDs, org/tenant, execution, hashes, size/type, release state, QA decision, retention policy/version. | Durable DB index plus `ArtifactRegistry` record and bytes. Download requires both DB release and registry/journal completion checks. Never overwrite prior artifact version. |
| **Delivery** | One package publication/access lifecycle: delivery ID, request/job/execution, package ID, state, completed journal reference, available/expiry time, access events. | Durable DB reference reconciled against `DeliveryService`; actual bytes/journal remain engine storage. Requesting a download is idempotent; each authorized access is a separate audit event. |
| **RetentionPolicyVersion** | Business-approved service/data-class duration, start event definition, holds, backup expiry behavior, actor/version. | Immutable version in DB. No default number invented. A request pins policy. New policy does not silently rewrite existing promise. |
| **DeletionRequest / DeletionRecord** | Request or authorized operator action; targets, reason, policy, approval, per-copy outcomes, verifier, timestamps and failure state. | Durable DB append-only state. Cannot mark deleted while live file, journal, registry, quarantine or known backup copy remains unaccounted for. Legal-hold determination is an explicit business/legal input. |
| **AuditEvent** | Append-only event: event ID, org if applicable, actor, action, target type/id, before/after state hashes or safe fields, request/correlation ID, timestamp, outcome/reason. | Durable DB plus optionally existing privacy audit subsystem; no raw file contents, auth secrets, scanner output or full invoice values. Hash chains detect change only within stated local boundary. |

### Identity and relationship rules

- One `Organisation` owns one stable engine `tenant_id` namespace. A human may have memberships in several organisations; each API request resolves exactly one active membership. Do not select tenant from a request body/header without authorization.
- Request, quote, approval, file, job, exception, review, artifact and delivery relationships must have same `org_id`; enforce with composite FK/unique constraints or transactional checks, not only application conventions.
- `job_id` is the engine/work unit; `request_id` is the commercial request; `execution_id` is a run; `attempt_id` is a launch/retry. One request can produce a new job only through a new approved scope/change; one job can have multiple executions; each execution can have multiple attempts; artifact/delivery records identify their exact execution and hashes.
- Repeated POST with the same idempotency key and same canonical request returns the original result. Same key with different payload returns `409 IDEMPOTENCY_CONFLICT`. Reprocessing has a new execution ID and explicit reason; it never mutates the prior execution or output.
- Re-delivery of the same verified package returns the same `delivery_id`; a revised package has a new package version and journal. Customer cannot request arbitrary package rebuilds or select another tenant's artifact ID.

## 6. Lifecycle state machines

All state changes are server-side commands in a DB transaction: lock/check expected version, verify actor and org, check source state and preconditions, write new state + audit outbox/event, commit. External filesystem/engine actions happen after a durable intent state and are reconciled idempotently. Never hold a DB transaction open across OCR or long processing. A failed external side effect leaves an explicit pending/recovery state, not a false completion.

### 6.1 Invitation and membership

| Object | States and allowed transitions | Actor/precondition and forbidden behavior |
|---|---|---|
| Invitation | `ISSUED → ACCEPTED`; `ISSUED → REVOKED`; `ISSUED → EXPIRED`; resend creates/replaces token version while prior token becomes unusable. | Owner for own org or restricted Workora onboarding operator issues. Accept only if token hash matches, unused, unexpired, target account verifies address, role permitted, org active. No client-selected org/role override. |
| Membership | `PENDING → ACTIVE → SUSPENDED → ACTIVE`; `ACTIVE/PENDING/SUSPENDED → REVOKED`; `SUSPENDED → REVOKED`. | Owner manages own org memberships; restricted Workora operator can disable for incident. Revocation/suspension invalidates next request and session org selection. No reactivation of revoked record; create new membership with audit. |

```mermaid
stateDiagram-v2
  [*] --> ISSUED
  ISSUED --> ACCEPTED: valid single-use token + verified account
  ISSUED --> REVOKED: owner/operator
  ISSUED --> EXPIRED: expiry check
  ACCEPTED --> ACTIVE: membership activated transactionally
  ACTIVE --> SUSPENDED: owner/operator
  SUSPENDED --> ACTIVE: owner
  ACTIVE --> REVOKED: owner/operator
  SUSPENDED --> REVOKED: owner/operator
```

### 6.2 Request and scope

| Object | States and transitions | Actor/preconditions |
|---|---|---|
| Request | `DRAFT → SUBMITTED → TRIAGE`; `TRIAGE → NEEDS_INFORMATION → TRIAGE`; `TRIAGE → QUOTED`; `QUOTED → TRIAGE` (quote rejected/expired); `QUOTED → ACCEPTED`; `ACCEPTED → INTAKE_PENDING → READY`; `READY → PROCESSING → QUALITY_REVIEW`; `QUALITY_REVIEW → REWORK_REQUIRED → PROCESSING` (new execution) or `DELIVERY_READY`; `DELIVERY_READY → DELIVERED → COMPLETED`; nonterminal states may move to `ON_HOLD`/back only by an authorized operator; eligible nonterminal states may move to `CANCELLED`; operator may `DECLINED` only before acceptance or for a documented unsupported request. | Customer creates/submits own org request and supplies clarifications; operator triages, quotes, holds, declines and assigns; system advances external execution/delivery intents; reviewer authorizes release. `READY` requires accepted current quote/terms and all selected files clean, valid and promoted. `PROCESSING` cannot be entered by customer. `COMPLETED` requires authenticated delivery availability and closure record. No back-transition from delivered/completed; a correction is a linked new scope/job. |
| Quote | `DRAFT → SENT → ACCEPTED` or `REJECTED`; `SENT → EXPIRED` or `SUPERSEDED`; `DRAFT → WITHDRAWN`. | Operator authors; customer with quote-approval permission accepts/rejects exact current hash before expiry. Editing creates new version and marks older `SUPERSEDED`; cannot revive expired/revoked approval. |
| CustomerApproval | `RECORDED_ACCEPT/RECORDED_REJECT`; append-only. | Org member with explicit quote approval permission. System verifies quote hash, terms version, current membership and expiry in same DB transaction. New scope requires new approval record. |

### 6.3 Upload and malware scan

| State | Allowed transition and gates |
|---|---|
| `INITIATED` | Authenticated member creates scoped upload intent for a submitted request; random opaque ID, bound org/request, allowed content policy and expiry. |
| `RECEIVING` | Streaming upload to private quarantine staging; enforce byte/resource limits. Interrupted upload can resume only through same authenticated upload token/session and expected offset/hash rules; otherwise expire and start a new upload. |
| `RECEIVED` | Stream closed; calculate authoritative byte count and SHA-256; client hash is only a comparison hint. |
| `SCAN_PENDING → SCANNING` | Local scanner is configured and healthy; scanner invocation gets private descriptor/read-only path, bounded timeout. No processing on this state. |
| `CLEAN` | Scanner returns valid clean result with scanner/version/signature metadata. |
| `INFECTED`, `UNSUPPORTED`, `SCAN_TIMEOUT`, `SCANNER_UNAVAILABLE`, `INVALID_RESULT` | Fail closed to `REJECTED` or `OPERATOR_HOLD`; do not promote. Retry only per operational policy after scanner recovery, same quarantined bytes/hash and audited new scan attempt. Infection is not retried automatically. |
| `FORMAT_VALIDATING → VALIDATED` | After clean scan, run extension/name normalization, MIME advisory check, magic bytes, format parser, archive/decompression bounds, content checks and service allowlist. Reject if contradictory/malformed; retain safe reason only. |
| `PROMOTION_PENDING → PROMOTED` | Only after file is `CLEAN + VALIDATED`, request scope/quote accepted, terms acknowledged, request/org ownership rechecked and destination job is assigned. No overwrite; same-filesystem safe atomic promotion and hash recheck. DB records intent first, then promotion, then completion; crash leaves reconcilable state. |
| `REJECTED → DELETE_PENDING → DELETED` | Operator/security policy or expiry authorizes quarantine removal; retain minimal deletion evidence. Never let file existence alone imply `PROMOTED`. |

### 6.4 Operator case, job and execution

| Object | State transitions | Required controls |
|---|---|---|
| OperatorCase | `OPEN → TRIAGE → WAITING_CUSTOMER / WAITING_APPROVAL / READY_TO_RUN / EXCEPTION_REVIEW / QA_REVIEW / DELIVERY_APPROVAL → CLOSED`; `ON_HOLD` may be entered/exited by operator; cancellation closes with reason. | Assignment scoped to org/request. Quote author cannot approve own release where a reviewer is required. Internal notes never leak to customer. A case is not authority to bypass request/quote/file gates. |
| Job | `CREATED → QUEUED → RUNNING → REVIEW_REQUIRED / SUCCEEDED_PENDING_QA / FAILED_RETRYABLE / FAILED_FINAL / CANCEL_REQUESTED → CANCELLED`; retry from `FAILED_RETRYABLE` creates a new attempt; approved rework creates a new execution. | Create only after all request gates. Cancellation is cooperative and cannot claim stopped until engine outcome is reconciled. `SUCCEEDED_PENDING_QA` never implies release. Tenant/job ownership asserted before every engine call and artifact association. |
| Execution | `PLANNED → STARTING → RUNNING → ENGINE_SUCCEEDED / ENGINE_REVIEW / FAILED / CANCELLED / RECOVERY_REQUIRED`; `RECOVERY_REQUIRED → RUNNING` only through engine-supported resume or `FAILED_FINAL`/operator disposition. | New logical processing run has new engine execution ID and immutable config/input hash. Stage retry is recorded, bounded and idempotent. Never change input or config under same execution identity. |
| ProcessingAttempt | `STARTED → SUCCEEDED / RETRYABLE_FAILURE / FINAL_FAILURE / INTERRUPTED`. | Append-only; unique `(execution_id, attempt_no)`. Startup reconciler identifies stale `STARTED`; it does not blindly relaunch. Operator/system chooses retry under bounded policy. |

### 6.5 Quality review, artifact and delivery

| Object | States/transitions | Preconditions |
|---|---|---|
| Exception | `OPEN → INVESTIGATING → RESOLVED / CUSTOMER_CLARIFICATION / ACCEPTED_WITH_WARNING / BLOCKED / REJECTED`; accepted-warning requires role and reason. | Must point to source/field/metric and evidence hash where possible. “Resolved” requires deterministic revalidation or documented manual decision. Critical financial/security finding cannot be waived by ordinary operator. |
| ReviewDecision | Append-only `APPROVE`, `APPROVE_WITH_WARNINGS`, `RETURN_FOR_REWORK`, `REJECT`, `REQUEST_CLARIFICATION`; later correction is a new event/decision, not edit. | Reviewer identity/role, target version, reason and evidence required. Quality state derived from required checks; execution status cannot override it. |
| OutputArtifact | `STAGED → REGISTERED_UNRELEASED → QA_APPROVED → RELEASED → EXPIRED/DELETE_PENDING → DELETED`; failures `INTEGRITY_FAILED` or `RECOVERY_REQUIRED` block download. | Registry and complete delivery journal validation, size/hash/manifest checks, operator release decision and current request authorization. Artifact ownership must match org/tenant/job/execution. |
| Delivery | Reuse journal states `PREPARING → STAGED → PUBLISHING → FILES_PUBLISHED → REGISTERING_METADATA → COMPLETED`; any interrupted/conflicting state becomes `RECOVERY_REQUIRED`. Product DB may have `PUBLICATION_PENDING` before engine call and `AVAILABLE` only after completed journal recheck. | `DeliveryService` is sole publisher. No links/download until `COMPLETED`, metadata/package ownership matches and bytes verify. Recovery can complete idempotently under tenant; corruption blocks and escalates. Each download creates an audit event. |

### 6.6 Retention and deletion

| State | Transition and behavior |
|---|---|
| `POLICY_PINNED` | Accepted request pins an approved `RetentionPolicyVersion` and the event from which its clock starts. No default period assumed. |
| `ACTIVE → DUE` | Calculate from versioned rule; check legal/contractual hold status supplied by authorized owner. |
| `DUE → HOLD` | If hold applies, block deletion and record authority/review date; no operator may infer a hold. |
| `DUE → DELETE_PENDING → DELETING` | Authorized deletion job enumerates input, quarantine, intermediate, output, registry, journal and backup copies. It records each target before deletion. Delivery recovery is stopped/settled first under a lock. |
| `DELETING → DELETED` | Mark only after every required live copy is removed or explicitly classified under approved backup-expiry schedule and verification succeeds. If backups cannot be rewritten/deleted immediately, retain `BACKUP_EXPIRY_PENDING`, disclose that fact and do not claim complete deletion. |
| `DELETING → FAILED` | Any permission, hash, ownership, journal or backup discrepancy fails closed and escalates. Retry is idempotent and records each outcome; never broad `rmtree` an unverified root. |

### 6.7 Overall request sequence and forbidden transitions

```mermaid
sequenceDiagram
  actor C as Customer member
  participant A as Application/API
  participant Q as Quarantine + local scanner
  actor O as Operator
  participant E as Existing engine
  actor R as Reviewer
  participant D as DeliveryService + journal
  C->>A: Submit request + idempotency key
  A->>A: Resolve session, active membership, org; record terms
  O->>A: Triage and send quote version
  C->>A: Approve exact unexpired quote hash
  C->>Q: Upload authorized files
  Q->>Q: Bound stream, hash, malware scan, format validation
  Q-->>A: Clean + validated, quarantine record
  A->>A: Promote only when quote + terms + file gates pass
  A->>E: Start tenant-bound job, execution/config/input fingerprints
  E-->>A: Result, exceptions, artifacts (not yet customer-ready)
  R->>A: Record QA/review decision
  A->>D: Publish approved package through journal
  D-->>A: Completed journal + verified registry package
  C->>A: Authenticated download request
  A->>A: Recheck membership, release, journal/hash; audit access
  A-->>C: Stream artifact bytes
```

Forbidden: process before current customer scope approval, terms acknowledgment, clean scan and format validation; accept a client-supplied tenant as identity; approve a quote with a stale hash; allow the customer to approve Workora QA; release unresolved critical exception; expose unjournaled, incomplete or corrupted artifact; skip recovery via direct publication; delete active recovery evidence; treat email notification or file presence as authorization; transition state from a stale version; restart with changed inputs under same execution ID.

## 7. Authentication and authorization

### 7.1 Invite-only account and session design

Proposed flow: an owner/onboarding operator issues an expiring, single-use random invitation; store only token hash. Delivery requires a configured email provider or a reviewed manual invitation process with out-of-band token delivery; neither is currently configured. Acceptance verifies the target address, token, expiry and organization status, then atomically creates/activates the account and membership. Reissue revokes the previous token. Invitation endpoints must be rate limited and responses must not reveal account existence.

Authentication/session mechanics need a stack decision. For a browser app, use server-managed opaque sessions with a high-entropy random cookie (`Secure`, `HttpOnly`, appropriate `SameSite`, narrow path), CSRF protection on state-changing requests, rotation on login/privilege changes, revocation on logout/suspension, and idle/absolute expiries approved by the business owner. Store only session hash/metadata in persistence. No bearer tokens in URLs or local storage. Password reset, if chosen, uses single-use hashed random tokens, short approved expiry, generic response and configured delivery. No recovery provider exists now. Do not build an insecure custom crypto scheme; choose a reviewed authentication library/provider during implementation. Operators require MFA before any real customer data access; exact mechanism/provider is an open decision. Customer MFA can be required or phased by exposure decision, but owner accounts should receive stronger protection.

### 7.2 Roles and permissions

| Role | Own-organization abilities | Explicit restrictions |
|---|---|---|
| Organisation owner | View/manage own org membership and invitations; create requests; upload; clarify; view/approve/reject own org quotes; view/download released own org outputs; request deletion. | Cannot assign Workora staff, edit an approved offer/quote, mark work QA-approved, inspect internal notes, or change tenant ID. Last active owner cannot be revoked without a replacement. |
| Organisation member | Create/view own org requests, upload, answer clarifications, view quote/status and download released artifacts; approve a quote only if owner grants `can_approve_quotes` capability. | Cannot manage memberships by default, view other orgs, approve operator QA or access quarantined/raw internals. |
| Workora operator | View requests explicitly assigned to operator or assigned team; triage, ask clarification, prepare quote, manage processing and exceptions, submit QA candidate, request delivery. | No global arbitrary tenant browse; access reason and assignment required; cannot self-approve high-risk release if designated reviewer required; no direct file path access. |
| Workora reviewer | Assigned-case access; approve/return/reject quality and delivery release; inspect necessary evidence and audit. | No quote/scope edits by virtue of review role; separation-of-duties enforced for cases marked high impact. |
| Restricted platform administrator | **Not needed as a routine pilot role.** Bootstrap/deployment identity may manage service configuration and account lockout with separately audited emergency procedures. | Not a general support bypass. Break-glass requires named actor, reason, short duration, alert and post-event review. |

Central authorization runs after authentication and before object lookup/operation: resolve account → active session → active membership in exactly one `org_id` → permission for action → query object with `(object_id, org_id)` scope → verify relationship/version/state → execute. Return opaque 404/403 behavior that does not leak object existence. Every read, list, file stream, upload state, clarification, quote action, transition, operator view and download uses this path. Never authorize a supplied `org_id`, `tenant_id`, `actor_id`, role or storage key.

### 7.3 Existing tenant identity reuse

Only the trusted backend adapter creates `TenantExecutionContext(tenant_id=<server org mapping>, org_id=<server org>, actor_id=<authenticated account/operator>, verified_by_auth_layer=True)` after checking durable account/membership. The boolean is an assertion boundary, not a cryptographic credential; do not serialize client context or accept it from engine job payload. Before engine action, also bind/verify job ownership through `TenantJobOwnershipStore`; create a tenant-scoped storage backend and tenant-bound `ArtifactRegistry`. For operator actions, retain the real operator actor ID but use the request’s authorized organization context. `as_isolated_backend()` is a physical boundary, not user authorization, per `storage/tenant_local.py` contract.

## 8. Secure upload architecture

### 8.1 Intake pipeline

No current public upload API exists. Proposed per-upload sequence:

1. Authenticated user creates upload intent against an owned request. API checks membership, request state, approved offer file categories and benchmark-backed limits; allocates random `upload_id`, generated object name, expected byte cap and expiry. Client filename is display metadata only.
2. Stream to an opaque private quarantine staging object. Create private directories without symlinks; use descriptor-relative/no-follow safe operations. Do not buffer unbounded content in application memory. Apply total disk reservation, per-request count/bytes and global available-space guards.
3. On completion, close and `fsync` file, calculate server-side SHA-256 and exact size; compare optional declared digest; record `RECEIVED`. Interrupted upload is incomplete and unprocessable. Use bounded resume only when offset and hash are verified; otherwise abandon and expire.
4. Normalize display filename (Unicode normalization, remove path/control chars, length bound) and never use it in storage path. Apply cheap extension allowlist, declared MIME as a non-authoritative hint, magic-byte and raw-size checks only; enforce archive expansion/resource limits before any component can decompress. Reject obvious mismatch. Do not invoke a document/workbook parser yet.
5. Invoke the real local scanner on the immutable raw quarantine bytes with bounded scanner resource/time limits. Only a validated `CLEAN` response for the exact hash permits progression. `INFECTED`, unsupported, timeout, unavailable, crash, invalid result or version metadata failure blocks promotion and processing. Quarantine remains isolated pending safe deletion/escalation.
6. After `CLEAN`, run bounded format parser/content validation, archive structure checks and service allowlist. Existing core protections can be reused only after inspecting their callable contract; intake-specific parser must not perform engine business processing. Parser timeout, crash, malformed content or signature/MIME contradiction rejects the file.
7. After quote/terms/file selection gates, persist a promotion intent and promote to a generated request/job-owned tenant key without overwrite. Reopen/read destination, verify size and SHA-256; then atomically record `PROMOTED`. Reconcile after restart based on intent and hashes. The processable engine key must not exist before successful completion of these gates.
8. Engine input registration records that exact hash/key in job provenance. Engine is called with server-derived tenant context and job ownership. Never hand the engine a user path or arbitrary directory.

### 8.2 Limits and failure behavior

All upload limits are **unset** until benchmarked; proposed settings include max bytes/file, total bytes/request, file count/request, request upload duration, archive count/expanded bytes/ratio, parser timeout, scanner timeout, concurrent intake streams and free-disk reserve. Never present example numbers as supported limits. Enforce limits at reverse proxy and application stream level if a proxy is selected; test that the smaller bound wins. Fail closed on disk pressure, scanner error and storage errors; use safe error codes without filesystem path, scanner stdout, filenames from other tenants or parser stack traces.

Duplicate detection is `(org_id, request_id, sha256, content length)` with explicit policy: same request/same hash returns existing file record if current state permits; same bytes under different request are separately associated only through authorized upload, while optionally warning operator. Never deduplicate across organizations in a way that reveals existence. Unique ID and no-overwrite publication prevent collision.

Abandoned `INITIATED/RECEIVING/RECEIVED` data expires only under a versioned quarantine retention decision. Cleanup acquires the shared lifecycle lock, checks no scan/promotion/recovery is active, verifies tenant ownership and deletes only the recorded exact key. Disk exhaustion triggers intake pause and operator alert; do not auto-delete customer data outside policy.

### 8.3 File-intake security sequence

```mermaid
flowchart TD
  A[Authenticated upload intent] --> B{Request/org/member allowed?}
  B -- no --> X[Opaque deny + audit]
  B -- yes --> C[Stream to random quarantine key]
  C --> D{Bounded + complete + hash verified?}
  D -- no --> R[Reject or incomplete quarantine]
  D -- yes --> E[Normalize name; cheap extension/signature/resource checks]
  E -- fail --> R
  E -- pass --> F[Local scanner on raw bytes: bounded timeout]
  F -- infected/unsupported/unavailable/timeout/invalid --> H[HOLD/REJECT; no promotion]
  F -- clean --> G[Bounded parser and format/content validation]
  G -- fail --> R
  G -- pass --> I{Quote + terms + request still valid?}
  I -- no --> J[Remain clean validated quarantine; no processable input]
  I -- yes --> K[Intent + no-overwrite same-filesystem promotion]
  K --> L{Re-read hash/size + record promotion?}
  L -- no --> N[RECOVERY_REQUIRED; block processing]
  L -- yes --> M[Server-owned tenant input key; engine may process]
```

## 9. Malware-scanning design

### 9.1 Proposed abstraction

```text
Scanner.scan(read_only_quarantine_file, expected_sha256, timeout) -> ScanResult
ScanResult = {status, scanned_sha256, scanner_id, scanner_version,
              signature_set_version?, completed_at, safe_reason_code,
              scan_id, duration_ms}
status ∈ CLEAN | INFECTED | UNSUPPORTED | TIMEOUT | UNAVAILABLE | INVALID_RESULT
```

Contract: scanner receives a read-only descriptor/opaque server path inside protected quarantine, no customer-provided command/path/arguments, no external network. It must scan the exact bytes identified by the expected hash and return a schema-validated result; output/stdout/stderr is bounded and never shown raw. A changed hash, missing scanner/version, malformed response, process exit anomaly, timeout, permission error or unsupported file maps to a non-clean terminal/hold outcome. Only `CLEAN` allows file promotion. Scanner update/definition source and schedule are operations decisions; if updates require network, keep that activity outside customer-data flow and document it. No scanner vendor is selected here.

Scanner unavailable/timeouts: fail closed; maintain quarantine and `SCANNER_UNAVAILABLE`/`SCAN_TIMEOUT`; alert operator; no engine job can start. A retry requires scanner healthy, exact unchanged hash and a new scan record. `INFECTED`: isolate and block; alert authorized operator using safe event only; do not email content or run further parsers. `UNSUPPORTED`: reject/hold and tell customer the format cannot be accepted. `INVALID_RESULT`: treat as unavailable and raise a security event.

Test doubles are injected only through test construction. Production startup has an explicit configured scanner implementation and health probe; a `FakeCleanScanner`/always-clean class is prohibited by type/config and deployment check. Integration tests use a deterministic fake only in test settings and prove it cannot be selected by production config. No real scanner is installed or integrated in this milestone.

### 9.2 Operational prerequisites

Before first real customer file: select and provision a local scanner binary/service on the supported host; pin/record version and definition metadata; run infected test-file, EICAR-style harmless signature, unsupported, timeout, service-down, malformed output and hash-change tests; define update and outage response; ensure scanner cannot access unrelated tenant roots; confirm quarantine permissions and disk capacity; train operator. Do not use external managed scanning in this pilot without an explicit data-transfer/subprocessor decision.

## 10. Operator workflow

Minimum operator queue columns: request ID, service/offer version, org display name (only assigned records), submitted/updated time, status, next action, assigned operator and safe exception count. No customer file content in list view. Detail view shows approved scope/hash, scan/validation results, source mapping, engine provenance and safe exception evidence only for assigned case.

| Stage/action | Operator | Reviewer | Customer | Gate |
|---|---|---|---|---|
| Triage, request completeness, supported scope | Own/assigned case, ask clarification, decline unsupported | May advise | Submit request/clarification | No processing; quote only after scope defined |
| Quote draft/send/revision | Author quote version and price/scope | No routine role | Read, accept/reject current quote | Acceptance exact hash, still valid, active membership |
| Intake review | Review file states; cannot override scan | May inspect security escalation with designated assignment | Upload permitted file, see safe status | `CLEAN` + validated; scanner failures cannot be waived |
| Start/monitor engine work | Assign/start/retry within bounded policy | Review risk if flagged | See sanitized progress | Approved scope/terms, all files promoted, tenant/job binding |
| Exceptions/rework | Resolve routine mappings; ask customer; create new execution if rework | Required for critical financial/DEX release or override | Clarify and approve new scope if changed | Evidence and reason; no hidden value edits |
| QA and release | Submit QA candidate; no self-approval where separation required | Approve, return, reject; signed decision | Cannot self-approve operator review | All service checks and no unresolved critical finding |
| Delivery/completion | Request `DeliveryService` publication; reconcile; notify | Approve release | Authenticated download and acceptance/correction | Journal complete, artifacts verified, membership active |
| Cancellation/escalation | Stop future work, request engine cancellation, hold | Decide high-impact disposition | May request cancellation | Reconcile actual engine state; no false “cancelled” while running |

No broad administrator bypass. Every operator read of sensitive file/evidence records actor, org, request, action and reason; access is assigned and least-privileged. Internal comments, raw diagnostic errors and file paths never appear in customer responses. Quote/scope changes require customer approval; operators cannot silently modify approved scope.

## 11. Processing and engine integration

### 11.1 Adapter contract (proposed)

Create a narrow application service interface, not duplicate processing logic:

```text
prepare_job(approved_request, accepted_quote_hash, promoted_input_refs, tenant_context)
start_execution(job_id, execution_id, immutable_config, tenant_context, idempotency_key)
get_execution(execution_id, tenant_context)
request_cancel(execution_id, tenant_context)
resume_execution(execution_id, tenant_context)  # only if service contract supports it
collect_result(execution_id, tenant_context) -> result refs + quality evidence
```

This is a proposed boundary, not an existing API. It should wrap the actual current service functions: data processing `run_data_processing_pipeline` and/or `consolidate_datasets`; DEX `ingest_documents` / `Dex8BatchOrchestrator.create_batch` + `run_batch` and `package_and_publish_dex9`; RBI `ReportingIngestionService.ingest_sources`, model/metric/calculation/reconciliation and `ReportGenerationService.generate` / dashboard packaging. Implementation must select supported public entrypoints and verify all context, storage and registry arguments from their actual signatures; do not call private `_` methods. The inspected code has no common app adapter today.

### 11.2 Invariants

- Application DB transaction writes `Job` intent and immutable snapshot of `org_id`, `tenant_id`, accepted quote/terms hashes, offer version, service code, ordered input IDs/hashes, config fingerprint, engine/package version, actor and idempotency key. Canonicalize and hash server-owned config; client cannot supply arbitrary engine config or paths.
- Trusted adapter resolves `TenantExecutionContext`; calls `TenantJobOwnershipStore.bind_job`/`assert_job_bound`; uses `TenantScopedStorageBackend` and `ArtifactRegistry.open_tenant_scoped`/tenant-bound registry. Validate same org and input keys. Do not construct `verified_by_auth_layer` from request payload or trust the engine job identifier alone.
- One request-to-job mapping for accepted scope. Retry: same execution and same input/config only when existing engine supports safe resume; top-level restart that may rerun creates a new attempt/execution according to observed engine idempotency. A changed input/config always creates a new execution.
- Set per-offer limits on file/row/document count, memory/time, retries and cancellation. Current engine limits/config values are not automatically product limits. Enforce request resource budgets before execution and record actual measurements.
- Private mode must not reach external AI; Standard-mode calls may use only the shared governance boundary with complete trusted job context. Do not add direct provider clients or bypass AiDataGateway. Existing ISM/DEX/RBI mode resolver metadata alone does not enforce a future AI-capable stage.
- `Engine COMPLETED` or DEX `COMPLETED_WITH_WARNINGS` is not customer-ready. Result is only a candidate for quality review. Persist errors as safe codes; internal exception details remain operator-only and redacted.
- Customer-facing adapter is the only path to engine lifecycle. CLI remains operator maintenance only and is not exposed as an API shell.

### 11.3 Failure and cancel semantics

Write durable execution intent before calling engine. If process stops after intent and before a result, startup reconciler queries engine metadata/journal under same tenant and correlates by IDs/hashes; it does not generate a second run until status is clear. If engine state cannot be proven, set `RECOVERY_REQUIRED`, block delivery, and require operator review. Cancellation means request sent; mark cancelled only after engine reports terminal cancellation or a reviewed recovery proves it did not execute. A failed timeout must not automatically imply failed processing because work may have completed.

## 12. Quality review and exception handling

| Service | Automated deterministic checks | Human-review triggers | Evidence and release rule |
|---|---|---|---|
| Data processing | File/source counts, parser validation, schema/mapping status, declared transformations, duplicate classes, reconciliation totals/keys, row counts and output reopen/hash | Ambiguous mapping, conflict policy, missing/extra rows, critical-total delta, data-quality threshold breach, unrecognized units/currency | Preserve input hashes, mapping/config version, counts, reconciliation values and exception IDs. No unexplained conflict/delta can be hidden; final review signs defined controls. |
| DEX | File validation, signature, native parser, field type/date/financial arithmetic checks, line-item totals, confidence/scoring and batch summary | Missing/ambiguous/low-confidence critical fields, unknown layout, scanned/OCR uncertainty, amount/date/currency mismatch, duplicate conflict | Store per-field source page/evidence pointer, confidence/status, prior/corrected value hash, reviewer and revalidation report. DEX7 engine correction history is reusable but product release record is durable in app DB. `REVIEW_REQUIRED` is never included as approved invoice data. |
| RBI | Approved immutable metric definitions, Decimal calculations, currency guards, grain/fanout safety, independent reconciliation, period completeness, template compatibility, export validation | New metric semantics, reconciliation mismatch, late/missing source, mixed-currency/FX, unexpected join, restricted-PII output, unsupported template | Record source snapshot hashes, model/metric/template versions, run parameters, reconciliation results and reviewer. Unreconciled output blocked or explicitly labelled diagnostic; no report execution status automatically means approved. |

Every exception has a stable code, severity, source reference, owner, status, resolution, actor/time and evidence hash/reference. Customer clarification contains only necessary minimum data, not raw logs. Corrections never overwrite original source or previous output; a correction/rework creates a new execution/package lineage. Customer approval of scope and Workora quality release are distinct decisions.

## 13. Authenticated delivery

Use an authenticated streaming endpoint through the application backend for the pilot, not long-lived public URLs or signed URLs. Every GET rechecks session, active org membership, output release status, request/org relationship, retention state and `ArtifactRegistry`/`DeliveryService` result. The backend streams bytes without persisting an extra copy, sets safe content disposition and no-store/private cache controls, and records start/completion/abort, actor, org, artifact ID, byte count and outcome without raw values. Disable range requests initially unless separately validated; if enabled, every range must reauthorize and verify source integrity.

Before returning headers/bytes, resolve only the caller's org-bound artifact, require registry metadata not deleted, call `DeliveryService.ensure_completed_delivery` for its delivery/package (or equivalent completed-journal verification path) and verify manifest/file hashes. Inspection confirms `DeliveryService.ensure_completed_delivery` and `retrieve_artifact`/`retrieve_package` exist, but method signatures and exact combination must be validated in implementation; the existing `retrieve_artifact()` trusts registry retrieval through storage and `prepare_download()` exists in registry. Do not assume every retrieval method independently checks journal completion; add an adapter assertion or use the canonical completion verifier. Any missing record, tenant mismatch, corrupt journal, changed hash/inode, expired/revoked state or recovery-required result is opaque denial and operator escalation, never a fallback to raw path.

Use `DeliveryService.publish_prepared_package` for new publication. Product DB stores `PUBLICATION_PENDING` intent and idempotency/correlation reference before call; after call/recovery, recheck the completed journal and registry and then transition `AVAILABLE`. If DB state and engine state diverge after a crash, reconcile with both identifiers and exact hashes, under the one-root process/lifecycle constraints. Never mark complete because output directory exists. Publication and database update are separate recoverable writes, not a distributed transaction.

Existing contract applies: Linux/POSIX local root; one application process per root; hard-link same filesystem; Windows/network FS not certified. The API stack must not create multiple worker processes that open the same root. Download audit should be committed before sending bytes (or an explicit `ACCESS_STARTED` and final `ACCESS_COMPLETED/ABORTED` event pair); if audit persistence fails, fail closed for the pilot.

## 14. Persistence architecture decision

### 14.1 Current situation

No application persistence or API exists. Engine state is mixed: `LocalMetadataStore` writes JSON job/transition records; `TenantJobOwnershipStore` uses atomic JSON; `ArtifactRegistry` persists tenant-scoped artifact/package/audit JSON; delivery journals are per-tenant checksummed JSON; `PrivacyAuditLog` uses JSONL plus a checkpoint; DEX8 batch state is substantially in memory with checkpoint files, and DEX7 review store is an injected `ReviewStateStore` protocol with an in-memory implementation in current service defaults. RBI registries write atomic JSON snapshots. RBI12 DEF-RBI11-006 reports missing restart hydration, but current worktree source and test code include hydration/reload paths as described in §4.3; RBI12 is stale for this point. These are component-specific stores, not one atomic customer business store.

### 14.2 Decision: SQLite for product control plane, retain engine stores

**Proposed:** SQLite (stdlib `sqlite3`) for customer account/membership, request/quote/approval, upload metadata, operator case, job-execution index, audit event/outbox and deletion ledger. WAL mode; foreign keys `ON`; `synchronous=FULL` for approved business/audit transitions where supported; busy timeout; one writer process, short transactions, optimistic versions and idempotency unique keys. Do not store raw large file bytes in DB. Store keys/hashes to private tenant filesystem. Set file/directory permissions to owner-only and use a tested backup API/consistent snapshot, not copying an active WAL database naively.

**Why not extend JSON/JSONL as the source of truth:** approval, membership revocation, queue claims, idempotency and related state need atomic multi-record transitions and indexed org-scoped query. Current atomic single-file registry writes and in-process locks do not provide an application-level cross-entity transaction. P1.8’s one-process root guard reduces writers but not races between request threads unless every transition is an atomic DB transaction; JSON append/event patterns need custom lock/recovery rules and create more bespoke security code.

**Why not PostgreSQL now:** `WORKORA-TECH-001` proposes PostgreSQL for the eventual platform, but no hosted app/concurrency/multi-host requirement exists and the pilot must remain single-node. SQLite provides transactional constraints without service operations or dependencies. Reassess only from measured concurrent-write/availability demand; migration must preserve IDs, event history and tenant invariants. SQLite is not a rationale for multi-process access to the same engine root; keep one app process/one DB writer for the pilot.

**Deployment condition:** SQLite DB can live under a separate owner-only control-plane data directory on the same Linux/POSIX host. Engine root remains separately initialized by its sole process; the application process arrangement must be designed so no second process opens the engine root. A same-process backend is simplest. If the selected UI/backend stack requires a separate Node process, it must not touch engine root or bypass the single Python root owner; the local communication and failure model must be explicitly reviewed. This topology/framework choice is an implementation blocker, not silently assumed here.

### 14.3 Concurrency, migrations and recovery

- All state transition writes use `BEGIN IMMEDIATE` or a safe compare-and-swap update `WHERE version=?`; expect one affected row or return conflict. Composite org constraints and idempotency uniqueness enforced in DB. Keep transactions short; no scanner/engine/filesystem network work inside transaction.
- DB schema migrations are versioned and forward-only for pilot, with pre-migration consistent backup and restore rehearsal. No migration runs automatically at app startup without a single owner/maintenance gate. Migration commands are proposed, not present.
- Startup: take private root process lease if this process owns root; open DB; run integrity/schema check; verify registry/engine hydration statuses; scan pending promotions, runs and deliveries; reconcile journal through `DeliveryService`; mark ambiguous state `RECOVERY_REQUIRED`; then serve requests. Fail readiness if ownership, DB, privacy audit or critical registry is unhealthy.
- Backup must capture consistent SQLite state plus artifact, input, quarantine and engine metadata/journals in a coordinated manifest with file hashes. Existing `create_metadata_backup` can inform registry backup but is not sufficient for complete app restore. Use a maintenance/consistent snapshot and restore test; backup destination and encryption are business/ops decisions. No off-host or encryption claim until chosen/tested.

## 15. Retention, deletion, backup and recovery

### 15.1 Minimum pilot policy framework

Business owner must approve exact per-service retention values before any real file intake: time source (submission, delivery, closure), duration for quarantine/rejected inputs, active inputs, intermediates, outputs, metadata, audit, support copies and backups; extension/hold process; customer notice; who authorizes deletion. Do not invent “30 days” or imply that a value is legally sufficient. Each request pins policy/version and start event.

### 15.2 Deletion operation

1. Authenticate an org owner deletion request or assigned operator/legal hold decision. Create immutable deletion record with targets and policy version; verify no current execution, delivery publication or recovery journal is active.
2. Set request/data to `DELETE_PENDING`; block new job, download and promotion. Enumerate exact tenant-owned keys from DB and registry/journal; compare org/tenant ownership and hashes. No caller-supplied paths.
3. Remove quarantine, source, temp/intermediate and delivery bytes using safe no-follow and lifecycle-lock-aware operations. Reconcile `DeliveryService.run_cleanup` only for its scoped eligible artifacts; do not use broad recursive deletion on an unverified root. Mark registry metadata deleted only in coordinated, retryable order; keep journal/recovery evidence until delivery is complete and safe to retire.
4. Remove or expire application indexes and customer file references according to approved policy while preserving minimal non-sensitive audit tombstone. Do not erase audit event in a way that conceals the action; define permissible audit fields with legal/business owner.
5. Account for every backup snapshot containing target data. If backup cannot be rewritten, record `BACKUP_EXPIRY_PENDING`, expiry date and access restriction; customer-facing wording must not promise current backup purge. On restore, reapply deletion tombstones before access is enabled.
6. Verify absence by exact-key inventory and hash/index checks; record actor, timestamps, results per copy and failures; notify customer only after policy-defined completion. Any orphan, cross-tenant mismatch, corrupt journal or incomplete backup inventory fails closed and escalates.

### 15.3 Interactions and current gaps

- Do not delete a delivery journal during recovery. Resolve `PREPARING`…`COMPLETED` or `RECOVERY_REQUIRED` first; P1.8.2.11 journal state is authoritative for publication reconciliation.
- Cleanup serializes with publication/recovery through existing lifecycle locks in `DeliveryService`; product deletion must use compatible locking and tested entrypoints. Existing `run_cleanup` defaults `dry_run=True`; destructive invocation must be explicit, tenant-scoped, policy-driven and auditable.
- Existing engine cleanup covers selected registered artifacts/sources/temp execution state, not every product input/quarantine/support/backup copy. Do not claim complete customer deletion from an engine cleanup report.
- Existing backup/restore functions are named and implemented for metadata. They do not prove full customer artifact backup/restore. A product backup format, encryption, offsite location, rotation, restore point objective and restore time objective are all open operational decisions.
- Legal holds and retention conflicts require business/legal authority; system only records an authorized hold and blocks deletion. No compliance obligations are inferred.

## 16. Threat model

Threat class and mitigation evidence below distinguish current engine controls from required product controls. Tests in the last column are proposed acceptance tests; none were run for this document.

| Threat / scenario | Impact | Existing mitigation verified | Required new mitigation | Verification / residual risk |
|---|---|---|---|---|
| Cross-tenant access / IDOR by swapping request, file, job or artifact ID | Confidentiality/integrity loss | Tenant storage prefix/context, ownership stores, registry scope and P1.8 adversarial test history | Central session→membership→org query scoping on every endpoint; composite DB constraints; recheck download | Two-org adversarial matrix for GET/POST/list/upload/state/download; residual app auth bugs until tested |
| Client forges `TenantExecutionContext`, org or actor | Full tenant bypass | `require_verified_tenant_context` rejects missing/unverified contexts, but `verified_by_auth_layer` is a constructible boolean | Only trusted adapter constructs context after server-side authorization; never deserialize client context | Forged body/header tests; source review; constructor flag is not proof by itself |
| Account takeover/session theft | Customer data exposure | No current user authentication system verified | Reviewed auth library/provider; secure cookie, CSRF, rotation, revocation, MFA operators, reset controls | Cookie/session/recovery tests and security review; provider/account recovery dependency remains |
| Invitation replay/enumeration/abuse | Unauthorized membership | None in product layer | Token hash, single use/expiry/revoke, target verification, rate limit, generic responses | Replay, expiry, cross-org role and enumeration tests; email delivery service unresolved |
| Privilege escalation / member self-approval / operator broad bypass | Unauthorized scope/release/data access | DEX7 has role/permission concepts and IDOR checks for its internal review | Central role matrix, separate quote and QA capabilities, assignment-scoped staff, no generic admin bypass | Matrix tests and direct API calls; separation-of-duties still operationally dependent |
| Malicious upload / signature spoof / parser exploit | Host compromise or data exposure | Existing ingestion signature, path, archive/XML/formula controls and format validation | Quarantine, bounded parsing, local scanner before promotion, resource sandbox/least privilege | Malformed, polyglot and parser-failure integration tests; no scanner currently |
| Malware or scanner outage/timeout/invalid response | Malware reaches engine | None: security docs state no scanner | Fail-closed scanner contract, immutable hash binding, no clean-on-error, operator hold | Real local scanner tests including EICAR, outage, timeout, malformed output; residual zero-day risk |
| ZIP bomb/decompression and disk/CPU exhaustion | Host availability/data loss | Existing ZIP entry/actual expanded size/ratio defenses in core ingestion | Apply candidate caps at upload, archive and scanner layers; disk reservations, process time/memory limits | Boundary and concurrent resource tests; limits await benchmarks |
| Path traversal/symlink/TOCTOU | Escape tenant root or delete other data | Existing `resolve_safe_path`, no-follow cleanup, tenant storage guards and P1.8 tests | Quarantine/promote/download use descriptor-relative no-follow and exact generated keys; no client paths | Symlink replacement races and rooted promotion/delete adversarial tests; POSIX-specific |
| Concurrent state transition / quote approval race | Double jobs or processing under stale scope | Engine has locks/idempotency for selected operations; not product DB | SQLite transactional compare-and-swap/version and unique idempotency keys; approval snapshot immutable | Barrier tests: concurrent accept, submit, cancel, quote supersede; deployment one writer |
| Duplicate processing/replay | Double charge, overwritten outputs | Engine idempotency/checkpoints and delivery stable identity exist in selected paths | Product command idempotency plus immutable request/job/execution relation and exact input/config fingerprint | Replay tests across timeout/restart; service-specific idempotency limitations to verify |
| Forged or stale approval/scope manipulation | Unauthorized processing or wrong result | No product quote path exists | Server-owned quote hash/expiry, transactional acceptance and terms version; any edit supersedes prior approval | Tamper/stale/expired/revoked approval tests; business terms still require approval |
| Unauthorized operator access | Insider exposure | Engine tenant boundaries and DEX roles do not define product staff access | Case assignment, reason/audit, MFA, least privilege and no raw path access | Assignment bypass and audit completeness tests; small team has concentration risk |
| Artifact substitution / journal bypass | Wrong or partial customer deliverable | P1.8.2.11 DEX9 public route integrated with journal; hash and inode checks/recovery | Sole publisher adapter; verify complete journal and manifest on every release/download; reconcile app DB | Patch direct publish paths in tests, fault inject and alter bytes/metadata; known non-transactional window |
| Backup theft/leakage | Bulk customer data disclosure | Metadata backup validation/ownership controls exist | Separate protected backup destination, encryption/permissions and restore access policy; artifact+DB consistent backup | Backup access/restore adversarial test; backup encryption/location currently unknown |
| Deletion failure/restore resurrection | Data remains after promised expiry | Engine cleanup and metadata restore tooling exist | Versioned complete inventory, deletion tombstones reapplied after restore, per-copy verification and honest backup expiry status | Delete/restore/delete-race suite; cannot promise backup deletion before mechanism is tested |
| Audit tampering | Concealed action/weak evidence | PrivacyAuditLog chained hash and separate checkpoint detect some modifications locally | Durable application audit, restrict DB/admin access, backup and verify chains; external WORM not required pilot unless risk warrants | Mutation/truncation tests and restore; local privileged actor can potentially replace both data/checkpoint |
| External AI egress / silent fallback | Customer data transfer against policy | Privacy policy/gateway foundations exist; no live provider or customer mode flow | Private denies all lifecycle egress; Standard checks provider, purpose, data scope, consent and policy through shared gateway | Private retry/recovery zero-egress tests; revoked/invalid Standard consent denies before provider invocation |
| Restart during upload, processing, publication or deletion | Lost/double work or partial output | Engine checkpoints/recovery and delivery journal exist for selected paths | Durable app intents, startup reconciliation, no double start, `RECOVERY_REQUIRED` blocking, coordinated deletion | Kill/restart at every durable boundary; current tests cover only a subset of delivery windows |
| Cross-process/network filesystem semantics | Races, unsafe publication/locks | Process guard and delivery tested on local Linux/POSIX | Deploy one process/root and same-FS staging/publish; startup filesystem capability check | Deployment smoke tests only on supported host; network/Windows remain unverified and unsupported |

## 17. Proposed API and customer experience

All API contracts below are proposals. Use JSON over HTTPS at an implementation-selected same-origin backend; enforce CSRF for cookie sessions, strict content type/size, schema validation, safe errors and request correlation IDs. Tenant IDs and storage keys never appear as authority. Success responses are examples of field sets, not existing schemas. All mutating requests require `Idempotency-Key` (where retryable) and `If-Match`/version for state transitions. Error envelope: `{code, message, correlation_id, retryable}`; no stack/path/raw customer value.

### 17.1 Customer APIs

| Method/path | AuthN / AuthZ | Request → response | Validation, idempotency and audit |
|---|---|---|---|
| `POST /v1/invitations/accept` | No session; single-use token is capability; verify target address | `{invitation_token, display_name, credential_setup}` → `{account_id, membership_status, next_step}` | Keep token in bounded request body, never URL/query/referrer; token hash, target and expiry; one-time use; generic invalid response; audit invitation accepted/failed without raw token. Credential mechanism unresolved. |
| `POST /v1/sessions` | Public rate-limited | `{login, credential}` → `{account, active_orgs}` plus secure cookie | Generic invalid credentials; rate limit; rotate session; audit login result, no credential. |
| `DELETE /v1/sessions/current`; `GET /v1/me` | Active session | none / none → safe account + memberships | Revoke server session; audit logout; no user credential data. |
| `POST /v1/account/recovery` | Public rate-limited | `{login}` → generic `{accepted:true}` | Email/provider/manual recovery decision needed; hashed one-use token; no account enumeration; audit request. |
| `GET /v1/organisations/current` | Session + active membership in selected org | none → safe org profile and current user's role | Org resolved from server-side session context, never body/header; audit sensitive profile reads. |
| `POST /v1/organisations/current/invitations`; `DELETE /v1/organisations/current/memberships/{membership_id}` | Owner in current org | Invitation `{email, proposed_role}` → safe invitation state; revoke `{reason, expected_version}` → revoked membership | Owner-only and same-org scoped; active owner cannot remove final owner; token is not returned after initial delivery; audit. |
| `GET /v1/services` | Session + active membership | none → active service offer versions and safe caps | Only approved/published offers; no draft/internal price notes. Audit catalogue access optional aggregate. |
| `POST /v1/requests` | Session + org `can_submit` | `{service_code, offer_version_id, outcome, expected_inputs[], desired_timing}` → request summary/status | Offer active, fields bounded, org derived from selected authorized session context. Idempotency key; audit `REQUEST_SUBMITTED`. |
| `GET /v1/requests`; `GET /v1/requests/{request_id}` | Session + same-org membership; operator must be assigned | filters/page or none → safe request summary/detail/timeline | Query by `(request_id, org_id)`, never fetch globally then trust ID. Audit sensitive detail reads. |
| `POST /v1/requests/{id}/clarifications` | Same-org member; request waiting customer | `{clarification_id, response, attachments?}` → timeline item | Only current question; bounds/content scan for attachment; idempotency; audit response, not raw values in general logs. |
| `GET /v1/requests/{id}/quote` | Same-org quote approver/member | none → current quote version, amounts, assumptions, expiry and terms hash | Current org only; quote version immutable. Audit quote viewed where contractual policy requires. |
| `POST /v1/requests/{id}/quote-decision` | Same-org `can_approve_quotes` | `{quote_version_id, quote_hash, decision: ACCEPT|REJECT, terms_version}` → request state/version | Exact current hash, unexpired quote, active session/membership and terms; transaction CAS; idempotent key; audit actor and accepted hash. |
| `POST /v1/requests/{id}/uploads` | Same-org member; request permits intake | `{display_filename, declared_size, declared_media_type, declared_sha256?}` → `{upload_id, accepted_limit, expires_at}` | Server chooses storage key and limit; no tenant/path; idempotent intent. Pilot uses same-origin authenticated streaming rather than a bearer URL. |
| `PUT /v1/uploads/{upload_id}/content` | Upload capability + authenticated same-org session | raw stream or bounded chunks → received count/state | Stream/size/hash validation; no body buffering; repeat chunk idempotent only by offset/hash; audit upload started/completed/failed. Never accept an arbitrary destination key. |
| `POST /v1/uploads/{id}/complete`; `GET /v1/uploads/{id}`; `GET /v1/requests/{id}/files` | Same-org member; uploads/request owned | completion checksum optional → scan/validation status; GET returns safe state/metadata | Server computes hash; no promotion API for customer. Hidden malware detail becomes generic rejection. Audit all status and list reads if policy requires. |
| `GET /v1/requests/{id}/deliveries` | Same-org membership; released only | none → package names, version, available/expiry/status | No storage keys/journal internals. Audit list access. Hide pending/recovery artifacts. |
| `GET /v1/deliveries/{delivery_id}/artifacts/{artifact_id}/content` | Session + active same-org membership + release permission | none → streamed file + safe headers | Reauthorize every request; verify DB relationship, registry, completed journal and hash before stream; no-store; audit started/completed/abort; opaque denial for all mismatches. |

### 17.2 Minimum operator API surface

| Method/path | Authorization | Request/response and rules |
|---|---|---|
| `GET /v1/operator/cases` | Operator/reviewer session + assigned scope | Filters by own assigned queues/status; response includes safe summary only; audit sensitive case list. No `org_id=*` unrestricted default. |
| `GET /v1/operator/cases/{case_id}` | Assigned case + role | Returns request/scope, input security state and necessary evidence; internal notes separate from customer DTO. |
| `POST /v1/operator/cases/{case_id}/assignment` | Restricted operator lead/onboarding role, named assignee | `{assignee_id, reason, expected_version}`; same-org assignment validated; audit. No arbitrary org browse. |
| `POST /v1/operator/requests/{id}/clarifications` | Assigned operator | `{question_code, text, needed_fields}`; safe customer-visible content, version/CAS, audit. |
| `POST /v1/operator/requests/{id}/quotes` | Assigned operator with quote permission | `{base_quote_version?, scope, input_ids, deliverables, exclusions, price, currency, target_date, expiry, terms_version}` → immutable quote and hash; publish/send separately; audit. Validate no changed scope under accepted version. |
| `POST /v1/operator/jobs/{job_id}/start` | Assigned operator; request gates pass | `{expected_version, idempotency_key}` → job/execution IDs/state; server builds engine config and context. Audit start. |
| `POST /v1/operator/executions/{execution_id}/retry` / `cancel` | Assigned operator | `{reason, expected_version}` → attempt/cancel state; retry only eligible failure and same immutable snapshot; cancellation reconciled, never fabricated. |
| `POST /v1/operator/exceptions/{exception_id}/decision` | Operator or reviewer per severity | `{decision, reason, evidence_ref, expected_version}`; critical waivers require reviewer capability; audit. |
| `POST /v1/operator/reviews/{review_id}/decision` | Reviewer role, separation check | `{approve|return|reject, reason, evidence}`; append-only decision, exact execution/version, audit. |
| `POST /v1/operator/deliveries/{delivery_id}/publish` | Assigned operator; release approved | `{expected_version, idempotency_key}` → publication status and correlation ID; only `DeliveryService`, never direct registry/storage writes. |
| `POST /v1/operator/deletions` / `GET /v1/operator/deletions/{id}` | Restricted assigned operator; owner authorization/hold check | `{request_id, policy_version, reason}` creates intent; per-target result/status; no arbitrary path. Audit and two-person check for deletion exception/hold policy. |

Authentication, membership management and the framework/router are not implemented. API error/status details and credential choices remain implementation decisions; endpoint rows do not authorize any current interface.

### 17.3 Customer journey and statuses

Keep one simple page per request with outcome, next action, safe status and delivery. Customer statuses: `Submitted`, `We are reviewing scope`, `We need information`, `Quote ready`, `Waiting for your approval`, `Files being checked`, `Processing`, `Workora review`, `Delivery ready`, `Delivered`, `Completed`, `On hold`, `Declined`, `Cancelled`. Translate internal `SCANNER_UNAVAILABLE`, filesystem paths, classifier confidence, stack traces, internal assignment and recovery detail into safe explanations (“We could not safely accept this file; please contact Workora”). No generic dashboard or live job telemetry. Notifications link to authenticated session and contain no files or sensitive content.

## 18. Deployment and operational boundaries

| Concern | Required pilot contract | Status/evidence |
|---|---|---|
| OS/filesystem | Linux/POSIX local filesystem; actual pilot mount tested; no network filesystem, Windows or unverified bind-mount namespace alias | P1.8.2.11 and process guard evidence; deployment-specific preflight still required. |
| Root/process | One process per private engine root; threads supported; a second process fails closed. Keep DB/control-plane and engine ownership topology explicit. | `acquire_storage_root`; Linux/POSIX test evidence. API worker pool cannot initialize same root multiple times. |
| Publication | Staging and destination same filesystem with hard-link support; no direct publication bypass; recoverable sequence, not transaction. | `DeliveryService`, journal and P1.8.2.11. |
| Permissions/service identity | Dedicated OS service account, owner-only root and DB (`0700` directories/`0600` files where compatible), no developer shell or shared group access; umask and inherited permissions verified | Engine local storage sets permissions; process/service account setup is not configured. |
| Scanner | Local scanner process/service with controlled quarantine read access, health state, definition/version logging, bounded timeout and no network egress from file scan | Not implemented; required before pilot. |
| Network exposure | TLS terminated by reviewed local ingress/reverse proxy; app binds only intended interface; CSRF/rate limits and proxy body caps; no engine root mounted to public UI process | No ingress/app deployment exists. Reverse proxy/provider decision open. |
| Resources | Host memory/disk/time, upload, parser, scanner and processing caps set from benchmarks; reserve disk and alert; stop new intake when below threshold | Engine configured limits exist; product limits and operational monitoring are not set. |
| Backup | Consistent DB + engine metadata + all customer artifacts/quarantine/journals; access restricted, encryption and location approved; restore rehearsal | Metadata backup code exists; complete customer backup not verified. |
| Logs/alerts | Structured correlation IDs, redaction, health and recovery states; alert on scanner down, integrity mismatch, disk low, journal recovery and backup failure; no raw customer values | Engine logs/diagnostics exist; product monitoring and alert transport absent. |
| Operator support | Named accounts, MFA, assigned cases, audited access and incident escalation; no shared credentials | No app support access system exists. |

Prefer one application runtime that owns the engine root and serializes work. The product architecture document proposes Next.js and separately deployable Python workers; neither is implemented. Before coding, resolve the conflict between that proposal and the current process-per-root guard. A separate Next.js process must not independently open the same root as Python. A separate Python engine owner via local authenticated IPC may work but adds an operational boundary; a same-process application backend may need a new HTTP framework. Compare these in the first implementation design review, verify a single-root owner, and do not silently choose a multi-process shared-root topology. No Kubernetes/cloud move is justified.

## 19. Testing and acceptance strategy

All are proposed tests. No tests were executed for this documentation-only milestone. Use synthetic orgs/files and test-only scanner fakes; a real local scanner integration test is required before pilot. Keep distinct unit, DB integration, filesystem integration, adversarial, restart/recovery, service E2E and deployment smoke tests.

| Category | Objective and positive tests | Negative/adversarial tests | Invariant / acceptance evidence |
|---|---|---|---|
| A. Domain/lifecycle | Valid transitions, immutable quote versions, request/job/execution/attempt relationships | stale version, forbidden transition, duplicate key, mutation of accepted hash | Every state change emits actor/time/audit; DB constraints hold; no transition bypass |
| B. Authentication/session | Invite acceptance, login, rotation, logout and revocation | replay/expired token, brute-force, account enumeration, stale/revoked session, CSRF, cookie flags | Only valid active identity has session; no token/secret logs; recovery safely usable |
| C. Org membership/tenant isolation | Owner/member own-org CRUD, multi-org session selection, operator assignment | forged org/tenant header, inactive membership, cross-org list and state action | Every object query is `(id, org)` scoped; engine context comes from server membership |
| D. IDOR/privilege | Role matrix per endpoint; artifact download and quote decision | swap every identifier; member self-review; operator unassigned read; direct POST bypass | Opaque denial, zero side effect; audit records denial safely |
| E. Invitation/recovery | Single-use invite, role and address match, controlled reset | replay, expired, revoked, wrong address, privilege change token reuse, email failure | No membership until verified; account recovery not enumeration; delivery channel operational |
| F. Upload adversarial | Bounded CSV/XLSX/PDF accepted to quarantine with expected hash | oversize, excessive count, fake MIME, signature mismatch, malformed/encrypted, traversal, NUL/control filename, symlink, ZIP bomb/nested archive, interrupted stream, disk full, duplicate race | No client path used; no processable key before all gates; bounded resource use; safe error |
| G. Scanner fail-closed | Real scanner clean test file and approved harmless infected fixture | scanner down, timeout, crash, invalid schema/version, hash mismatch, unsupported, infected | Only exact clean hash can pass; zero engine calls for all other outcomes; production cannot select fake scanner |
| H. Quarantine/promotion | Atomic no-overwrite promotion after scan+format+scope gates; restart at intent | process before acceptance; promotion destination race; parent symlink swap; DB commit failure | Promotion exactly once or recovery-required; hash unchanged; retry idempotent |
| I. Processing integration | One contract case per service with accepted quote, tenant context and immutable config | wrong tenant/input hash/config, repeated POST, engine timeout after success, unsupported data, external egress attempt | Existing engine used without duplicate algorithm; provenance exact; mode-specific AI policy enforced; execution status not release |
| J. Human review/exceptions | DEX field correction/revalidation; data reconciliation; RBI KPI signoff | unresolved critical exception release, customer changes reviewer state, reviewer conflict, corrected value loses lineage | Review decision is durable and versioned; no unreviewed/blocked data exported as approved |
| K. Delivery journal/recovery | Complete publication/download and idempotent recovery | fault/kill after every journal state and DB boundary; corrupt journal; tampered bytes/inode; direct publisher patched to fail | No incomplete package exposed; only journaled route; tenant/hash identity holds; ambiguous state blocks |
| L. Retention/deletion | Eligible deletion of synthetic request across all live copies and metadata | active execution/recovery; symlink; foreign key; failed unlink; held request; retry; stale download; backup contains file | No broad deletion; complete target accounting; residual backup clearly pending; restore reapplies tombstone |
| M. Backup/restore | Snapshot DB + files + registry/journal; restore to isolated root and verify hashes | corrupt archive, wrong tenant, partial archive, DB/WAL mismatch, symlink entries, restore during activity | Restored request/output consistent; no cross-tenant restore; backup validation and permissions pass |
| N. Restart/reconciliation | Restart with queued/running/scan/promotion/publication intents | kill each boundary; duplicate start; stale lock; registry hydration failure | Ready only after consistent state; no false complete/cancel; unresolved state held |
| O. Customer E2E | Invite → submit → quote → accept → upload/scan → process/review → delivery | reject/expire quote, scanner down, invalid file, clarification, cancel, membership revoke before download | Customer only sees own safe states; exact gates enforced end-to-end |
| P. Operator workflow | Assigned queue, quote, escalation, QA and delivery | unassigned read, operator scope mutation, self-approval, unauthorized delete | least privilege and audit; no admin bypass; required reviewer can approve independently |
| Q. Audit integrity | Verify lifecycle events, actor/org/correlation and privacy redaction | modify/delete/reorder/truncate events, audit storage unavailable, raw values/secrets in logs | critical writes fail closed if audit cannot persist; chain tamper detectable; evidence states local-boundary limit |

Additional gates: per-service benchmark on declared host; legal/terms review; scanner deployment drill; restore/delete tabletop; role/account recovery review; static security/dependency review for selected application stack. Test pass claims require command, commit/file baseline, environment and outputs recorded later; none is asserted here.

## 20. Historical implementation phasing (superseded by dated amendment 1)

The sequence below is a proposed breakdown of P1.9.1 implementation and its pilot gates. Files named are likely targets, not current files to change. No implementation was done.

| Proposed milestone | Scope / likely modules | Dependencies | Required tests/review | Acceptance and exclusions |
|---|---|---|---|---|
| **P1.9.1-A — Product contracts and persistence foundation** | Finalize three offer versions, status/ID rules, SQLite schema/migrations/constraints, audit/outbox, process topology decision. New `application/domain`, `application/persistence`, `application/audit` modules (names proposed). | Business scope, pricing and retention owner; decide runtime/backend relative to root guard. | Schema constraint and lifecycle unit/integration tests; concurrency races; backup design review; privacy threat model. | Request, job, execution distinct; atomic CAS; no source engine edits yet. No public app exposure. |
| **P1.9.1-B — Identity, invitations and membership** | New auth/session/membership services and HTTP middleware; secure cookies/CSRF; recovery delivery selection. | A; auth library/provider and email/manual invite decision. | Session, invitation replay, recovery, role matrix, multi-org and IDOR tests; auth security review. | Invite-only accounts; trusted server tenant resolver; no broad admin. No customer file intake until acceptance. |
| **P1.9.1-C — Request, offer, quote and approval** | Customer/ops request APIs and minimal views, quote versioning, terms acknowledgment, audit events, case queue core. | A/B; approved offer/legal wording. | Exact-hash approval, expiry/supersede, idempotency, scope-change, forbidden transition tests. | Cannot create a job until quote and terms are accepted. No processing engine call. |
| **P1.9.1-D — Quarantine and upload security boundary** | `UploadService`, storage vault adapter, upload state and cleanup; exact-key metadata and no-overwrite promotion plumbing. Integrate existing safe path/signature/archive validators where API supports. | A-C; filesystem topology, approved bounds, storage layout and owner. | Streaming/resource, malformed format, traversal/symlink/TOCTOU, partial upload, disk-full, duplicate/race and restart tests. | Files remain unprocessable after upload; promotion is intent/hash/reconcile; no actual scanner fake. |
| **P1.9.1-E — Local scanner integration** | Production scanner adapter/config/health state, local process invocation, result schema and outage handling. No provider chosen here. | D; scanner provision and operations owner. | Real scanner clean/infected fixture, timeout/down/malformed/version/hash tests; test-double isolation/security review. | Fail closed; scanner availability and signature version evidenced; this milestone is mandatory before any real customer file. |
| **P1.9.1-F — Operator case and engine adapter** | Case queue, assignment, controlled start/retry/cancel, `EngineAdapter` for each existing engine, context propagation and provenance. | A-E; exact engine function signatures/workflow selected; service offer. | Service integration E2E, tenant tests, idempotency/restart/failure/cancel, out-of-resource and no external egress tests. | All gates before start; immutable engine config/input hashes; no engine rewrite or multi-process shared root. |
| **P1.9.1-G — Quality review and release** | Service QA checklist, product review/exception records, DEX7 evidence link, operator/reviewer separation and final release state. | F; benchmark/quality rules and reviewer roles. | Exception/review/second-review, corrections, mismatch block, customer clarification and audit tests. | Execution success does not release; no unresolved critical issue in package. |
| **P1.9.1-H — Journaled delivery and customer download** | Product delivery intent/reconciliation adapter, authenticated streaming route, access audit and safe customer status. Reuse `DeliveryService` and registry. | G; publication topology and authenticated session. | P1.8 journal fault/recovery regression + app DB crash boundaries, tamper, cross-tenant and stream revocation tests. | Only completed/verified journal output is available; direct publication tests fail; one process/root contract maintained. |
| **P1.9.1-I — Retention, backup, recovery and pilot acceptance** | Approved policy pin, deletion ledger/worker, complete DB+artifact backup/restore, restart reconciliation, monitoring/runbook and bounded benchmarks. | A-H; business retention/hold, backup location/encryption and supported host decisions. | Category L/M/N and all E2E suite, real scanner drill, service workload benchmark, operator/incident/restore tabletop. | No real-data pilot until each Phase A gate below passes. No public launch or unattended recurring promise. |

### Execution environments

1. **Internal synthetic prototype:** can use synthetic files and test scanner fakes; no real customer data; authenticate test identities; never treat results as customer acceptance. It can validate app structure and state machine before scanner operational readiness.
2. **Controlled pilot with real customer data:** only after A-I gates, local scanner, terms/retention approval, account/auth controls, artifact+metadata backup/restore, storage topology and benchmark caps are approved and proven on actual host. Invite only a small explicitly authorized customer set; operator oversight for every job and release; no DEX scan/OCR claim without its separate corpus/runtime gate.
3. **Public launch:** a separate approval after pilot evidence, sustained operational review, broader account abuse/security/backup testing, appropriate independent security and legal/privacy review, cost/support capability and published service limits. Public launch is not the result of completing P1.9.1 alone.

## 21. Pilot acceptance gates

All are blocking before the first real customer file or customer outcome commitment:

1. Three approved service offer versions, with supported inputs, exclusions, output/QA checklist, quote boundary and benchmarked caps. Decide whether DEX is digital/native-PDF only or held pending OCR; no ambiguous middle ground.
2. One verified Linux/POSIX host, actual filesystem and hard-link preflight; one process owns each private root; operational service account and permissions proven; no network FS/Windows claim.
3. Authenticated invite-only customers, verified target address/account recovery method, active organization membership, owner/member/operator/reviewer roles, MFA for staff and tested IDOR denial on all route types.
4. Customer terms/processing acknowledgement and exact quote acceptance are persisted before job creation; current membership/approval and offer hashes rechecked at job start.
5. Real local malware scanner installed/configured and tested; scanner clean/infected/down/timeout/invalid-result behavior proves fail-closed; no real-file use of test double; scanner version/signatures observed and outage owner assigned.
6. File intake limits established with actual benchmark; quarantine and hash-bound promotion tested; adversarial upload/parser/archive/disk exhaustion tests pass; only clean+valid+approved inputs reach engines.
7. Per-service engine adapter, tenant context/ownership and provenance tested end-to-end. Private mode has no external AI egress; Standard external AI is blocked until all v1.1 governance, authorisation and provider gates pass. DEX accuracy scope is supported by held-out labelled evidence before any accuracy or scanned-file promise.
8. QA/exception/review path and signed release decision tested; all data conflicts, DEX uncertain fields and RBI reconciliation failures remain visible and block or require documented disposition.
9. Journaled delivery, customer-scoped authenticated stream, download audit, restart reconciliation and corruption/tamper tests pass; no pending/recovery-required artifact is downloadable.
10. Approved retention schedule (including quarantine, source, intermediate, output, audit and backup) and legal-hold/extension process exists. Deletion test accounts for every live and backup copy; wording accurately describes backup expiry if immediate purge is unsupported.
11. Consistent DB + engine metadata + artifact backup and restore are tested on isolated root; backup permissions and encryption/location decisions approved; restoration does not resurrect deleted files to customer access.
12. Operational monitoring/runbooks, scanner outage, disk pressure, delivery recovery, incident contact and support access process assigned; customer-safe error/status communications reviewed.
13. Business/legal owner approves actual pilot terms, privacy notices, permitted data classes/jurisdictions and any processor/subprocessor disclosure. This is not a regulatory certification.

## 22. Public-launch blockers

- Controlled pilot outcomes and unit economics reviewed; service bounds and turnaround are evidence-based and match actual website/quote text.
- Customer lifecycle, account recovery, organization management, support and notifications are reliable; operator and reviewer capacity and incident response are proven.
- Public scale/concurrency and soak tests on the actual deployment topology; restore, deletion and security review completed; critical findings resolved.
- DEX public scope has representative labelled test corpus and documented layout/language/field thresholds. RBI templates promised are blueprint-defined and independently tested. Data service supports its advertised transformations and volumes.
- Current RBI source and test code include registry restart hydration, but RBI12 predates those changes and its published acceptance result does not verify them. Run the current restart/recovery tests and validate deployment before recurring/unattended reports; no automatic recurring promise based only on JSON hydration code.
- Backup/restore, retention/delete, monitoring, supply-chain and security review, customer agreement and jurisdictional privacy decisions are operationally approved.
- Any multi-process/multi-host/network storage topology requires a fresh, explicitly verified deployment contract and cannot be inherited from current POSIX single-root evidence.

## 23. Open decisions requiring business/owner approval

| Decision | Needed by | Why / options to resolve |
|---|---|---|
| Authoritative product document | A | `Workora - Product Idea.txt` and `WORKORA-OPS-001` are reported as duplicate/ambiguous by prior RBI reports; identify source of truth and sign service offer scope. |
| DEX pilot boundary | A and E | Native/digital PDF only after exact native parser benchmark vs defer all DEX customer work until local OCR/corpus gate; do not promise scan OCR now. |
| Pricing, quote validity, currency and change policy | A/C | Operator quote format, tax/legal language, turnaround and rework rules; no rates supplied here. |
| Customer identity/auth stack | B | Local reviewed auth library vs identity provider; password/passkey/MFA requirements, session expiry, account recovery. No provider configured. |
| Invitation and notification delivery | B | Email vendor/subprocessor and content minimization, or supervised manual invitation/notification during pilot. No email integration exists. |
| Application runtime vs process guard | A | Same-process backend owning root vs separate API and Python root-owning service over reviewed local IPC. The proposed Next.js architecture cannot share root through multiple workers. |
| SQLite vs future PostgreSQL | A | Recommendation is single-process SQLite WAL for pilot. Confirm filesystem, backup, concurrency and failure-injection evidence; define migration path and conditions for later PostgreSQL. |
| Scanner vendor/runtime and update method | E | Choose local scanner, definition/update process, owner, scanner access, host resource budget and incident response. No scanner implementation currently. |
| Upload and service caps | D/F/I | Establish bytes, count, rows/pages, execution/memory/time/concurrency using actual host and synthetic/authorized datasets. Do not invent caps. |
| Retention, deletion and hold | I | Approve duration/start event per data class/service, backups, customer notice, legal hold authority and retained audit minimum. Engineering cannot decide this. |
| Backup location, encryption and recovery targets | A/I | Approve local/off-host destination, encryption/key handling, backup schedule, RPO/RTO, restore owner and backup expiry behavior. |
| Data classes and permitted customer sectors | A | Which personal/financial/restricted data types are accepted; required contractual safeguards/jurisdictions and external processor notices. |
| Reviewer separation | G | Define when second review is required (financial, critical DEX fields, customer report) and who is eligible. |
| Incident handling and staff access | I | Name accountable operator/security contact, escalation, customer notice timing, access revocation and breach response process. |

## 24. Risks and residual limitations

1. **Application is absent.** This is not a small wrapper: identity, customer authorization, domain persistence, upload gates and delivery access are net-new product capabilities. Pilot date depends on completing and validating them.
2. **Worktree includes substantial uncommitted changes.** Current files under `workora-engine` and privacy reports include uncommitted implementation/test evidence. This document intentionally relies on the current worktree and does not imply those changes are committed or independently re-run. Implementation should capture a stable reviewed baseline before changing code.
3. **Topology is unresolved.** A separate Node app and Python engine can accidentally violate one process per root. No current web entrypoint proves a safe topology. Resolve before implementation and deployment.
4. **Local filesystem boundary.** POSIX/hard-link assumptions and process-level lock are environment-specific; same-UID administrator or host compromise is outside file permission isolation. Backups can widen exposure.
5. **Scanner not present.** Until actual scanner tests and operations exist, no real customer upload is allowed. Scanner absence is a hard pilot blocker, not a warning that can be waived in code.
6. **Authentication, email and recovery unknown.** An invite-only workflow still needs secure account recovery and delivery. A home-built credential/session implementation introduces takeover risk.
7. **File upload is a high-risk new boundary.** Existing ingestion validators operate within engine entrypoints; the public multipart/chunk path, quarantine and promotion race resistance are unverified.
8. **No atomic transaction across SQLite and filesystem/delivery journal.** Use explicit intent states/reconciliation and fail closed. Recovery code needs kill-process testing around each boundary.
9. **Existing engine durability is mixed.** JSON registries, in-memory DEX state, newer RBI hydration code whose current tests were not run in this milestone, and metadata-only backup constrain restart promises. P1.9.1 must not present engine completion as product completion.
10. **Deletion and backups are not complete product operations.** No policy, backup rewrite/expiry or artifact-plus-DB restore proof. Customer promise must match verified exact deletion semantics.
11. **Local audit chain is not nonrepudiation.** A privileged operator may be able to change both local log/checkpoint. An external/WORM anchor is a future risk decision, not claimed now.
12. **Service quality evidence is synthetic/limited.** DEX real invoice quality and OCR, large data limits, and expanded RBI report templates require separate evidence. No percentage/SLA may be invented.
13. **Legal/contractual status unknown.** Jurisdictions, data categories, privacy notice, data processing terms and subprocessor disclosure require qualified owner review; no regulatory compliance claim is made.

## 25. Final architecture recommendation

Build a single-host, invite-only application slice around, not inside, the processing engines. Use a transactional application store (recommended SQLite WAL after actual host validation) for identity/membership, request/quote/approval, upload state, case, job/execution index, audit and deletion lifecycle. Keep customer bytes in private local tenant storage with generated keys and existing safety primitives. Have one trusted application boundary resolve account/membership to an organization and construct `TenantExecutionContext`; clients never control tenant, actor, engine config or storage key.

For every file: quarantine → server hash and format/resource validation → real local scanner returning clean for the same bytes → customer-approved current quote/terms → safe no-overwrite promotion → immutable job/execution provenance. For every result: deterministic checks → explicit exceptions/human QA → release approval → `DeliveryService` journal publication → completed-journal/hash verification → authenticated same-org streaming with audit. A missing scanner, invalid state, database/file discrepancy, corrupt journal or unknown recovery state blocks processing or download.

Retain Linux/POSIX local storage, one process per private root and same-filesystem hard links. Resolve application-runtime ownership before implementation. Do not add live external AI integration before the v1.1 shared-governance milestone, or cloud storage, message broker, Redis, Kubernetes or multi-host coordination. Standard-mode AI remains optional; Private remains external-AI-free. Do not enable unattended recurring reports. These recommendations preserve accepted P1.8 protections while adding only the customer/business state and controlled service flow that the current engine lacks.

P1.9.1 can be approved for implementation only after the business decisions in §23 that block the relevant phase are made. Real customer data is prohibited until all §21 gates pass. Public launch remains a separate decision under §22.

## 26. Independent review and sanitized completion record

### 26.1 Review performed

- Re-read this specification for consistency of states, actor boundaries and file/engine/delivery gates.
- Checked the current source structure and named classes/functions for tenant context, tenant ownership, isolated storage, process guard, artifact registry, delivery journal/service, backup, privacy audit, consent/policy, DEX review and batch, data processing and RBI services.
- Checked P1.9 assessment and engine, privacy, security and E11/DEX11/RBI12 documentation. Historical privacy reports were treated chronologically; latest P1.8.2.11 boundary governs current delivery claims.
- Confirmed no current app/API/auth/customer request/quote application module or scanner under `workora-engine/src`; engine persistence components are documented separately and all application endpoints/auth/scanner designs are marked proposed.
- Confirmed references to SQLite, roles, routes, state machines, app entities, runtime topology, new tests and scanner integration are proposals, not claims of implementation.
- No full application tests were run because this milestone changes documentation only. No source, test, configuration, persistence data or dependencies were changed.

### 26.2 Repository state at task start and completion

At task start: root `/workspaces/Workora`; branch `main`; `git status` showed 73 tracked modified files, a large number of untracked docs/source/tests/fixtures, no staged changes and no existing file at this specification path. `git diff --stat` showed 73 tracked files with 4,794 insertions and 751 deletions. Existing uncommitted work was not overwritten, staged, stashed, reset, cleaned or otherwise altered by this task.

At completion, the only intended repository change from this milestone is this new specification document. Existing dirty files remain untouched. No commit or push was made. (Status is not a clean worktree because of the pre-existing changes recorded above.)

---

# Amendment 1 — Product Contract Alignment to P1.9.1.1 v1.1

**Date:** 2026-12-28
**Authority:** WORKORA-P1.9.1.1-001 — Architecture Decision Records & Implementation Contracts, version 1.1, Amendment 1.
**Status:** Product contract aligned; implementation and provider selection remain unapproved/unimplemented.

## 1. Supersession and preserved baseline

The original specification selected a pilot-wide `PRIVATE_NO_EXTERNAL_AI` policy and excluded external AI/OCR transfer, provider adapters and a customer mode flow (§§1–2, 4, 6, 11, 16, 19–21, 25). The owner’s P1.9.1.1 v1.1 direction supersedes that single-mode policy: Standard Processing is the default preference, while Private Processing strictly prohibits external AI for the complete job lifecycle. The change reflects the outcome-first service model and owner’s direction to use AI when it genuinely improves delivery, while preserving a mode that cannot use external AI.

The earlier statements remain historical evidence of the prior decision, not current authorization. The scope exclusions, privacy statements, egress tests, API/mode expectations, acceptance gates, risk treatment and final recommendation are superseded only where they say all pilot work must avoid external AI. All readiness findings and non-AI gates remain. Do not describe the new mode, shared governance, customer flow or any provider integration as implemented. P1.9.1.1 v1.1, especially §§A3–A9, is the authoritative current architecture and roadmap reference.

## 2. Current customer contract

> Workora uses the best available combination of technology and human expertise to deliver the customer's required outcome accurately, quickly and reliably.

Workora is an outcome-first managed business-services company. The customer states the result needed; Workora agrees scope and acceptance, chooses suitable approved deterministic, OCR, AI and/or human methods, validates the result, handles uncertainty and delivers the completed outcome. Accuracy, speed and reliability are service objectives; no universal accuracy, turnaround or capacity promise is supported.

| Mode | Customer promise | Processing rule |
|---|---|---|
| Standard Processing | Default preference. Workora selects appropriate approved methods; deterministic tools, OCR, governed AI and human expertise may be used. AI is not mandatory. | Selecting Standard alone is not authorisation for an external AI transfer. Require applicable explicit customer/org authorisation, provider allowlisting, approved purpose/data scope, clear disclosure and shared governance before every eligible provider path. |
| Private Processing | No external AI processing of customer data at any point, including retries, recovery, secondary processing and exceptions. Local deterministic methods and human expertise remain available. | Enforce at backend and egress boundary; no silent mode switch or cloud OCR. This does not promise no subprocessors or on-device-only processing. Disclose hosting, storage, malware scanning and other services separately. |

The request/quote/approval, exact input manifest, immutable execution fingerprint, tenant context, QA release and completed DeliveryService journal remain mandatory in both modes. A mode change requires explicit versioned approval; an outage or denial cannot trigger a silent provider or mode change.

## 3. Aligned service capability contracts

Existing §§4.1–4.3 continue to define inputs, responsibilities, bounds, exceptions, deliverables, acceptance, rework and retention. This amendment clarifies optional governed AI capabilities and does not change readiness claims:

- **Data Processing & Consolidation:** deterministic ingestion, standardisation, cleansing, deduplication, conflict detection, reconciliation and validation remain authoritative. Standard may use AI suggestions for unfamiliar schema/column interpretation, transformation candidates, exception explanation or conflict options. No silent source edits, uncertain mapping approval or override of approved reconciliation; customer approval is required for consequential/ambiguous rules.
- **PDF & Invoice Extraction:** deterministic PDF extraction, supported OCR/layout parsing, field and line-item processing, arithmetic and tax/total validation remain authoritative. Standard may use AI to suggest unfamiliar layout or field interpretation. AI output is unverified until source/format checks pass. Uncertain and financially consequential fields receive the offer’s human review. No invented values, altered totals, payment approval, guaranteed accuracy or arbitrary-layout claim. Existing native-PDF/OCR/labelled-corpus gates remain.
- **Reports & Business Intelligence:** deterministic KPI definitions/calculations, reconciliation and displayed figures remain authoritative and traceable to validated source data. Standard may use AI for dashboard/layout suggestions, summaries, KPI explanations, anomaly candidates, evidence-linked interpretation/recommendations and questions over approved datasets. Present possible causes as hypotheses unless evidence establishes them; recommendations do not execute business decisions. Existing T3/T8, template, restart and capacity restrictions remain.

Private mode may use local OCR only when installed, supported and within the accepted offer. External OCR is an external processing path and must meet Standard authorisation/disclosure/gateway requirements; it is prohibited in Private mode.

## 4. Shared governance, review and readiness

Every external AI request uses the single shared execution boundary described in P1.9.1.1 v1.1 §A4 and the existing `PrivacyPolicyEngine`, `ConsentStore`, `AiDataGateway` and privacy audit foundations. Provider allowlist is empty until approved. No service adapter may invoke a provider directly or give it arbitrary URL, filesystem, database, tenant, secret or administrative access. Customer content is untrusted input; model output is an untrusted suggestion until schema, source, domain and reconciliation checks pass. Record minimized provenance; never place raw customer prompts or secrets in logs.

Automated validation, Workora human review, customer approval and final delivery approval remain separate controls. Review is targeted at ambiguous mappings, reconciliation conflicts, uncertain invoice values, unverified recommendations and consequential output. Ordinary deterministic checks do not need redundant manual approval when they establish correctness. External AI latency, cost, accuracy and provider reliability must be measured; no marketing guarantee is inferred.

All original non-AI readiness gaps remain: customer authentication and membership; secure upload/quarantine; local malware scanner and fail-closed tests; operator workflow; service-specific labelled/benchmark evidence; retention and deletion; consistent full backup/restore; tenant isolation and authenticated download; QA and journal recovery. Engine synthetic evidence is not product readiness. The existing ClamAV preference, conditional SQLite WAL, OIDC direction, Linux/POSIX single-process root, tenant isolation and journal authority are unchanged.

## 5. Roadmap authority

The former §20 P1.9.1-A through I phasing is historical planning context, not the current sequence. Follow P1.9.1.1 v1.1 §A9:

1. P1.9.2 Business Domain & Persistence Foundation.
2. P1.9.3 Identity, Invitations & Organisation Membership.
3. P1.9.4 Requests, Offers, Scope & Approval.
4. P1.9.5 Secure Upload, Quarantine & Local Scan.
5. P1.9.6 First Deterministic Service Slice (bounded DPC).
6. P1.9.7 Pilot Operations, Retention & Recovery Gate.
7. P1.9.8 Shared AI Governance Foundation, only if approved AI use cases justify it.
8. P1.9.9 Incremental Service AI Assistance, one evaluated capability at a time.
9. P1.9.10 Remaining Service Coverage & Authenticated Delivery Hardening.
10. P1.9.11 Controlled Pilot Acceptance.

Do not build all customer-facing platform or AI features before the minimum workflow. No real customer files before the scanner and complete security/recovery/retention gates. The deterministic DPC slice precedes external AI; AI is not a prerequisite for first usable service.

## 6. Alignment check and unresolved contradictions

The consolidated consistency matrix is in the dated P1.9 Amendment 1. The remaining direct document conflict is that the earlier P1.9 and P1.9.1 language remains visible as historical text and may still be copied out of context. P1.9.1.1 v1.1 is the current authority, but the old text and the P1.9.1.1 v1.1 amendment explicitly require a later controlled reconciliation of customer-facing terms/notices before any Standard external processing. No mode-selection API or customer disclosure has been implemented. There is no selected provider, approved data category list, legal basis, AI evaluation threshold or provider retention/training/deletion contract.

### Amendment record

Only this existing P1.9.1 product specification is amended. Its original design and readiness evidence are preserved. No engine source, tests, configuration, dependencies, credentials or runtime data were changed. No tests were run. No commit or push occurred. At amendment start, Git status on `main` was 73 tracked modified files, 152 untracked files and no staged changes; the existing work remains preserved.
