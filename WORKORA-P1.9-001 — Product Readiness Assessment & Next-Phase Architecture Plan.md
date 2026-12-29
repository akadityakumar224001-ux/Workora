# WORKORA-P1.9-001 — Product Readiness Assessment & Next-Phase Architecture Plan

**Milestone:** P1.9
**Type:** Research, audit and planning only
**Date:** 2026-12-28
**Disposition:** Engines are at different readiness levels; Workora as a customer-facing managed-services product is not yet pilot-ready. This assessment does not claim production readiness or regulatory compliance.

## 1. Executive summary

Workora’s shared engine and three service engines contain substantial deterministic processing, validation, recovery and delivery functionality. Data Processing & Consolidation and Reporting & BI have useful end-to-end synthetic evidence. PDF & Invoice Extraction has broad synthetic workflow coverage, but its own acceptance report explicitly classifies it as development-ready: live OCR and real labelled invoice accuracy evidence are absent.

The principal product gap is above the engines. The repository is a Python processing engine and CLI, not the customer-facing modular monolith described in the product and technical specifications. There is no customer authentication, organisation account management, request and quote workflow, customer upload portal, operator case workspace, customer approval, notification or restricted customer delivery/download application. Engine tenant context and artifact ownership help protect engine operations; they do not provide a customer identity and authorization system.

**Readiness by service:**

| Initial service | Engine assessment | Customer service assessment |
|---|---|---|
| Data Processing & Consolidation | Core flows verified on stated synthetic workloads; full-pipeline scale and real-world workload bounds are incomplete. | Not ready for customer intake until the managed request, scan, review, acceptance and delivery process exists. |
| PDF & Invoice Extraction | Development-ready synthetic pipeline; OCR runtime and labelled real-layout quality evidence are missing. | Not ready for scanned invoice work. A bounded digital/native-PDF slice could be considered after OCR-free scope, corpus, review and delivery gates are established. |
| Reports & Business Intelligence | RBI-12 reports a controlled single-node, operator-supervised pilot for T3/T8 within its stated workload limits. | Engine pilot verdict does not establish customer-facing product readiness. Offer only a specifically bounded, manually reviewed report service after platform and operating gates. |

**Recommended next implementation milestone:** P1.9.1, *Controlled Pilot Service Contract & Secure Request-to-Delivery Slice*. It should lock one bounded offer per launch service, establish workload/quality gates and build the smallest authenticated customer and operator workflow that can accept, quote, process, review and securely deliver a request. It must not start with a broad portal, AI integration or distributed infrastructure. The first implementation slice is deterministic DPC; later Standard-mode AI is optional and follows the foundations in P1.9.1.1 v1.1.

## 2. Current architecture overview

The current repository contains `workora-engine`, a modular Python package with shared ingestion, processing, validation, delivery, privacy, storage and operations packages; service packages for data processing, DEX, RBI and ISM; and a CLI. The service engines produce and validate artifacts through shared storage and delivery components. The supported P1.8 delivery deployment boundary is Linux/POSIX local storage, one application process per private storage root, multiple threads, and same-filesystem hard-link support. Windows and network filesystem behavior remain unverified. Publication and metadata registration are recoverable sequences, not a transaction.

No frontend or HTTP application, customer auth module, request/quote module, or customer-facing API was found under `workora-engine/src`. The actual source tree has `cli`, `core`, `delivery`, `ingestion`, `operations`, `privacy`, `processing`, `schema`, `services`, `storage` and `validation`. The product architecture specification proposes a modular monolith with a customer application, internal operations application, application backend, PostgreSQL and private file storage; those platform components are still proposed architecture, not present implementation. Preserve the modular monolith direction and keep Python engines behind an application/service boundary.

```mermaid
flowchart LR
  C[Customer] --> W[Small authenticated customer workspace]
  W --> A[Modular monolith: identity, requests, quotes, approvals, delivery]
  O[Workora operator] --> A
  A --> R[(Relational request and audit state)]
  A --> F[Private file intake and deliverables]
  A --> E[Python engine adapter]
  E --> D[Data processing]
  E --> X[PDF and invoice extraction]
  E --> B[Reports and BI]
  A --> N[Customer notifications: status only]
```

For the first pilot, use one supported host and operator-controlled execution. No separate broker, cache, cluster, service mesh or cloud object store is justified by current evidence. Use a relational store for durable customer, request, quote and lifecycle records when implementing the application; align the choice with `WORKORA-TECH-001` rather than putting binary customer files in database rows. Keep files in private storage and execute engines through a narrow adapter with explicit tenant, job and service configuration.

## 3. Three-service capability matrix

Classification means capability demonstrated by current code and tests/docs. “Verified” is scoped to the cited test/workload; it is not a general performance or commercial guarantee. `NOT APPLICABLE` means a capability is not intrinsic to that service engine.

### 3.1 Data Processing & Consolidation

| Capability | Classification | Evidence and limit |
|---|---|---|
| Multi-file CSV/XLSX ingestion and validation | IMPLEMENTED AND VERIFIED | `src/workora_engine/ingestion/{service.py,detector.py,readers/csv_reader.py,readers/excel_reader.py}`; `tests/integration/test_consolidation_engine.py`, `test_doc_ingestion_dex1.py`, `test_e6_delivery_and_cli.py`. E11 acceptance records end-to-end scenarios. |
| Schema/format standardisation and mapping | IMPLEMENTED AND VERIFIED | `services/data_processing/{standardisation.py,consolidation.py,config.py}`; `tests/integration/test_consolidation_engine.py`, `tests/unit/test_column_mapping.py`. Mapping depends on explicit configuration/review for ambiguous inputs. |
| Cleaning, transformation and quality checks | IMPLEMENTED AND VERIFIED | Shared `processing/data_processing_pipeline.py`, `validation/`, `services/data_processing/rules.py`; integration and E11 acceptance tests. |
| Duplicate detection, conflict handling, reconciliation | IMPLEMENTED AND VERIFIED | `services/data_processing/{deduplication.py,reconciliation.py,consolidation.py}`; `tests/integration/test_consolidation_engine.py`. Rules and match semantics remain service-specific decisions to sign off. |
| Exception reporting and output validation | IMPLEMENTED AND VERIFIED | `services/data_processing/{models.py,writers.py,e6_delivery.py}` and shared E7/E9; `tests/integration/test_e6_delivery_and_cli.py`, `test_delivery_e9.py`. |
| Repeatability, package delivery and crash recovery | IMPLEMENTED AND VERIFIED, within boundary | Shared `delivery/{service.py,journal.py,registry.py}` and P1.8.2.11; `tests/integration/test_privacy_p1_8_2_11.py`, `test_delivery_e9.py`. P1.8.2.11 defines Linux/POSIX and same-filesystem constraints. |
| Large full-pipeline dataset capacity | IMPLEMENTED BUT INSUFFICIENTLY VERIFIED | E11 records streaming E3 at 1M rows, E4 profiling, 100k exact dedup and a full E5–E9 benchmark at 5k; it explicitly does not establish a 1M-row full pipeline. Set service limits from representative benchmarks. |
| Public customer submission, job tracking and delivery access | NOT IMPLEMENTED | No application/UI/API found; current interface is engine/CLI. |

