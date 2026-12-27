# WORKORA-RBI-ROADMAP-001
## Reports & Business Intelligence (RBI) Engine — Dependency-Aware Implementation Roadmap (`RBI-0`..`RBI-12`)

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-0 (Planning Baseline — **only RBI-0 is active; do NOT begin RBI-1 without explicit approval**)  
**Version:** 1.0  
**Aligned With:** `WORKORA-RBI-ARCHITECTURE-001.md`, `WORKORA-TECH-001` Phase 8, `WORKORA-DEV-001` §18

---

## 1. Dependency Graph

```mermaid
flowchart LR
    R0["RBI-0 Architecture"] --> R1["RBI-1 Foundation & Contracts"]
    R1 --> R2["RBI-2 Source Adapters & Profiling"]
    R2 --> R3["RBI-3 Analytical Data Model & Date Dim"]
    R3 --> R4["RBI-4 Fan-Out-Safe Joins & SCD-2"]
    R3 --> R5["RBI-5 Safe Metric DSL & Decimal Engine"]
    R4 --> R5
    R5 --> R6["RBI-6 Time Intelligence, FX & Variance"]
    R5 --> R7["RBI-7 Reconciliation & KPI Validation"]
    R6 --> R7
    R7 --> R8["RBI-8 Report Writers & Shared XLSX"]
    R7 --> R9["RBI-9 Template Engine & Wave-1 Templates"]
    R8 --> R9
    R9 --> R10["RBI-10 DashboardSpec, Snapshots & CLI"]
    R10 --> R11["RBI-11 Reliability, Observability & Security"]
    R11 --> R12["RBI-12 E2E Acceptance & Readiness"]
```

---

## 2. Detailed Milestone Specifications

### RBI-0 — Architecture & Integration Assessment *(CURRENT — COMPLETE AFTER DOC REVIEW)*
- **Objective:** Inspect existing engine & specs; produce 7 authoritative design documents; make zero code changes.
- **Dependencies:** Service 1 (`E0–E11`), Service 2 (`DEX-0..DEX-11`).
- **Modules affected:** None (docs only under `docs/services/reporting-bi/`).
- **Deliverables:** `WORKORA-RBI-{ARCHITECTURE,DATA-MODEL,METRICS,TEMPLATES,ROADMAP,TECH-DECISIONS,RISK-REGISTER}-001.md`.
- **Acceptance criteria:** All 7 docs grounded in real verified repo state; open decisions & missing `WORKORA-PRD-001` anomaly documented; zero code/doc regressions; explicit pause before `RBI-1`.
- **Edge cases / risks:** Over-promising unverified BI tools or hiding upstream DEX defects (`DEF-002..DEF-010`).

### RBI-1 — Package Foundation, Config & Additive Core Contracts
- **Objective:** Create `src/workora_engine/services/reporting/` skeleton, immutable core data contracts, strict config loader, and additive RBI `ErrorCode` entries in `core/exceptions.py`.
- **Dependencies:** RBI-0 approved; decisions §12 answered (rounding default, Wave-1 template choice).
- **Modules affected:** `core/exceptions.py` (additive only), `services/reporting/{__init__,models,config}.py`, unit tests.
- **Deliverables:** Typed frozen dataclasses (`AnalyticalEntitySpec`, `RelationshipSpec`, `GrainSpec`, `MetricResult`, `SnapshotRef`), strict JSON config schema, RBI error taxonomy & category mappings.
- **Acceptance criteria:** `mypy --strict`, `flake8`, `bandit` clean; existing 243 tests unaffected; invalid configs rejected fail-fast.
- **Security / edge cases:** Reject unknown config keys, negative limits, non-identifier names, path traversal in workspace config.
- **Testing / perf:** Unit tests for schema validation & error mapping; O(1) startup overhead.

