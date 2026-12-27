# WORKORA-RBI-ARCHITECTURE-001
## Reports & Business Intelligence (RBI) Engine — Technical Architecture & Integration Assessment

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-0 (Architecture & Integration Assessment)  
**Version:** 1.0  
**Status:** Architecture & Planning Baseline (**NOT implemented, NOT tested**)  
**Aligned With:** `WORKORA-ENGINE-001` v1.0, `WORKORA-TECH-001` §5.3 & Phase 8, `WORKORA-DEV-001` §18 (Milestone M), `WORKORA-OPS-001`  
**Prerequisite Baseline:** Shared Core + Service 1 (`E0–E11`) and Service 2 (`DEX-0..DEX-11`) — carried-forward baseline test suite `243 passed in 14.27s`, `mypy --strict` clean on 126 files, `flake8` clean, `bandit` 0 High / 6 pre-existing Medium / 14 Low / 0 `#nosec` (not re-executed in RBI-0 because zero code changes are made).

---

## 1. Purpose, Positioning & Non-Goals

### 1.1 Business Objective
Positioning: *"Complex business data. Clear business decisions."*  
Workora transforms scattered business data into consolidated reports, reliable metrics, and management-ready dashboards. Customers provide business data and describe the business questions they need answered; Workora determines the technical implementation.

Customers MUST NOT need to understand:
- SQL, Python, ETL pipelines, database joins, data modelling, KPI calculation code, BI architecture, dashboard development, or data engineering.

### 1.2 Service Modes
1. **Ready-made configurable reporting templates** (starting points requiring mapping, calculation binding, validation, and QA — never empty downloadable shells; see `WORKORA-RBI-TEMPLATES-001.md`).
2. **Custom reporting & BI projects** built on the same analytical model, metric engine, and validation framework (no hardcoded per-customer Python modules).

### 1.3 RBI-0 Boundary & Explicit Non-Goals
RBI-0 is strictly an architecture, assessment, and planning milestone. The following are **out of scope** for RBI-0 and MUST NOT be implemented during this phase:
- Any Python code under `src/workora_engine/services/reporting/` (directory intentionally not created yet).
- Any modifications to Shared Core (`E1–E11`), Data Processing (`services/data_processing/`), or Document Extraction (`services/document_extraction/`).
- Customer-facing website, portal, dashboard UI, Power BI/Tableau APIs, external database connectors, automated schedulers, external AI services, Redis, Kubernetes, or distributed workers.
- Any modification to original specification documents in `/workspaces/Workora/Workora/`.

---

## 2. Baseline Repository & Specification Assessment

### 2.1 Documentation Baseline & Verified Anomalies
Inspection of `/workspaces/Workora/Workora/` confirmed the following files and SHA-256 digests:

| File | SHA-256 (prefix) | Status |
|---|---|---|
| `WORKORA-ENGINE-001 - Core Engine Architecture & Reliability Specification` | `377d167ae2d7...` | Present — approved v1.0 baseline |
| `WORKORA-TECH-001 - Technical Architecture & System Design.txt` | `6e0741cdb10c...` | Present — defines `REPORTING_BI` (§5.3), `service_templates`/`template_versions`, `/api/v1/templates`, Phase 8 |
| `WORKORA-DEV-001 - Implementation Blueprint & Development Tasks.txt` | `52965fece547...` | Present — defines Milestone M (Tasks M1–M6) |
| `WORKORA-OPS-001 - Internal Operating Model & Service Delivery.txt` | `1bbbe883421e...` | Present |
| `Workora - Product Idea.txt` | `1bbbe883421e...` | **Anomaly:** byte-identical SHA-256 to `WORKORA-OPS-001` |
| `New Text Document - Copy.txt` | `e3b0c44298fc...` | **Anomaly:** empty (0-byte) placeholder file |
| `WORKORA-PRD-001` | *Missing* | **Gap:** referenced by `WORKORA-TECH-001` §6 (line 869), absent under that filename in `/workspaces/Workora/Workora/` |

> **Action required before pilot/external release:** Confirm whether `WORKORA-PRD-001` exists outside the workspace or was overwritten when `Workora - Product Idea.txt` was saved. Do not invent product requirements absent from the verified specs.