### 3.2 PDF & Invoice Extraction

| Capability | Classification | Evidence and limit |
|---|---|---|
| Bulk PDF/image ingestion, classification, segmentation | IMPLEMENTED AND VERIFIED on synthetic inputs | DEX `ingestion.py`, `classifier.py`, `dex4_pipeline.py`, `dex8_orchestrator.py`; `tests/integration/test_doc_ingestion_dex1.py`, `test_dex4_pipeline_and_segmentation.py`, `test_dex8_batch_orchestration.py`; DEX11 E2E scenarios A–F. |
| Native PDF extraction and OCR integration | PARTIALLY IMPLEMENTED | Native parser and OCR interfaces/adapters exist (`pdf_native.py`, `stdlib_pdf_parser.py`, `ocr_{interfaces,adapters,pipeline}.py`). DEX11 says live OCR binaries and language data were absent; tests used synthetic PDFs/mock adapters. OCR scan quality, layout and language support are not yet established. |
| Vendor/header and line-item extraction | IMPLEMENTED BUT INSUFFICIENTLY VERIFIED | `dex5_{header_extractors,line_items,parsing,pipeline}.py`; `tests/integration/test_dex5_extraction_pipeline.py`; DEX11 synthetic scenarios. No labelled real-world vendor corpus or accuracy result is claimed. |
| Field/financial validation, confidence and review flags | IMPLEMENTED AND VERIFIED on test cases | `dex6_{integrity_and_scoring,pipeline,rules_fields,rules_financial}.py`, `dex7_{service,corrections,security_and_audit}.py`; `test_dex6_validation_pipeline.py`, `test_dex7_review_workflow.py`, DEX11 scenarios B/D. |
| Human correction/revalidation audit | IMPLEMENTED AND VERIFIED in engine | DEX7 service and audit module; DEX11 scenario D. An operator-facing product work queue is NOT IMPLEMENTED. |
| Batch retry/checkpoint/resume and output packaging | IMPLEMENTED AND VERIFIED within stated synthetic suite | `dex8_orchestrator.py`, `dex8_checkpoints.py`, `dex9_packager.py`; `test_dex8_batch_orchestration.py`, `test_dex9_packaging_and_delivery.py`, DEX11 scenarios E/F, and P1.8.2.11 integration tests. DEX7/DEX8 in-memory registries and persistence limitations are noted in DEX11. |
| Real-world extraction quality and supported scanned-file scope | IMPLEMENTED BUT INSUFFICIENTLY VERIFIED | DEX11 §3: no labelled real corpus and no live OCR language test. Do not quote accuracy or accept arbitrary scan/layout scope. |
| Customer upload, review, approval and restricted download | NOT IMPLEMENTED | Engine review and package records do not provide customer-facing intake or access. |

### 3.3 Reports & Business Intelligence

| Capability | Classification | Evidence and limit |
|---|---|---|
| CSV/XLSX ingestion, profiling and preparation | IMPLEMENTED AND VERIFIED | `services/reporting/{ingestion.py,readers.py,profiling_service.py,preparation.py}`; `tests/integration/test_rbi_profiling_and_prep.py`, `tests/unit/test_rbi_ingestion.py`, `test_rbi_profiling.py`; RBI12 E2E scenario 1. |
| Models, metric registry, KPI calculation | IMPLEMENTED AND VERIFIED for covered definitions | `model_registry.py`, `modelling_service.py`, `metric_registry.py`, `calc_service.py`, formula modules; `tests/integration/test_rbi_metric_registry.py`, `test_rbi_calculation_service.py`; RBI12 scenarios 1/2. Exact Decimal and mixed-currency rejection/explicit FX are verified. |
| Independent reconciliation, quality gates and exceptions | IMPLEMENTED AND VERIFIED for covered cases | `reconciliation_{checks,matching,exceptions,service}.py`; `tests/integration/test_rbi_reconciliation_service.py`, `test_rbi11_hardening_and_recovery.py`; RBI12 scenario 3. |
| Report templates, rendering and output validation | PARTIALLY IMPLEMENTED | `template_catalogue.py`, `template_compatibility.py`, `report_{service,renderers,pdf,validation}.py`. RBI12 says 2 of 8 templates are blueprint-defined (T3/T8), 6 catalogue-only; functional output has styling/typography limits. |
| Dashboard generation | IMPLEMENTED AND VERIFIED as data/spec packages | `dashboard_{catalogue,service,specs,registry}.py`; RBI12 scenario 1. Vendor-neutral dashboard specs and packages exist; no interactive BI UI/SDK is included. |
| Refresh/recurring scheduling and backup | IMPLEMENTED BUT INSUFFICIENTLY VERIFIED for unattended restart | `recurring_{schedule,refresh,service}.py`, `operations/backup.py`; RBI12 scenario 4 verifies schedule/retry/back-up path. RBI12 DEF-RBI11-006 records disk snapshots but no automatic registry hydration after restart. |
| Large multi-table workloads | IMPLEMENTED BUT INSUFFICIENTLY VERIFIED beyond tested scope | RBI12 reports 10k combined pipeline benchmark and 1M-row memory pressure (RBI-6 1.35 GB; RBI-5 306 MB). No broad high-volume SLA; constrain and measure real offer workload. |
| Customer-facing report configuration, interactive dashboard and access | NOT IMPLEMENTED | Engine outputs and dashboard specs are not a customer workspace or BI product. |

## 4. Evidence and source references

Primary engineering and product references reviewed:

| Reference | What it establishes |
|---|---|
| `Workora/WORKORA-ENGINE-001 - Core Engine Architecture & Reliability Specification`, §§3, 6–24 | Shared engine architecture, job lifecycle, ingestion, recovery, delivery and workload-specific readiness definition. |
| `Workora/WORKORA-TECH-001 - Technical Architecture & System Design.txt`, §§1–3, 5–8, 11–12 | Intended three-service scope and proposed modular-monolith customer, operator, request, quote and file architecture. It is a proposal, not evidence those application modules exist. |
| `Workora/Workora - Product Idea.txt`, §§1–5, 7–21, 23–24 | Positioning, initial service scope, roles, request-to-quote-to-delivery journey and target functional/security requirements. |
| `Workora/WORKORA-OPS-001 - Internal Operating Model & Service Delivery.txt` | Existing operating model input; verify/resolve with Product Idea before freezing customer-facing wording, as the engine reports have noted duplicate/ambiguous source-doc identity. |
| `workora-engine/docs/implementation/E11_PRODUCTION_READINESS_ASSESSMENT.md` | E11 classification: not ready for unattended real customer workloads; internal alpha/staging only within documented limits; exact performance and security caveats. |
| `workora-engine/docs/services/document-extraction/DEX11_ACCEPTANCE_AND_READINESS_REPORT.md` | DEX development-ready classification, synthetic E2E scope, missing live OCR and labelled corpus, benchmark and known defects. |
| `workora-engine/docs/services/document-extraction/DEX8_BENCHMARKS_TEST_CATALOGUE_AND_DEX9_CONTRACT.md` | Synthetic benchmark scope and explicit no-SLA caveat. |
| `workora-engine/docs/services/reporting-bi/RBI12_ACCEPTANCE_AND_READINESS_REPORT.md` and `WORKORA-RBI-RISK-REGISTER-001.md` | RBI controlled single-node operator pilot verdict, benchmark, template/restart/memory constraints and risks. |
| `WORKORA-PRIVACY-001.md` | Platform privacy principles and proposed scope. Its original “not implemented” rows predate later work; use current code and P1.8.2.11 as evidence for current state. |
| `WORKORA-PRIVACY-011.md`, especially §§1492–1610, 1610–1679, 1686–1754, 1754–end | Full P1.8.2.7–P1.8.2.11 evolution and accepted deployment contract. Latest P1.8.2.11 explicitly accepts DEX9 integration within Linux/POSIX local-root/same-filesystem conditions and says publication/metadata are recoverable sequences, not transactions. |

Relevant source/test groups are listed in each capability row. The test tree contains unit, integration and E2E suites; this assessment relies on the cited reports and source presence and does not re-run or modify the existing test suite.

## 5. Customer delivery readiness assessment

| Customer lifecycle step | Current state | Product gap / pilot need |
|---|---|---|
| Define request and service outcome | Product Idea specifies a form/journey; engine has service configuration concepts. | Establish three clear, narrow offer definitions, required inputs, exclusions, output examples, price/estimate method, turnaround target and acceptance criteria. No request product exists. |
| Customer authority and ownership | Engine APIs accept customer/tenant context in service-specific paths. | Verify who may submit for an organisation and record customer authorization, permitted purpose, data categories and contact. No identity or organisation membership system exists. |
| File collection and validation | Engine ingestion validates formats, content and limits; DEX includes batch ingestion. | Authenticated upload, quarantine/scan, upload completion, tenant binding, size/count policy and customer-visible failure state are absent. Engine validation is not a malware scanner. |
| Job creation and assignment | E1/E8/DEX/RBI execution objects and CLI exist. | Product request/quote IDs, cross-service routing, durable customer lifecycle, operator queue and explicit service-to-engine mapping are absent. |
| Processing and exception handling | Engines have deterministic execution, retries, validation and service-specific exception states. DEX7 includes review/correction primitives. | No operator workbench or routine for triaging exceptions, requesting clarification and approving manual changes. RBI restart hydration is an open documented issue. |
| Quote and approval | Product spec describes quote versioning and customer approval. | Not implemented. Pilot requires operator-authored quote/scope and recorded customer approval before execution. |
| Output validation and delivery | Engine validates artifacts; shared delivery journal, registry and recovery exist under P1.8.2.11 boundary. | Define service QA checklist and package contents; authenticate customer result access and prevent cross-tenant retrieval. Engine delivery registry is not a customer portal. |
| Retention, deletion and backups | Local permission/path controls and metadata backup/restore tooling exist. | There is no complete customer retention/deletion workflow covering inputs, outputs, temp files, backups and audit evidence. Establish retention durations, deletion owner, backup expiry and restore/delete drills before accepting sensitive data. |
| Failure, retry, recovery and audit | Shared engine recovery/journal and structured/redacted logs exist; DEX and RBI have additional documented recovery. | Application-level state transitions, customer-safe failure communication, support history and complete request/quote/delivery audit are absent. Do not expose diagnostic logs. |

Internal engine APIs/CLI are operator tools, not substitutes for customer authorization, safe file intake, a quote and approval record, or controlled customer delivery.

## 6. Privacy and deployment readiness

### Current controls with documented evidence

- **Processing modes and current AI status:** P1.9.1.1 v1.1 supersedes this assessment’s original pilot-wide no-external-AI direction. Standard Processing is the default preference; external AI remains unimplemented and requires separate applicable authorisation, approved provider, purpose/data scope, disclosure and shared governance. Private Processing prohibits external AI throughout execution, retry, recovery and exception handling. The existing privacy policy, consent, gateway, audit and redaction components are foundations; they are not a customer mode workflow or live-provider implementation.
- **Tenant/storage ownership:** tenant-scoped storage and metadata enforcement, verified isolated backend/context, process ownership guard and DEX9 journal integration are implemented with adversarial coverage documented in P1.8.2.11. These protect engine storage operations; they do not authenticate a person or define organisation membership in a product application.
- **Delivery journal:** DEX9 is on the authoritative journal path, including idempotency and recovery. The accepted guarantee is bounded to Linux/POSIX local root and same-filesystem hard links. Multiple file publication and metadata registration are recoverable sequences, not transactions.
- **Input and output controls:** security docs/tests cover path traversal, symlink and archive/XML handling, signatures, spreadsheet formula sanitization, file permissions, artifact hashes and package verification. DEX supports validated batch and package flows. These controls do not imply malware detection.
- **Audit and redaction:** structured logs, redaction helpers, DEX7 audit chain and privacy audit components exist. Customer-facing authorization/deletion events and complete product lifecycle audit are not present as a product workflow.
- **Backup/recovery:** engine metadata backup and restore utilities/runbooks exist, and RBI12 exercised a metadata backup round trip. E11 says raw-artifact backup was not implemented in its assessed baseline; product-level input/output retention and off-host backup/restore have not been established. Treat artifact recovery as a concrete product gate and verify current implementation against the intended pilot storage layout.
- **Scanning and dependency assurance:** E11 lists malware scanner and `defusedxml`/`pip-audit` gaps; security docs explicitly say no malware scanner yet. P1.8.2.11’s Bandit results are 0 High, 0 Medium and 14 Low against the stated baseline; that is static-analysis evidence, not a vulnerability audit or certification.