### RBI-2 — Analytical Source Adapters (CSV/XLSX/JSONL/DP/DEX-9)
- **Objective:** Wrap existing `ingestion/`, `schema/`, and E5/E7 outputs plus bounded JSON/JSONL and DEX-9 `dex9.v1` bundle loaders (honouring release policy!).
- **Dependencies:** RBI-1.
- **Modules affected:** `services/reporting/sources.py`, integration tests.
- **Deliverables:** `AnalyticalSourceAdapter` protocol, DEX-9 release-policy filter (segregating `REVIEW_REQUIRED`/`FAILED`), E4 profiling/fingerprinting bridge.
- **Acceptance criteria:** Loads CSV, XLSX, XLSM (macros unexecuted), JSON/JSONL, DP output, and DEX-9 `dex9.v1` bundle cleanly with SHA-256 lineage; rejects mismatched/unapproved release rows by default.
- **Security / edge cases:** Deeply nested JSON DoS (`max_depth`), oversized rows, BOM/encoding mismatches, missing `DELIVERY_MANIFEST.json`, corrupted checksums.
- **Testing / perf:** Streaming row iteration; test 50k-row CSV & JSONL within memory budget.

### RBI-3 — Analytical Data Model Registry & Canonical Date Dimension
- **Objective:** Implement flat/star/snowflake/bridge model definitions, grain declarations, additivity flags, unknown-member routing, and gap-free calendar/fiscal `dim_date`.
- **Dependencies:** RBI-2.
- **Modules affected:** `services/reporting/{data_model,date_dim}.py`.
- **Deliverables:** Model validator (PK uniqueness, composite tuple keys preserving leading zeros, null-key policy), fiscal/calendar `dim_date` generator with `is_partial_period` flags.
- **Acceptance criteria:** Rejects duplicate PKs, composite-key collision traps, implicit `str`/`int` mismatches, and illegal additivity declarations.
- **Security / edge cases:** Leap years (`2024-02-29`), fiscal year crossing calendar years (e.g., Apr–Mar), UTC vs. regional reporting TZ boundary (`23:30 UTC` = next day in UTC+2), missing historical months.
- **Testing / perf:** Unit + boundary tests; `dim_date` generation O(days) < 10 ms for 20 years.

### RBI-4 — Cardinality Validator, Fan-Out-Safe Joins & SCD-2 Lookups
- **Objective:** Enforce empirical relationship validation before joins, block unsafe M:N fan-out, implement pre-aggregated multi-fact drill-across, weighted bridge allocations, and SCD-2 temporal joins.
- **Dependencies:** RBI-3.
- **Modules affected:** `services/reporting/joins.py`.
- **Deliverables:** Join validator, pre-aggregate-then-join executor, bridge weight sum validator (`== Decimal("1.0000")`), SCD-2 interval overlap detector.
- **Acceptance criteria:** Header+Line+Payment fan-out trap (`WORKORA-RBI-DATA-MODEL-001.md` §5.3) **never** inflates totals; unsafe join raises `JOIN_FANOUT_DETECTED`; overlapping SCD-2 ranges raise `MODEL_GRAIN_VIOLATION`; unknown FKs route deterministically without dropping facts.
- **Security / edge cases:** Null keys, duplicate dimension keys, non-summing bridge weights, orphan FKs, memory-bounded hash join / disk spill threshold.
- **Testing / perf:** Synthetic trap tests + benchmark on 100k-row fact × 10k-row dim (< 5 s / < 512 MB RSS target, verified before committing).

### RBI-5 — Safe Constrained Metric DSL & Exact Decimal Calculation Engine
- **Objective:** Build the declarative allowlisted `FormulaAST` parser/validator, DAG dependency resolver (cycle detection), and exact `Decimal` evaluation engine.
- **Dependencies:** RBI-3, RBI-4.
- **Modules affected:** `services/reporting/metrics/{__init__,models,dsl,registry,engine}.py`.
- **Deliverables:** AST parser/validator, cycle checker, `SUM`/`AVG`/`MIN`/`MAX`/`COUNT`/`COUNT_DISTINCT`/`WEIGHTED_AVG`/`LAST_VALUE`/conditional agg/ratios/percentages engine.
- **Acceptance criteria:** Zero `eval`/`exec`/SQL; rejects `UNSAFE_EXPRESSION_REJECTED` on injection attempts; zero float arithmetic on currency; enforces `owner_entity` grain and `additivity` rules; explicit `zero_denominator_policy` & `null_policy`.
- **Security / edge cases:** Fuzzing AST depth/node bombs, attribute traversal, division by zero, `Decimal` overflow/precision traps, `SEMI_ADDITIVE` sum rejection, `NON_ADDITIVE` avg-of-% rejection.
- **Testing / perf:** Security injection suite + golden Decimal calculation suite.