### 2.2 Verified Codebase Environment
- **Runtime:** Python `3.14.2` (`requires-python = ">=3.12"` in `workora-engine/pyproject.toml`).
- **Runtime dependencies:** `dependencies = []` (pure Python standard library across E1–E11 and DEX-1–DEX-11).
- **Installed dev/QA tooling:** `pytest`, `mypy` (`strict = true`), `flake8`, `bandit`.
- **Absent packages:** `pydantic`, `pandas`, `polars`, `duckdb`, `pyarrow`, `openpyxl`, `xlsxwriter`, `typer`, `ruff`, `hypothesis`, `pip-audit`, `tesseract`, `pdftoppm`, `pypdf`, `pdfplumber`, `pypdfium2`, `Pillow`.
- **Undeclared host package:** `defusedxml` is present in host Python but undeclared in `pyproject.toml` (`DEF-010`).

### 2.3 Upstream Readiness Limitations Affecting RBI
From `docs/services/document-extraction/DEX11_DEFECT_REGISTER.md` (verified on disk):

| Defect | Severity | Impact on RBI |
|---|---|---|
| `DEF-002` | HIGH | Live OCR/PDF rendering binaries absent — scanned invoice feeds into RBI AP/Finance templates remain blocked for pilot until installed. |
| `DEF-003` | MEDIUM | DEX-7/DEX-8 registries are in memory only — cross-process crash reconstruction for upstream document batches is unavailable until persistent metadata storage lands. |
| `DEF-004` | MEDIUM | No CLI wrapper exists for DEX batches (API-only). Service 1 + ops expose 16 CLI commands. |
| `DEF-005` | MEDIUM | `Dex8BatchOrchestrator` lacks `get_extraction_output()` in-memory accessor; DEX-9 CSV/XLSX/JSONL outputs remain the cleanest inter-service handoff. |
| `DEF-006` | MEDIUM | `operations/backup.py::_collect_metadata_files()` backs up Service-1 checkpoints only, skipping `dex8cp_*` and raw inputs/artifacts. Must be extended cleanly when RBI adds checkpoint prefixes. |
| `DEF-007` | MEDIUM | Parquet output deferred (`pyarrow` absent); affects large analytical snapshot storage. |
| `DEF-008` | MEDIUM | Pure-stdlib PDF parser lacks `/ObjStm`, `/Type /XRef`, and Type3/CFF glyphs. |
| `DEF-009` | LOW | No labelled real-world invoice corpus measured yet. |
| `DEF-010` | LOW | `defusedxml` undeclared; `ruff`, `hypothesis`, `pip-audit` absent. |

### 2.4 Cross-Service Reuse & Promotion Finding
`services/document_extraction/dex9_writers.py` implements a pure-stdlib disk-spooled multi-sheet OOXML XLSX writer (`write_multisheet_xlsx` with `XlsxSheetSpec`) that reuses `sanitize_spreadsheet_cell`, `_col_letter`, and `_is_finite_decimal_text` from `services/data_processing/writers.py`. Rather than coupling RBI directly to `services.document_extraction` internals, **RBI-8** should promote `write_multisheet_xlsx` into a shared location (e.g., `src/workora_engine/delivery/xlsx_writer.py`) with a thin re-export in `dex9_writers.py` so both DEX-9 and RBI reuse a single verified writer without circular service dependencies.

---

## 3. Architectural Principles for RBI

Inheriting all principles from `WORKORA-ENGINE-001` §2, plus BI-specific invariants:
1. **File-first, zero-premature-infra:** Support CSV, XLSX/XLSM (read-only, macros never executed), JSON/JSONL, consolidated DP outputs, and DEX-9 bundles first on the local modular monolith.
2. **Exact financial arithmetic:** Monetary values, taxes, margins, ratios, and reconciliation totals MUST use `decimal.Decimal` — never binary `float`.
3. **Deterministic & version-pinned:** Every report execution binds exact `template_version`, `model_version`, `metric_definitions_version`, `source_file_sha256`, and `reporting_period_spec` so future template/KPI edits never mutate historical results (`WORKORA-TECH-001` §5.3).
4. **No silent fan-out, guessing, or imputation:** M:N join multiplication, ambiguous dates (`03/04/2026`), mixed currencies without approved FX tables, missing historical periods, and zero denominators are explicitly flagged or refused — never silently guessed.
5. **Calculation-presentation separation:** Business metrics, reconciliations, and analytical tables MUST be computed, verified, and stored *before* report rendering or dashboard payload serialization. Charts and templates NEVER re-implement KPI math.
6. **Zero untrusted code execution:** No customer-supplied Python, SQL, Jinja arbitrary code, Excel macro execution, or `eval()`/`exec()`. Expressions use a constrained, allowlisted AST/expression grammar only (`WORKORA-RBI-METRICS-001.md`).
7. **BI-tool independence:** Visual configurations emit a platform-neutral specification (`DashboardSpec` / JSON chart payloads) decoupled from Power BI, Tableau, HTML, PDF, or XLSX rendering engines.
8. **AI governance:** Optional future AI assists (question clarification, mapping hints, narrative drafts) never bypass validation, never invent KPI formulas, never compute financial figures directly, and always require operator approval before altering definitions.