### Deployment and governance boundary

Retain Linux/POSIX local storage, one application process per private root, multiple threads, same-filesystem hard-link support, and no claim for Windows/network filesystems. Keep one host and operator oversight for the first pilot. Do not add multi-process sharing for a root or reinterpret recoverable publication as an atomic transaction.

Open operational decisions include host hardening and access ownership, local encryption-at-rest decision, secure key/secrets handling for the application, scan/quarantine operation, backup location and encryption, restore responsibility, incident response, retention schedule, deletion evidence, customer support access approval and availability expectations. “Private Processing” means no external AI transfer throughout the job; it does not mean no subprocessors or on-device-only processing. Standard Processing can involve disclosed and authorised external AI. Neither mode removes separate hosting, storage, scanning or other processor disclosures. Legal/contractual terms, jurisdiction, subprocessor disclosures, lawful basis and any regulatory obligations require qualified business/legal review and are not established by this engineering evidence. No compliance or production certification is claimed.

## 7. Operational gaps

1. **Product workflow and identity:** customer/org identity, authorization, request/quote/approval, secure uploads, status and download.
2. **Defined service offers:** one repeatable bounded offer per initial service, with input/output contract, manual review, scope/change handling, fees, delivery target and explicit exclusions.
3. **Pilot runbook:** daily operator queue, acceptance/rejection, clarification, manual review, release approval, failure recovery, customer communication and escalation.
4. **Real customer file gate:** a local malware scan/quarantine path before engine ingestion; operator handling for scan failure and unsupported/encrypted files.
5. **Data lifecycle:** retention and deletion procedure spanning working files, outputs, backups and support copies; customer/tenant access review and auditable completion.
6. **Evidence-based limits:** per-offer file size/count/rows/documents, concurrency, turnaround and memory bounds; DEX field-level extraction thresholds and review policy.
7. **Application state and recovery:** durable workflow state and restart/reconciliation; explicit recovery of files and metadata together. RBI registry hydration is a documented medium issue before unattended restart.
8. **Operator/customer observability:** safe customer status and failure codes; internal correlation and diagnostic access with least privilege. No raw customer values in notifications/logs.
9. **Commercial operations:** price estimate/approval, effort/cost tracking, correction and change-order rules, support coverage and customer acceptance record.

## 8. Minimum viable customer-facing architecture

Use a modular monolith as proposed in `WORKORA-TECH-001`. The first slice needs only:

| Component | Classification | Initial form |
|---|---|---|
| Customer and organisation records, authentication, authorization | REQUIRED FOR INITIAL PILOT | Invite-only customer accounts; an organisation boundary on every request, file and deliverable; MFA/admin recovery approach decided before exposure. |
| Request intake and service selection | REQUIRED FOR INITIAL PILOT | Short guided form for three offers; purpose/authority confirmation, expected output and target date; operator can clarify or decline. |
| Secure file intake | REQUIRED FOR INITIAL PILOT | Private upload with allowlist, bounds, quarantine and local malware scan; associate only after scan and validation; no public object URLs. |
| Request/job lifecycle | REQUIRED FOR INITIAL PILOT | Durable states, idempotent submit/start, tenant-bound engine execution reference, operator-visible queue and customer-safe status. |
| Quote and customer approval | REQUIRED FOR INITIAL PILOT | Operator creates versioned scope/price/timing; customer accepts or declines; execution blocked until acceptance. |
| Human review and release | REQUIRED FOR INITIAL PILOT | Operator review of exceptions and output checklist; second-person review only when risk/volume warrants; record release decision. |
| Output delivery and download | REQUIRED FOR INITIAL PILOT | Authenticated, tenant-authorized delivery access; package integrity rechecked; expiry/retention and download audit. |
| Retention/deletion and operational support access | REQUIRED FOR INITIAL PILOT | Policy-backed deletion execution and evidence; audited, time-bounded operator access; backup lifecycle decision. |
| Notifications | REQUIRED BEFORE PUBLIC LAUNCH | Pilot can use manually sent status notifications from approved templates; never include files or sensitive values. Public launch needs reliable status/quote/delivery notifications. |
| Usage/cost reporting | REQUIRED BEFORE PUBLIC LAUNCH | Capture operator time, processing resources and direct service cost for sustainable pricing. Manual ledger is acceptable during pilot. |
| Self-service onboarding, broad template catalogue, real-time dashboards | LATER ENHANCEMENT | Add only when repeated customer demand and support capacity justify it. |
| Workflow Automation service, generic workflow builder, marketplace | NOT REQUIRED | Business Workflow Automation remains deferred and narrowly scoped to a later phase. |
| Microservices, Kubernetes, Redis, message broker, multi-host scheduler | NOT REQUIRED | No demonstrated requirement; revisit only with measured bottlenecks or uptime/concurrency needs. |

**Database choice:** customer and workflow state need durable relational constraints and audit relations. `WORKORA-TECH-001` already proposes PostgreSQL. Confirm a managed or self-hosted option against single-host/POSIX deployment and backup requirements before implementation; do not introduce a database into the engine merely to solve a product-layer need. Do not use JSON files as the product system of record. **Files:** keep in the private local storage boundary initially; storage provider changes need a separate verified deployment review.

## 9. Data-processing operating model

1. Invite and verify a customer contact and organisation; record authorized purpose and agreed service scope. Confirm the customer may submit the data.
2. Customer submits through authenticated upload. Files enter a private quarantine location, are bounded and malware scanned locally, then format/signature/structure validated. Rejected uploads are not passed to engines.
3. Operator checks request completeness, supported scope and service limits. Customer receives a versioned quote and terms; no job executes before recorded acceptance.
4. Create a tenant-scoped job with immutable service/config/version and input hashes. Run the approved method under the supported deployment boundary using the immutable request mode and policy snapshot. Standard may use external AI only after the shared governance and authorisation gates; Private must never call external AI. Use explicit review states for uncertain results.
5. Operator resolves or escalates exceptions, performs service-specific QA and records release approval. Invalid or uncertain outputs are not marked complete.
6. Publish through the shared delivery protocol; verify manifest, hashes and package. Customer downloads only through authenticated tenant-scoped access. Support staff access is approved and logged.
7. Apply a documented retention period to source, intermediate, output and support material; execute deletion and backup expiry with verifiable results. Retain only minimal audit metadata that policy allows.