### RBI-6 — Time Intelligence, Multi-Currency (FX) & Variance Engine
- **Objective:** Implement `MoM`/`QoQ`/`YoY`, running totals (`YTD`), moving averages, target-vs-actual, variance polarity, and explicit versioned `REFERENCE_FX` conversion.
- **Dependencies:** RBI-5.
- **Modules affected:** `services/reporting/metrics/{engine,currency}.py`.
- **Deliverables:** Gap-free period comparisons, partial-period guard (`PARTIAL_PERIOD`), sign-change base flag (`SIGN_CHANGE_BASE`), FX lookup validator (mixed-currency blocker).
- **Acceptance criteria:** Mixed currencies without approved FX table fail with `FX_RATE_MISSING`; partial month never reports fake collapse vs. full prior month; missing historical period distinguished from `0.00`.
- **Security / edge cases:** Negative-to-positive profit swings, missing prior year, FX rate missing on weekends/holidays (explicit carry-forward policy flag required — never silent!), unit mismatches.
- **Testing / perf:** Golden period-comparison & multi-currency reconciliation tests.

### RBI-7 — Independent Reconciliation, Quality Gates & KPI Verification
- **Objective:** Independently verify pre/post-join row counts, source-to-aggregated Decimal totals, KPI spot-recalculation, E7 quality gate enforcement, and privacy k-anonymity suppression.
- **Dependencies:** RBI-5, RBI-6.
- **Modules affected:** `services/reporting/reconciliation.py`, reuse `validation/` & `exceptions/`.
- **Deliverables:** Reconciliation scorecard, materiality tolerance config, privacy suppression filter (for HR/CRM slices `< k`), structured exception reports.
- **Acceptance criteria:** `Decimal("0.01")` unexplained variance blocks `COMPLETED` (`KPI_RECONCILIATION_MISMATCH`); low-count PII slices suppressed deterministically with `EXCLUDED_LOW_COUNT_PRIVACY`; template cannot disable quality gates.
- **Security / edge cases:** Complementarity inference note documented for small-cell suppression (suppressing single row may reveal value via total — secondary suppression flag!).
- **Testing / perf:** Fault-injected drift tests verifying detection every time.

### RBI-8 — Report Writers & Shared Multi-Sheet XLSX Promotion
- **Objective:** Promote `dex9_writers.write_multisheet_xlsx` cleanly into shared `delivery/xlsx_writer.py` (with zero breaking change to DEX-9!), and build RBI CSV, multi-sheet XLSX, JSON/JSONL, and `ExecutiveSummarySpec` writers.
- **Dependencies:** RBI-7.
- **Modules affected:** `delivery/xlsx_writer.py` (new shared helper), `services/document_extraction/dex9_writers.py` (thin re-export — DEX tests re-run!), `services/reporting/writers.py`.
- **Deliverables:** Multi-sheet workbook (Executive Summary, KPI Table, Period Detail, Data Dictionary, Reconciliation & Exceptions, Lineage), formula-escaped CSV/XLSX, reopen verification + SHA-256.
- **Acceptance criteria:** Existing DEX-9 tests stay 100% green after writer promotion; zero math inside writers; leading zeros preserved; `=CMD|...` neutralised; reopen checksum verified.
- **Security / edge cases:** Sheet-name sanitization (`31` char Excel cap, forbidden chars), Excel row-limit splitting, disk quota enforcement, temp-file cleanup.
- **Testing / perf:** Reopen round-trip tests + streaming disk-spool test.