---

## 4. 15-Stage RBI Processing Pipeline

```mermaid
flowchart TD
    S1["1. Data Source Ingestion"] --> S2["2. Source Validation & Security"]
    S2 --> S3["3. Schema Discovery"]
    S3 --> S4["4. Data Profiling"]
    S4 --> S5["5. Data Standardisation"]
    S5 --> S6["6. Data Quality Assessment"]
    S6 --> S7["7. Analytical Data Modelling"]
    S7 --> S8["8. Metric & KPI Binding"]
    S8 --> S9["9. Business Calculations (Decimal)"]
    S9 --> S10["10. Aggregation & Multi-Dim Analysis"]
    S10 --> S11["11. Reconciliation & Verification"]
    S11 --> S12["12. Report Generation"]
    S12 --> S13["13. Dashboard Payload Preparation"]
    S13 --> S14["14. Output & Integrity Validation"]
    S14 --> S15["15. Delivery Packaging & Snapshot"]
```

| Stage | Name | Primary Responsibility | Gate / Failure Policy |
|---|---|---|---|
| 1 | Data Source Ingestion | Load file/bundle inputs (CSV, XLSX/XLSM, JSON/JSONL, DP outputs, DEX-9 exports) into isolated job workspace | Hard fail on missing/unreadable/limit-exceeded source |
| 2 | Source Validation & Security | Magic-byte detection, SHA-256 hashing, path traversal guard, macro prohibition, archive/size limits | Hard fail on security errors; quarantine suspicious files |
| 3 | Schema Discovery | Column names/positions, inferred types, schema fingerprinting, comparison vs. template requirements | Halt if required input fields unmapped without approval |
| 4 | Data Profiling | Null/distinct/range/date/currency/PK-candidate stats; flag sampled vs. full-scan statistics | Warning on high nulls, drift, or mixed types |
| 5 | Data Standardisation | Approved column mapping, exact `Decimal`, explicit ISO dates/timezones, Unicode/whitespace rules, FX rule check | Emit row-level exceptions; never guess ambiguous dates or FX |
| 6 | Data Quality Assessment | Declarative rules (12 `RuleType`s), E6 dedup/reconciliation handoff if needed, coverage-aware quality scorecard | Gate execution per template quality threshold (`BLOCK` / `WARN`) |
| 7 | Analytical Data Modelling | Bind entities into facts, dimensions, date dimension, hierarchies; validate PK/FK uniqueness & cardinality; block unsafe M:N joins | Hard fail on illegal fan-out or violated grain invariant |
| 8 | Metric & KPI Binding | Load pinned metric definitions, resolve dependencies (DAG cycle check), bind columns/filters/period/currency rules | Hard fail on cycle, missing field, or version mismatch |
| 9 | Business Calculations | Execute constrained DAG calculations using exact `Decimal`, explicit null & zero-denom policies, rounding mode | Flag `NULL_INPUT`, `DIV_ZERO`, `PARTIAL_PERIOD` explicitly |
| 10 | Aggregation & Analysis | Roll-ups, segmentation, YoY/MoM/QoQ comparisons, running totals, moving averages, variance, ranking | Mark incomplete periods; distinguish zero vs. missing period |
| 11 | Reconciliation & Verification | Cross-check aggregated totals vs. standardised source totals, post-join row counts vs. pre-join fact grain, KPI recalculation spot-checks | Hard fail or `COMPLETED_WITH_WARNINGS` per materiality policy |
| 12 | Report Generation | Render verified result sets into XLSX (multi-sheet), CSV, JSON/JSONL, structured report tables, markdown/HTML/PDF summary spec | Never compute new numbers inside writers |
| 13 | Dashboard Data Preparation | Emit BI-tool-independent `DashboardSpec` JSON (pages, KPI cards, chart series, filters, drill paths, source lineage refs) | Never bind vendor SDKs inside core RBI pipeline |
| 14 | Output Validation | Re-open outputs, verify headers/types/non-emptiness/row counts/formula-injection escaping/SHA-256 | Reject invalid artifacts; prevent false completion |
| 15 | Delivery Packaging & Snapshot | Register immutable versioned package, manifest, data dictionary, KPI documentation, quality & reconciliation reports, refresh snapshot ref | Atomic publication via `LocalStorageBackend` & `ArtifactRegistry` |