For a small operation, one operator can handle review, support and recovery initially, with a second reviewer for financial outputs, materially uncertain extraction or high-impact report changes. Keep manual case tracking only as a temporary internal aid; durable request and customer authorization state must live in the platform before customer self-service is opened.

## 10. Benchmarking requirements

No values below are proposed results. Establish acceptance thresholds from a declared pilot host and representative synthetic or appropriately authorized, de-identified data before commercial promises. Preserve dataset generator/version, hardware, configuration and raw benchmark summaries.

| Benchmark | Measure and method | Dataset requirements | Pass/fail criteria to establish | Current evidence sufficiency |
|---|---|---|---|---|
| File intake limits and safety | Max bytes/file, files/request, archive expansion, validation/scanning time; test boundary and malformed files. | Synthetic CSV/XLSX/PDF/images, malformed archives, oversized and adversarial cases; no customer data needed. | Fixed per-offer limits; reject safely before engine execution; bounded disk/time; scanner clean/blocked/error outcomes unambiguous. | Partial: engine validation limits exist; no integrated malware scan or product upload path. |
| Data row scale, wall time and memory | Full E1–E9 service path, peak RSS and elapsed time across increasing rows/files and transformations; include XLSX and CSV. | Deterministic generated schemas, duplicates/conflicts, wide rows, varied string lengths and realistic skew. | Set supported row/file envelope and host memory/time ceiling per offer; no silent truncation or false completion. | Insufficient for full large run; E11 full path at 5k, selected component benchmarks at larger sizes. |
| Data correctness/reconciliation | Exact expected output counts, values, duplicate classes, conflict resolution and reconciliation deltas; independent oracle. | Golden datasets with known mappings, nulls, formats, duplicate/conflicting records and totals. | Exact counts and monetary values where declared; all unresolved conflicts visible; zero silent row loss; documented tolerances only where justified. | Good covered scenarios, incomplete for offer-specific transformations and larger/dirty data. |
| DEX extraction quality | Field-level precision/recall and exact-match for vendor/date/invoice number/currency/net/tax/total and line items; review rate; stratify by native/scanned layout, quality and language. | Authorized labelled multi-vendor corpus with ground truth; separate development and held-out evaluation; no provider upload. | Business-approved per-field floor and review threshold set before run; no overall score hides critical-field misses; unsupported scans rejected/reviewed. | Insufficient: DEX11 says no real labelled corpus, live OCR or live language test. |
| DEX throughput/recovery | Documents/minute, memory, retry, checkpoint/resume, duplicate prevention and package integrity under interruption. | Synthetic native/scanned batches sized to offer; controlled fault injection and process restart. | Fit pilot batch cap/time budget; no duplicate publication; recovered package validates; all failed/review docs reported. | Partial: synthetic DEX8/DEX9 throughput and one process-termination test; OCR-inclusive and longer soak remain unmeasured. |
| RBI calculation/report correctness | Independent KPI oracle, currency/rounding, join fan-out, period gaps, template output validation and repeatability. | Golden single/multi-table datasets with exact expected metrics, currencies, missing periods, duplicate keys and late inputs. | Exact declared financial arithmetic; forbidden joins/currency states blocked; report totals reconcile; stable rerun for fixed input/config. | Strong for selected T3/T8 E2E; remaining templates are catalogue-only and workload coverage is limited. |
| Concurrency and isolation | Simultaneous uploads/jobs, per-tenant visibility, lock contention, resource use and process/root guard. | Synthetic two+ tenant datasets, simultaneous duplicate and cross-tenant attempts. | Pilot concurrency fixed to a tested bound; zero cross-tenant access; clean rejection beyond bound; maintain one process/root. | Tenant adversarial tests are strong in engine; product auth and end-to-end upload/download path absent. |
| Delivery integrity and recovery | Kill/restart at journal transitions, verify hashes, records, idempotency, recovery evidence and deletion of incomplete work. | Synthetic artifacts and deterministic fault injection on supported same-filesystem Linux/POSIX deployment. | Every state is completed, safely recoverable or blocked for operator action; no overwritten destination; no false completion. | Strong but bounded: P1.8.2.11 covers one actual subprocess termination and simulated other failure paths; not every metadata/fsync crash window. |
| Backup, restore, retention/deletion | Restore metadata and artifacts together; verify hashes, access boundaries, expiry and deletion outcomes. | Synthetic tenant fixtures including source/intermediate/deliverable/backups. | Restore yields a consistent case/artifact set; deletion covers defined live/backup copies and records outcome; restore and delete roles tested. | Insufficient: engine metadata backup evidence exists; full customer artifact lifecycle and deletion workflow are not demonstrated. |
| Service effort and unit economics | Operator minutes by stage, retries, review rate, storage and compute per accepted request. | Simulated cases and first authorized pilot records with consent and minimization. | Price/quote method covers measured labor and direct costs with an agreed margin and exception allowance. | Not established; track manually in pilot. |

## 11. Prioritised development roadmap

Complexity estimates describe milestone scope, not duration. Test requirements are future milestone deliverables; no tests are added in this planning milestone.

### Phase A — Required before a controlled pilot