### RBI-9 — Template Registry, Schema Binding & Wave-1 Templates (`T8`, `T3`)
- **Objective:** Build the versioned template engine, schema-to-template binder (never bypassing E4 ambiguity approval), and implement Wave-1 templates: **T8 (Data Quality & Reconciliation)** and **T3 (Finance & Profitability)**.
- **Dependencies:** RBI-8 (plus decision on Wave-1 choice).
- **Modules affected:** `services/reporting/templates/{__init__,models,registry,binding}.py` + Wave-1 YAML/JSON configs.
- **Deliverables:** Template readiness enforcement (`SPEC_ONLY` rejected if executed), T8 & T3 config bundles, golden fixtures, known-limitation disclosures.
- **Acceptance criteria:** T8 consumes real E5–E7 outputs; T3 consumes real DEX-9 `dex9.v1` bundles AND CSV ledgers; unmapped required fields block execution; template version pinned in manifest.
- **Security / edge cases:** Unapproved DEX-9 invoices segregated; missing optional budget/FX handled cleanly with footnotes; version immutability check.
- **Testing / perf:** End-to-end tests for both templates with clean + dirty + missing-column datasets.

### RBI-10 — DashboardSpec Payload, Immutable Refresh Snapshots & CLI
- **Objective:** Generate platform-independent `DashboardSpec` JSON (pages, KPI cards, chart series, filters, drill paths), implement append-only snapshot/restatement diffing, wire the 15-stage `PipelineOrchestrator` pipeline, and add thin `rbi` CLI subcommands.
- **Dependencies:** RBI-9.
- **Modules affected:** `services/reporting/{dashboard_spec,snapshot,pipeline}.py`, `cli/main.py` (additive `rbi` commands).
- **Deliverables:** JSON Schema-validated `DashboardSpec`, restatement diff report (`prior_vs_restated`), `PipelineDefinition` (`ServiceCode.REPORTING_BI`), CLI (`rbi validate-template`, `rbi run-report`, `rbi diff-snapshots`).
- **Acceptance criteria:** Re-running identical inputs is idempotent; late-arriving records create new versioned restatement snapshot without mutating history; `DashboardSpec` contains zero vendor-specific SDK code; CLI returns deterministic exit codes.
- **Security / edge cases:** No raw customer rows leaked into logs/manifests; safe checkpoint resume (`rbicp_*`).
- **Testing / perf:** Snapshot idempotency, restatement diff, CLI smoke tests.

### RBI-11 — Reliability, Observability, Backup Integration & Security Hardening
- **Objective:** Harden RBI against crashes, partial writes, orphaned temp files, resource exhaustion, and backup gaps; add structured JSON audit logs, diagnostics, and extend `operations/backup.py` for `rbicp_*` (and close `DEF-006` if approved).
- **Dependencies:** RBI-10.
- **Modules affected:** `operations/backup.py` (additive glob), RBI pipeline hooks, runbooks under `docs/services/reporting-bi/`.
- **Deliverables:** Failure-injection tests, recovery/resume verification, operational runbook, security threat-check report.
- **Acceptance criteria:** Interrupted run resumes safely from checkpoint without duplicate snapshot or partial output publication; backup/restore round-trips `rbicp_*`; PII never logged; `bandit` 0 High / 0 `#nosec`.
- **Testing / perf:** Disk-full / mid-write / corrupt-checkpoint / expression-injection / zip-bomb tests.

### RBI-12 — End-to-End Acceptance, Scaling Benchmarks & Readiness Assessment
- **Objective:** Validate complete RBI engine via realistic multi-scenario business acceptance suite and execute the scaling benchmark matrix (`10k` / `50k` / `100k` / `250k` / `1M` rows) to produce an honest readiness verdict and DuckDB/Polars/Parquet escalation decision.
- **Dependencies:** RBI-11.
- **Modules affected:** `tests/e2e/test_rbi_acceptance.py`, benchmark script/report, readiness report docs.
- **Deliverables:** Acceptance report, defect register, measured memory/latency table, go/no-go decision for Wave-2 templates (`T2`, `T7`) & pilot.
- **Acceptance criteria:** All Scenarios (flat CSV, multi-file star schema, M:N fan-out trap, mixed currency, partial period, DEX-9 → T3 Finance, E7 → T8 Quality, late-arriving restatement, crash resume) pass using real modules (zero mocks in E2E).
- **Performance decision gate:** Document measured numbers honestly; approve DuckDB/Polars/Parquet ONLY if measured latency/RAM breaches target SLAs.