---

## 5. Module Reuse, Extension & Independence Matrix

| Existing Module / Package | Verified Capabilities | RBI Strategy | Notes / Extension Needed |
|---|---|---|---|
| `core/status.py` | `ServiceCode.REPORTING_BI`, `JobStatus`, `QualityStatus`, `ExceptionSeverity`, transition table | **REUSE AS-IS** | Already defines `REPORTING_BI` |
| `core/models.py` | `JobId`, `ExecutionId`, `FileId`, `canonical_sha256`, `utc_now`, `ExecutionManifest`, `OutputArtifactRef` | **REUSE AS-IS** | Immutable IDs & canonical hashing |
| `core/exceptions.py` | `ErrorCategory` (`INPUT`, `DATA`, `PROCESSING`, `INFRASTRUCTURE`, `SECURITY`), `ErrorCode` taxonomy | **EXTEND (additive)** | Add RBI-specific `ErrorCode` values in RBI-1 (see §9) |
| `core/logging.py` | `JsonLogFormatter`, `LogContext`, `redact_sensitive_data` | **REUSE AS-IS** | Add `template_id` / `metric_id` fields via context dict |
| `core/security.py` | `resolve_safe_path`, `sanitize_filename`, `validate_identifier` | **REUSE AS-IS** | Zero path traversal |
| `core/config.py` | Strict config validation & limits | **EXTEND** | Add RBI config schema loader |
| `ingestion/` | CSV/XLSX/XLSM readers, `detector.py`, `hashing.py`, `validators.py`, `xml_safety.py` | **REUSE + THIN ADAPTER** | Add JSON/JSONL analytical input reader adapter if needed |
| `schema/` | `profiler.py`, `type_inference.py`, `fingerprint.py`, `normalisation.py`, `comparison.py`, `mapping.py` | **REUSE AS-IS** | Feeds Stages 3–4 |
| `services/data_processing/` | `standardisation.py`, `consolidation.py`, `deduplication.py`, `reconciliation.py`, `writers.py` (`StreamingCsvWriter`, `StreamingXlsxWriter`, `sanitize_spreadsheet_cell`) | **REUSE** | RBI orchestrates DP contracts without modifying DP internals |
| `services/document_extraction/` | DEX-9 `dex9.v1` bundles (`invoice_summary`, `line_items`, `tax_details`, `exceptions`, `processing_summary`, `data_dictionary`, `DELIVERY_MANIFEST.json`) | **CONSUME AS INPUT** | Treat DEX-9 packages as validated structured sources; do NOT import DEX internals into RBI core |
| `services/document_extraction/dex9_writers.py` | `write_multisheet_xlsx` (pure-stdlib OOXML, auto sheet split, frozen header, leading-zero text, formula escaping) | **PROMOTE TO SHARED** | Extract to `delivery/xlsx_writer.py` in RBI-8; keep thin alias in `dex9_writers.py` |
| `validation/` & `exceptions/` | `QualityRule` (12 declarative `RuleType`s), `compute_quality_scorecard`, `ExceptionStatus` lifecycle | **REUSE + EXTEND** | Add RBI reconciliation & KPI-tolerance rules |
| `processing/` | `PipelineOrchestrator`, `CheckpointManager`, `retry.py`, `resource_manager.py` | **REUSE** | Add `rbi` pipeline definition; extend backup checkpoint globs |
| `delivery/` & `storage/` | `LocalStorageBackend` (`0o700`/`0o600`, atomic `os.replace`), `ArtifactRegistry`, `packager.py`, `discovery.py` | **REUSE** | Immutable versioned report packages & manifests |
| `operations/` | `diagnostics.py`, `recovery.py`, `backup.py`, `metrics.py` | **REUSE + EXTEND** | Extend `backup.py` globs for `rbicp_*` (and address `DEF-006`) |
| `cli/main.py` | 16 subcommands (Service 1 + ops) | **EXTEND (later)** | Add thin `rbi` / `report` subcommands in RBI-10 |
| **New RBI-specific logic** | Data model validator, relationship/join engine, date dimension builder, constrained metric DSL & DAG evaluator, time-intelligence & variance engine, template registry, dashboard spec generator, refresh snapshot diffing | **NEW (`services/reporting/`)** | Keep independent from DP and DEX internals |