| Milestone | Objective and business reason | Technical scope / dependencies | Acceptance criteria and tests required | Security considerations | Complexity | Blocks pilot? | Blocks public launch? |
|---|---|---|---|---|---|---|---|
| **P1.9.1 — Controlled Pilot Service Contract & Request-to-Delivery Slice** | Convert engine capability into a small repeatable managed offer while establishing a real customer path. It was the recommended next milestone in the original P1.9 assessment; the current sequence is P1.9.1.1 v1.1 §A9. | Define one bounded offer for each initial service, with inputs, outputs, exclusions, review, quote, service caps and acceptance. Build modular-monolith customer/org/auth, request/quote/approval, operator queue, upload/quarantine with a selected local scanner, engine adapter, status and authenticated delivery. Keep one host and current local storage boundary. Dependencies: offer and host decisions; no new distributed infrastructure. | End-to-end tests for invited customer -> authorized request/upload -> clean scan/validation -> operator quote -> accepted job -> correct tenant-bound engine -> review/release -> authorized download; negative tests for declined quote, invalid files, infected/scanner-unavailable cases, cross-tenant IDOR, duplicate submit, restart and failure states. Contract review signs each offer and customer-safe statuses. | Standard Processing is the default preference; external AI is not part of the first deterministic slice and is permitted only after v1.1 governance gates; Private Processing prohibits external AI throughout; scan before processing; least-privilege operator support; tenant checks at every read/write; no public file links; secret handling; record authorization and audit actions; define retention before intake. | HIGH | YES | YES |
| **P1.9.2 — Pilot Evidence, Runbooks & Data Lifecycle Gate** | Prevent a technically successful demo from becoming an unbounded or unrecoverable service. | Establish bounded file policies, operational monitoring, retention/deletion, artifact-plus-metadata backup/restore, RBI restart hydration or disable recurring unattended work, service QA checklists and pilot benchmark harnesses. Depends on P1.9.1 storage/layout decisions and approved offer limits. | Test clean/infected/scanner-unavailable cases; backup/restore complete synthetic request including files; deletion/expiry including documented backup policy; recovery at key delivery states; per-offer row/file/doc caps and measured host ceiling; DEX labelled authorized corpus gate for any scanned invoice claim; operator tabletop runbook. | Scanner is a real customer-data prerequisite per E11/security docs. Keep scan local; verify backups and access; do not assert compliance. | HIGH | YES | YES |
| **P1.9.3 — Controlled Pilot Acceptance** | Run a bounded, invite-only pilot to validate actual outcomes and founder workload before public launch. | Operator-assisted pilot with small customer count, only approved offers/caps, manual quote and status communication where needed, weekly review of quality, exceptions, effort and incidents. No new broad platform features. Depends on P1.9.1/1.9.2 gates and appropriate customer terms. | Predefined stop/continue gates met: no unresolved tenant exposure or data-loss issue; all jobs auditable and deliverables verified; workload within published pilot bounds; customer acceptance and correction path exercised; recovery and deletion drill passed; measured unit economics and service quality reviewed. | Authorized customer data only; legal/contract terms and notices established by owner; incident contact and deletion schedule active; human release for uncertain/financial work. | MEDIUM | YES | YES |

### Phase B — Required before public launch

| Milestone | Objective and business reason | Technical scope / dependencies | Acceptance criteria and tests required | Security considerations | Complexity | Blocks pilot? | Blocks public launch? |
|---|---|---|---|---|---|---|---|
| **P1.10 — Public Service Operations & Customer Workspace** | Make request, quote, status and deliverable access dependable for a wider customer base. | Harden account recovery and organisation membership; customer request history, clarifications, quote revisions, approval, notification templates, delivery expiry, support/admin tools, request state reconciliation and operational metrics. Operationalize only T3/T8 reporting templates initially; finalize only proven offers. Depends on pilot findings. | Authorization matrix and IDOR tests across all routes/files; full lifecycle E2E; notification privacy; restart/reconciliation; backup restore and deletion tests; load/capacity test at public offer bounds; service QA golden tests. | Strong session/account protections, support access audit, rate/abuse limits, incident and vulnerability response, backup isolation, privacy disclosures and reviewed contractual terms. | HIGH | NO | YES |
| **P1.11 — Public Reliability, Security & Commercial Gate** | Verify sustainable service delivery and defined operating commitments before opening access broadly. | Soak and resource tests, dependency/supply-chain review, external security review sized to exposure, incident/restore exercises, support coverage, pricing/cost and SLA language, service-level dashboards only for actionable operator needs. Reassess need for off-host backups/hosting services and document subprocessors. | Public workload envelopes demonstrated; restore/recovery and security findings closed or accepted by owner; support and incident drills pass; measured completion/quality/effort support stated terms; no engine or environment claim beyond evidence. | Legal/contractual and privacy review; security assessment; explicit third-party processing disclosure; no compliance claim absent audit/certification. | HIGH | NO | YES |

### Phase C — Future enhancements

| Candidate | Entry condition and guardrail | Complexity | Blocks pilot? | Blocks public launch? |
|---|---|---|---|---|
| More DEX layouts/languages, larger scan support and richer OCR | Authorized labelled corpus shows demand and thresholds; keep deterministic validation/human review and separately approve any provider/AI transfer. | MEDIUM/HIGH | NO | Only if promised in an offer |
| Additional RBI templates, interactive BI vendor integration | Customer demand, signed metric definitions and licensing/access decision; start from proven T3/T8. | MEDIUM/HIGH | NO | Only if promised in an offer |
| Recurring unattended jobs and multi-worker/multi-host execution | Measured throughput or uptime needs exceed one-host bounds; first fix durable restart hydration, state and storage semantics. | HIGH | NO | No, while offers remain operator-assisted |
| AI-Assisted Processing | Explicit customer/org/task consent and separate policy/security/data-transfer review; never silently enabled. | HIGH | NO | NO |
| Business Workflow Automation | Explicit later-phase product decision with narrow, outcome-defined scope. | HIGH | NO | NO |
| Kubernetes, brokers, distributed cache, generic automation builder | Only after evidence of a bottleneck or business requirement that a simpler modular-monolith design cannot meet. | HIGH | NO | NO |

## 12. Controlled pilot readiness criteria

All must be true before real customer data is accepted:

1. One documented and approved service offer per launch service, each with input/output contract, supported formats, numeric limits, exclusions, price/quote process, turnaround expectation and acceptance criteria.
2. Invite-only customer authentication and organisation authorization; tenant checks cover request metadata, uploads, job status, operator actions and deliverables.
3. Customer authority/purpose and quote acceptance recorded before work; operator can clarify, reject unsupported work and stop a request.
4. Private upload quarantine and local malware scanning before engine ingestion, plus validated file bounds and safe handling for rejected/scanner-unavailable cases.
5. A supported Linux/POSIX local execution path; one process per root and same-filesystem hard links; immutable processing mode and no hidden fallback. Private forbids external AI; Standard external AI is allowed only through approved shared governance.
6. Explicit human review and release rules; DEX claims limited by labelled-corpus evidence and OCR readiness. No accuracy percentage without held-out ground truth.
7. Tenant-authorized delivery with package/hash verification, documented access expiry and no public links.
8. Tested recovery and backup of both application metadata and customer artifacts, documented restore procedure, retention/deletion schedule covering backups and an exercised deletion path.
9. Per-offer benchmark caps established on the actual pilot host, customer-safe failure communication, operator runbook and support/incident contact.
10. Appropriate customer terms/notices and legal/business approval for the actual jurisdictions and data types. Engineering tests do not establish these obligations.