---

## 6. Supported Input Sources & Future Connector Boundary

### 6.1 Phase 1 (File-First — Local Monolith)
- **CSV / TSV:** UTF-8/BOM/alternative encodings via `ingestion/readers/`.
- **Excel (`XLSX` / `XLSM`):** Read-only via `ingestion/readers/`; macros never executed; formula cache staleness flagged.
- **JSON / JSONL:** Validated structured exports with bounded nesting depth and size limits.
- **Internal Service 1 outputs:** Consolidated E5 datasets, E6 reconciliation outputs, E7 quality reports.
- **Internal Service 2 outputs:** DEX-9 `dex9.v1` bundles (enabling AP, Vendor Spend, Tax, and Invoice Aging reports directly from approved extracted invoices — respecting DEX-9 release policies so `REVIEW_REQUIRED`/`FAILED` invoices never leak silently into approved financial totals).

### 6.2 Deferred (Explicitly Out of Scope Until Justified)
- Direct SQL database extracts / read-only connectors (PostgreSQL, MySQL, SQL Server).
- SaaS/API connectors (accounting, ERP, CRM, HRIS).
- Cloud object-storage streaming sources (S3/GCS/Azure Blob).
- Scheduled/event-driven ingestion triggers.

All future connectors MUST implement a read-only `AnalyticalSourceAdapter` protocol that lands an immutable hashed snapshot into `ingestion/` so Stages 2–15 stay completely source-agnostic.

---

## 7. Dashboard-Independent Visualization & Report Generation Architecture

```text
Verified Analytical Tables + MetricResultSet + ReconciliationReport
                            │
        ┌───────────────────┼───────────────────────┐
        ▼                   ▼                       ▼
  Tabular Writers     Summary Report Spec     DashboardSpec (JSON)
  (CSV, Multi-sheet   (Structured sections,   (Pages, KPI cards,
   XLSX, JSON/JSONL,   narrative slots,        chart type/axes,
   future Parquet)     table refs, footnotes)  filters, drill paths)
                            │                       │
                            ▼                       ▼
                  Future PDF / HTML          Future Interactive UI /
                  Renderer Adapter           Power BI / Tableau
                  (zero math inside)         (pending license & access)
```

- **Strict separation rule:** Writers and visualization adapters receive pre-formatted, pre-aggregated, lineage-tagged records. They MUST NOT compute totals, percentages, ratios, or period deltas.
- **BI platform neutrality:** Per `WORKORA-TECH-001` §5.3, do not commit to Power BI, Tableau, Looker, or a custom frontend stack until customer licensing, hosting, SSO/access, and refresh SLA requirements are verified.
- **PDF summaries:** Deferred until a PDF rendering dependency (or HTML-to-PDF adapter) is approved in `WORKORA-RBI-TECH-DECISIONS-001.md`; RBI produces a renderer-agnostic `ExecutiveSummarySpec` JSON in the meantime.

---

## 8. Repeatable Reporting, Refresh & Historical Snapshot Architecture

Recurring reports (weekly, monthly, quarterly, or ad-hoc reruns) follow an **append-only immutable snapshot** model:
1. **Snapshot identity:** `report_run_id` = deterministic key of `(tenant_or_job_scope, template_id, template_version, model_version, metric_bundle_version, period_key, input_bundle_sha256, run_sequence)`.
2. **Idempotency:** Re-running identical inputs + pinned config versions produces an equivalent checksummed output without duplicating historical snapshot entries.
3. **Late-arriving records & backfills:** Historical periods are never overwritten silently. A restatement produces a **new version** (`restates_snapshot_id`, `restatement_reason`, `delta_summary` comparing prior vs. restated KPIs).
4. **Refresh strategies:**
   - Initial phase: **Full recompute** of snapshot window from verified files (simplest, deterministic, auditable).
   - Future phase (only after benchmarks): **Partitioned period recompute** (recompute affected fiscal month/quarter partitions only) once DuckDB/Parquet or PostgreSQL lands.
5. **Template evolution:** Updating a template creates a new immutable `template_version`. Existing jobs continue referencing their recorded version (`WORKORA-TECH-001` §5.3).

---

## 9. Proposed Package Layout (Target — DO NOT CREATE IN RBI-0)

```text
src/workora_engine/services/reporting/
  ├── __init__.py
  ├── models.py              # AnalyticalEntity, Relationship, GrainSpec, MetricResult, SnapshotRef
  ├── config.py              # Strict JSON/YAML RBI config & resource limits
  ├── sources.py             # AnalyticalSourceAdapter, JSON/JSONL & DEX-9 bundle loaders
  ├── date_dim.py            # Calendar & fiscal date dimension generator, period boundaries
  ├── data_model.py          # Star/snowflake/flat model registry, PK/FK & cardinality validator
  ├── joins.py               # Fan-out-safe join executor (pre-aggregation & M:N guards)
  ├── metrics/
  │   ├── models.py          # MetricDefinition, FormulaAST, PeriodComparisonSpec
  │   ├── dsl.py             # Safe constrained expression parser (zero eval/exec/SQL)
  │   ├── registry.py        # Versioned metric catalogue & DAG dependency/cycle resolver
  │   ├── engine.py          # Exact Decimal calculation & time-intelligence evaluator
  │   └── currency.py        # Explicit FX table binding & mixed-currency guard
  ├── templates/
  │   ├── models.py          # ReportTemplate, BindingSpec, VisualSpec, QualityGate
  │   ├── registry.py        # Versioned catalogue loader & readiness flag enforcement
  │   └── binding.py         # Customer schema → template contract validator
  ├── reconciliation.py      # Pre/post-join grain checks, source-to-report totals, spot recalc
  ├── dashboard_spec.py      # Platform-independent DashboardSpec & ExecutiveSummarySpec builders
  ├── writers.py             # Reuses shared delivery/xlsx_writer.py + StreamingCsvWriter + JSONL
  ├── snapshot.py            # Immutable refresh snapshots, restatement diff & version lineage
  └── pipeline.py            # 15-stage RBI PipelineDefinition wired into PipelineOrchestrator
```

### 9.1 Proposed Additive RBI `ErrorCode` Extensions (for RBI-1)
- `DATA`: `MODEL_GRAIN_VIOLATION`, `JOIN_CARDINALITY_VIOLATION`, `JOIN_FANOUT_DETECTED`, `UNRESOLVED_RELATIONSHIP`, `METRIC_CYCLE_DETECTED`, `METRIC_FORMULA_INVALID`, `METRIC_ZERO_DENOMINATOR`, `FX_RATE_MISSING`, `PARTIAL_PERIOD_UNAPPROVED`, `KPI_RECONCILIATION_MISMATCH`.
- `PROCESSING`: `TEMPLATE_NOT_READY`, `TEMPLATE_VERSION_MISMATCH`, `TEMPLATE_BINDING_INCOMPLETE`, `DASHBOARD_SPEC_INVALID`.
- `SECURITY`: `UNSAFE_EXPRESSION_REJECTED` (non-retryable; blocks attempted code/SQL/attribute injection in metric/filter definitions).

---

## 10. Security, Privacy & Governance Controls