## 13. Public launch readiness criteria

- Controlled pilot has completed with reviewed outcomes, failure/recovery and deletion exercises, and measured service effort/cost.
- Public-facing request, quote revision/approval, clarification, status, notification, delivery and correction paths work end to end and are accessible only to the intended organisation.
- Tested capacity, performance, extraction quality and report correctness envelopes match public offer wording; unsupported files and workloads are rejected or sent to review.
- Durable application state and restart reconciliation are tested. RBI registry hydration is resolved before any unattended recurring reporting is promised.
- Backups, restore, retention, deletion, support access and incident response are operationally assigned and exercised.
- Public account recovery, rate/abuse protections, monitoring, dependency review and appropriately scoped independent security review are complete; material findings are addressed.
- Service pricing and support capacity cover measured operator work and direct costs. Public launch does not promise templates, file types, uptime or response time outside evidence.
- Privacy notices, terms, data-processing agreements where applicable, subprocessors and jurisdictional obligations are reviewed by qualified owners. No compliance badge is implied without applicable certification.

## 14. Explicit out-of-scope items

- Building or launching Business Workflow Automation in the initial three-service product.
- Live external AI integration is not part of the deterministic first-service slice. The v1.1 architecture permits a later Standard-mode path only after provider, consent, disclosure, shared-governance and security gates; Private remains external-AI-free.
- Microservices, Kubernetes, Redis, message brokers, multi-host execution, cloud object storage migration or distributed locks without measured need.
- A generic freelancer marketplace, developer/script product, chatbot, workflow-template catalogue or broad self-serve BI platform.
- Promising 1M-row support, extraction accuracy rates, arbitrary invoice languages/layouts, every RBI template, or unattended production from current evidence.
- Claims of regulatory compliance, third-party security certification or universal filesystem support.

## 15. Risks, assumptions and unresolved decisions

| Item | Assessment / decision needed |
|---|---|
| Engine readiness can be mistaken for product readiness | High product risk: customer identity, lifecycle and safe delivery application do not exist. Gate customer access on the application milestones. |
| DEX quality and OCR | High service-scope risk: no real labelled corpus or live OCR. Decide whether initial DEX offer is native/digital PDF only, or hold it until OCR and quality gates pass. Do not use synthetic results as commercial accuracy. |
| Malware handling | Concrete gate: existing security docs state there is no scanner and real customer files must not be processed until one exists. Choose and operate a local scanner/quarantine path. |
| Product source-of-truth ambiguity | Existing docs note Product Idea and OPS document duplicate/identity ambiguity and prior RBI reports note missing `WORKORA-PRD-001`. Product owner should designate authoritative offer/requirements docs before freezing scope. |
| Storage and backup model | P1.8 contract is accepted and must be preserved. Decide pilot host, private root lifecycle, backup location/cryptographic protection and how artifacts plus metadata restore together. Current metadata backup evidence alone does not prove full customer recovery. |
| Customer identity/authentication and secret handling | Select implementation approach and recovery/admin controls for the modular monolith. Engine tenant IDs are not user authentication. |
| Retention and deletion | Durations, backup expiry, legal holds and residual audit data are business/legal decisions; implement only after decision and document customer commitments. |
| Service bounds and economics | Rows, bytes, documents, concurrency, turnaround, manual-review allowance, price and correction policy need measured product decisions. RBI T3/T8 and data processing have existing benchmark evidence but not universal limits. |
| Single-host availability | Pilot accepts operator supervision and bounded availability. Decide maintenance, recovery time expectations and customer communication before public promises. |
| Regulatory and contractual requirements | Unknown until jurisdictions, customer segments and data classes are specified and reviewed. Do not claim compliance based on code controls. |
| Existing worktree | At assessment start, Git showed extensive uncommitted tracked and untracked changes, including code, tests and docs. They were preserved; only this new planning document is intended as a P1.9 change. |

## 16. Recommended next implementation milestone

The original P1.9 recommendation to proceed to P1.9.1 is historical; P1.9.1 product/architecture planning is now complete. The current authoritative implementation order is the P1.9.1.1 v1.1 roadmap, section A9. After explicit owner approval, begin with P1.9.2 Business Domain & Persistence Foundation, then identity/membership, requests and approvals, secure upload/local scan, and the first deterministic DPC service slice.

Do not begin with a broad portal or AI integration. Shared AI governance and service-specific AI assistance follow tenant, consent, upload/security, and deterministic execution foundations, and remain optional. Before real customer files, preserve all existing authentication, malware scanning, backup/recovery, retention, human review and journaled delivery gates. This document authorizes no implementation.

---

# Amendment 1 — Product Alignment to P1.9.1.1 v1.1

**Date:** 2026-12-28
**Authority:** WORKORA-P1.9.1.1-001 — Architecture Decision Records & Implementation Contracts, version 1.1, Amendment 1.
**Status:** Product direction updated; product implementation and external provider use remain gated and unimplemented.

## 1. Supersession and reason

The original P1.9 assessment adopted a pilot-wide `PRIVATE_NO_EXTERNAL_AI` direction and treated external AI as out of scope. The owner’s later P1.9.1.1 v1.1 decision replaces that single-mode position with Standard Processing and Private Processing. The product goal now explicitly permits the best effective combination of deterministic technology, approved AI and human expertise, while retaining a strict customer choice that prohibits external AI for the entire job. This changes the product preference model; it is not evidence that an AI provider, customer mode flow or shared AI layer has been implemented.

This amendment supersedes the pilot-wide no-external-AI text in §§1, 6, 9, 11–12, 14 and 16 where that text conflicts with the two-mode contract. The readiness findings and all security, scanner, retention, recovery, operator, capacity and delivery gates remain unchanged. Business Workflow Automation remains deferred. P1.9.1.1 v1.1 is the authoritative current architecture and implementation sequence; this assessment remains authoritative for its readiness evidence, not for the superseded AI policy.

## 2. Current product philosophy and modes

> Workora uses the best available combination of technology and human expertise to deliver the customer's required outcome accurately, quickly and reliably.