1. **Tenant/job isolation:** Per-job workspace using `LocalStorageBackend` (`0o700` dirs, `0o600` files, atomic `os.replace`) and `resolve_safe_path`. Never share temp caches across jobs.
2. **Untrusted input hardening:** Reuse E3 magic-byte checks, XLSM macro prohibition, formula-injection escaping (`sanitize_spreadsheet_cell`) on all CSV/XLSX exports, JSON nesting depth caps, and bounded memory/disk quotas.
3. **No arbitrary code execution:** Metric formulas, filters, and template configs accept only declarative allowlisted AST nodes; reject Python code, SQL strings, lambdas, attribute traversal (`__class__`), and regex ReDoS patterns.
4. **PII & HR/CRM sensitivity:** HR & Workforce and Customer & CRM templates enforce minimum-aggregation privacy rules where configured (e.g., suppressing cell counts below k-anonymity threshold `k` in aggregate views), field classification tags (`PII`, `CONFIDENTIAL`, `FINANCIAL`), and zero raw-record logging (`redact_sensitive_data`).
5. **AI Governance (optional future layer):**
   - **Permitted:** Drafting plain-English questions into candidate template selections; suggesting column mappings (flagged for human approval); drafting narrative summaries grounded strictly in verified `MetricResultSet` IDs.
   - **Prohibited:** Executing AI-generated Python/SQL in production; inventing/activating KPI formulas silently; computing financial totals via LLM text generation; altering customer-approved definitions without recorded human sign-off.
6. **Auditability:** Every output package records `source_sha256`, `template_version`, `model_version`, `metric_bundle_version`, operator approval refs, and excluded/warning record counts.

---

## 11. Testing & Performance Strategy (Design Targets)

### 11.1 Testing Layers (RBI-1..RBI-12)
- **Unit tests:** Date boundaries (leap years, fiscal calendars, DST/UTC), constrained DSL safety (fuzz/injection rejections), Decimal rounding, null/zero-denom policies, cardinality detectors.
- **Property-based tests (when `hypothesis` is approved):** Associativity/conservation of roll-ups, join fan-out invariants, filter monotonicity.
- **Golden reconciliation tests:** Known synthetic multi-table datasets (including 1:N, M:N traps, refunds/credit notes, mixed currencies, late arrivals, partial months) with hand-verified Decimal expected outputs.
- **E2E acceptance tests:** Full 15-stage pipeline across CSV, XLSX, DP-consolidated, and DEX-9 inputs through `PipelineOrchestrator` + `ArtifactRegistry`.
- **Security tests:** Expression injection, formula injection (`=CMD|...`), path traversal, oversized JSON/CSV/XLSX, PII log-leak assertions.

### 11.2 Performance Strategy & Scaling Triggers
- **Initial target (stdlib pure Python, streaming/spooled):** Validate comfortably up to **100k fact rows** per table within configurable RAM cap (e.g., 512 MB RSS) using streaming readers, hash-partitioned/spooled aggregation where needed, and `write_multisheet_xlsx`.
- **Do NOT claim** million-row interactive dashboard SLAs before running the benchmark suite specified in `WORKORA-RBI-TECH-DECISIONS-001.md` §5.
- **Measured escalation triggers:** Exceeding target latency/RAM on realistic 250k–1M+ row datasets triggers evaluation of **DuckDB** and/or **Polars** + **Parquet**.

---

## 12. Open Specification Decisions Requiring Approval Before RBI-1

1. **Missing `WORKORA-PRD-001`:** Confirm canonical PRD location and resolve duplicate SHA-256 between `Workora - Product Idea.txt` and `WORKORA-OPS-001`.
2. **First operationalised templates:** Per `WORKORA-DEV-001` Task M4 ("Do not build all eight in full simultaneously"), confirm which 1–2 templates launch first (recommended: *Template 8: Data Quality & Reconciliation* + *Template 3: Finance & Profitability* or *Template 2: Sales & Revenue* — leverages existing E5–E7 & DEX-9 outputs fastest).
3. **Default financial rounding & fiscal calendar rules:** Confirm `ROUND_HALF_UP` vs. `ROUND_HALF_EVEN` default policy and supported fiscal-year conventions.
4. **Delivery format for v1 pilot:** Confirm CSV + multi-sheet XLSX + JSON `DashboardSpec` as pilot deliverable before selecting any PDF renderer or BI platform (Power BI/Tableau).
5. **External dependency policy:** Confirm whether `dependencies = []` stays enforced through early RBI milestones (recommended for RBI-1..RBI-6) vs. when DuckDB/Pydantic/Parquet may be introduced.