> Workora uses the best available combination of technology and human expertise to deliver the customer's required outcome accurately, quickly and reliably.

Customers purchase completed business outcomes. Workora scopes the outcome, acceptance criteria and delivery expectations, selects an appropriate method, validates it, escalates uncertainty and remains accountable for the deliverable. Accuracy and reliability take priority over artificial speed; turnaround targets must come from measured end-to-end service work. AI is optional and used only where it genuinely improves delivery. It cannot make authoritative calculations or silently decide customer business rules.

| Preference | Current product contract |
|---|---|
| Standard Processing | Default customer preference. Workora selects approved deterministic tools, PDF extraction, OCR, governed AI assistance and human expertise as appropriate. AI is not mandatory. Standard selection alone does not authorise external transfer: applicable customer/org authorisation, an approved provider, purpose and data scope, disclosure and shared governance are required. |
| Private Processing | No external AI receives customer data throughout execution, retries, recovery, secondary processing and exception handling. Local deterministic processing and human expertise remain available. No silent switch to Standard. This does not mean no subprocessors or on-device-only processing; hosting, storage, scanning and other processors are disclosed separately. |

The pilot remains three services: Data Processing & Consolidation, PDF & Invoice Extraction, and Reports & Business Intelligence. Business Workflow Automation remains deferred.

## 3. Service alignment and implementation status

| Service | Outcome and permitted optional assistance | Readiness remains |
|---|---|---|
| Data Processing & Consolidation | Deterministic ingestion, standardisation, cleansing, deduplication, reconciliation and validation remain authoritative. AI may suggest semantic schema mappings, transformations, exception explanations or conflict options. It never silently approves ambiguous mappings or changes source records. Customer approves consequential transformations. | Existing synthetic engine flows and selected E11 evidence remain as originally assessed. Full-pipeline capacity and customer-facing request, upload, operator, consent and delivery workflows remain unproven. First deterministic end-to-end service slice. |
| PDF & Invoice Extraction | Deterministic extraction, local OCR where installed and supported, layout parsing, arithmetic and field validation. AI may suggest layout/field/line-item interpretations. AI output remains unverified; uncertain or financially consequential fields receive the contracted human review. | DEX remains development-ready on synthetic cases; no live OCR or representative labelled invoice accuracy evidence. No arbitrary layout, accuracy or scanned-file promise. |
| Reports & Business Intelligence | KPI calculation, reconciliation, financial arithmetic and authoritative figures remain deterministic and traceable to validated inputs. AI may suggest dashboards, summaries, explanations, anomalies and recommendations; possible causes are hypotheses unless supported by evidence. | RBI-12’s bounded operator-supervised T3/T8 engine finding is not customer product readiness. Template, restart, scale and application delivery limits remain as documented. No real-time or unattended recurrence promise. |

Across services, distinguish existing engine code and synthetic tests from proposed customer capabilities, future AI integration and real-world quality/capacity evidence. The v1.1 architecture does not upgrade any engine or service readiness classification.

## 4. Cross-document consistency matrix

| Topic | P1.9 assessment after amendment | P1.9.1 contract after amendment | P1.9.1.1 v1.1 authority / remaining issue |
|---|---|---|---|
| Product positioning | Outcome-first managed business service; customer buys a result. | Request-to-delivery offer states outcomes and acceptance criteria. | A2; no contradiction. |
| Three service boundaries | DPC, DEX, RBI remain in scope; automation deferred. | §§4.1–4.3 retain scoped contracts. | A6; capability allowed does not imply readiness. |
| Processing modes | Standard is default preference; Private forbids external AI lifecycle-wide. | Mode is captured and enforced per request/execution; Standard is not blanket AI authorisation. | A3/A4; customer mode UX remains unimplemented. |
| AI governance | Optional Standard AI only after provider, disclosure, consent and shared layer. | No direct provider path; use shared gateway with trusted job context. | A4; no provider selected or live integration. |
| Consent | Separate from mode preference; applicable authorisation required per scope. | ProcessingTermsAcknowledgement is not AI consent; authorization design remains proposed. | A3/A4/A10; legal basis, wording and customer flow unresolved. |
| Human review | Target uncertainty and consequential results; deterministic validation is not manual approval. | Existing review/release gates remain; DEX and financial outputs get appropriate review. | A6/A7; role/separation policy still needs owner approval. |
| Data security | Existing tenant, local-root, scan, retention and recovery gaps remain gates. | Upload quarantine, ClamAV candidate, org checks and storage boundary unchanged. | A8/A9; app and scanner are not implemented. |
| Service readiness | Original engine evidence and limitations unchanged. | Synthetic engine evidence is separated from proposed customer service. | A11; actual benchmarks/labelled data still required. |
| Delivery and recovery | Customer delivery only after QA and completed journal checks. | DeliveryService remains sole publication authority; authenticated tenant checks on download. | Base ADR + A9; direct RBI artifact routes still require implementation audit. |
| Implementation sequence | First deterministic DPC slice, no AI-first platform. | Older phase table is historical. | A9 is authoritative: P1.9.2 foundations → .3 identity → .4 requests → .5 upload/scan → .6 deterministic DPC → .7 operations/recovery → .8 shared AI governance → .9 incremental service AI → .10 remaining services/delivery → .11 pilot acceptance. |

## 5. Current sequence and remaining risks

Use P1.9.1.1 v1.1 §A9 as the single current roadmap. The first usable service is a deterministic, bounded DPC offer. Do not build the entire customer platform or shared AI system before the workflow foundations. Governance and service-specific AI follow tenant identity, consent, secure intake/scanning and deterministic execution. P1.9.2 and later work has not started under this amendment.

Remaining decisions include provider and subprocessor selection; exact customer authorisation and disclosures; permitted data categories and purposes; mode-change semantics; local/external OCR eligibility; human review and second-person thresholds; AI evaluation, version pinning and rollback; provider retention/training/deletion/region terms; egress and process isolation; cost, latency and service caps. The original gaps in customer authentication, secure file intake, local malware scanning, operator workflow, complete backup/restore, retention/deletion, DEX labelled quality evidence and customer delivery remain.

### Amendment record

Only this existing P1.9 product assessment is amended. Its original readiness evidence is preserved. No engine implementation, source, tests, configuration, dependencies, credentials or runtime data were changed. No tests were run. No commit or push occurred. At amendment start, Git status on `main` was 73 tracked modified files, 152 untracked files and no staged changes; the existing work remains preserved.
