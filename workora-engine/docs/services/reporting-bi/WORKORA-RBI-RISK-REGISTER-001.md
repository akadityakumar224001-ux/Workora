# WORKORA-RBI-RISK-REGISTER-001
## Reports & Business Intelligence (RBI) Engine — Risk Register

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-0 (Architecture & Planning Baseline)  
**Version:** 1.0  
**Aligned With:** `WORKORA-RBI-ARCHITECTURE-001.md`, `WORKORA-RBI-DATA-MODEL-001.md`, `WORKORA-RBI-METRICS-001.md`

Severity scale: `CRITICAL` / `HIGH` / `MEDIUM` / `LOW` · Likelihood: `HIGH` / `MEDIUM` / `LOW`.

---

## 1. Consolidated Risk Register

| ID | Category | Risk Description | Likelihood | Impact | Overall | Mitigation & Controls | Owner |
|---|---|---|---|---|---|---|---|
| **RBI-R01** | Data Quality / Integrity | **Join multiplication (fan-out)** silently inflates financial totals when combining header/line/payment or M:N tables | HIGH | CRITICAL | **CRITICAL** | Enforce Stage 7 runtime cardinality check, hard-block unsafe joins (`JOIN_FANOUT_DETECTED`), mandatory pre-aggregation on `owner_entity` grain, weighted bridge validation (`SUM==1.0000`), Stage 11 pre/post-join conservation check (`±0.00`). | RBI Data Architect |
| **RBI-R02** | Financial Accuracy | **Mixed-currency summation or silent FX guessing** produces meaningless blended totals | MEDIUM | CRITICAL | **HIGH** | Require explicit `currency_policy`; fail with `FX_RATE_MISSING` on mixed currencies without versioned `REFERENCE_FX` table; record FX snapshot hash in manifest. | RBI Metrics Lead |
| **RBI-R03** | Financial Accuracy | **Binary `float` precision drift** or unweighted averages of ratios (e.g., averaging monthly margin %) distort KPIs | MEDIUM | HIGH | **HIGH** | Mandate `decimal.Decimal` for all financial/ratio math (ADR-RBI-006); enforce `NON_ADDITIVE`/`SEMI_ADDITIVE` roll-up guards; recompute ratios from summed numerator/denominator. | RBI Metrics Lead |
| **RBI-R04** | Security | **Expression / formula / SQL injection** via metric DSL, template configs, or spreadsheet cells (`=CMD\|...`) | MEDIUM | CRITICAL | **HIGH** | Declarative allowlisted `FormulaAST` only (zero `eval`/`exec`/customer SQL); depth/node bounds; reuse `sanitize_spreadsheet_cell` on every CSV/XLSX export; security fuzz tests in RBI-5 & RBI-11. | Security Lead |
| **RBI-R05** | Privacy / Compliance | **PII exposure & small-cell re-identification** in HR/CRM reports or structured logs | MEDIUM | HIGH | **HIGH** | Field classification tags (`PII`, `CONFIDENTIAL`); `redact_sensitive_data` in logs; configurable k-anonymity suppression + secondary suppression warning in T4/T5; zero raw rows in schema fingerprints or manifests. | Security / Privacy Owner |
| **RBI-R06** | Data Quality | **Unapproved DEX-9 extracted invoices** (`REVIEW_REQUIRED` / `FAILED`) leak into approved Finance/AP totals | MEDIUM | HIGH | **HIGH** | Enforce explicit DEX-9 release policy filter in RBI-2 (`APPROVED_ONLY` default); record excluded/review counts prominently in report header & reconciliation sheet. | Integration Lead |
| **RBI-R07** | Temporal / Accuracy | **Ambiguous dates, TZ drift, partial periods, or missing historical months** distort MoM/YoY comparisons | HIGH | HIGH | **HIGH** | Refuse ambiguous dates (reuse E5 rule); normalise to explicit reporting TZ; gap-free `dim_date` surfaces missing periods (`MISSING_SOURCE_PERIOD`) distinct from `0.00`; flag `PARTIAL_PERIOD` & `SIGN_CHANGE_BASE`. | RBI Data Architect |
| **RBI-R08** | Governance / AI | **KPI definition drift or AI-invented metrics** silently alter historical business numbers | MEDIUM | HIGH | **HIGH** | Immutable versioned `metric_id@version` & `template_version`; append-only snapshots; AI never activates KPIs or computes totals; restatements create new linked versions with explicit delta report. | Product / Analytics Lead |
| **RBI-R09** | Scope / Delivery | **Building all 8 templates simultaneously** causes stalled delivery & shallow half-working shells | HIGH | MEDIUM | **MEDIUM** | Enforce `WORKORA-DEV-001` Task M4: operationalise Wave 1 (**T8**, **T3**) only after RBI-8; keep others `SPEC_ONLY` and hidden from customer availability (`Task D6`). | Product Owner |
| **RBI-R10** | Performance | **Pure-stdlib Python OOM or slow latency** on large multi-table customer datasets (>250k–1M rows) | MEDIUM | HIGH | **MEDIUM** | Streaming readers, disk-spooled XLSX writer, bounded memory quotas; honest 100k-row initial cap; RBI-12 benchmark gate triggers DuckDB/Polars + Parquet escalation (ADR-RBI-003). | Platform Lead |
| **RBI-R11** | Commercial / Vendor | **BI platform lock-in or licensing mismatch** (Power BI / Tableau / customer embedding costs) | MEDIUM | MEDIUM | **MEDIUM** | Emit vendor-neutral `DashboardSpec` JSON (ADR-RBI-005); do not promise any BI platform until licensing, tenant access, and refresh SLAs are signed off (`WORKORA-TECH-001` §5.3). | Product Owner |
| **RBI-R12** | Operational / Recovery | **Incomplete backups & in-memory upstream state** (`DEF-003`, `DEF-006`) hinder crash recovery | MEDIUM | MEDIUM | **MEDIUM** | Extend `operations/backup.py` for `rbicp_*` (and `dex8cp_*` if approved) in RBI-11; keep report snapshots immutable on disk via `ArtifactRegistry`; attach SQLite metadata registry before multi-worker production. | Reliability Lead |
| **RBI-R13** | Upstream Dependency | **Live OCR binaries absent (`DEF-002`)** & unmeasured real-world invoice accuracy (`DEF-009`) limit scanned-PDF → T3 pipelines | HIGH | MEDIUM | **MEDIUM** | Document clearly that T3 accepts clean CSV/XLSX/digital-DEX-9 today; scanned-PDF feed remains gated on DEX pilot readiness (`DEF-002` + `DEF-009`). | DEX Lead |
| **RBI-R14** | Documentation / Alignment | **Missing `WORKORA-PRD-001` & duplicate `Workora - Product Idea.txt` / `WORKORA-OPS-001` SHA-256** create requirement ambiguity | HIGH | MEDIUM | **MEDIUM** | Escalated explicitly in RBI-0 report & `WORKORA-RBI-ARCHITECTURE-001.md` §2.1 & §12; resolve before locking pilot scope or external SLAs. | Product Owner |
| **RBI-R15** | Packaging / Security | **Undeclared `defusedxml` & absent `ruff`/`hypothesis`/`pip-audit` (`DEF-010`)** weaken reproducible CI & CVE visibility | LOW | MEDIUM | **LOW** | Declare optional extras & enable `pip-audit`, `ruff`, `hypothesis` once PyPI access is approved; keep `mypy --strict`, `flake8`, `bandit` gating every milestone. | Engineering Lead |
| **RBI-R16** | Business Logic | **Misleading aggregations of unit/stock snapshots** (summing headcount or inventory across months; mixing `kg` vs `lb`) | MEDIUM | HIGH | **HIGH** | Mandatory `additivity` classification (`SEMI_ADDITIVE` blocks `SUM` across time) + unit-consistency checks blocking mixed-unit sums without conversion factors. | RBI Metrics Lead |
| **RBI-R17** | Coupling / Maintenance | **RBI importing `services.document_extraction` internals** creates brittle cross-service coupling | LOW | MEDIUM | **LOW** | Consume DEX-9 purely via versioned `dex9.v1` file contract (`DELIVERY_MANIFEST.json`); promote `write_multisheet_xlsx` to shared `delivery/xlsx_writer.py` (ADR-RBI-004). | Principal Architect |

---

## 2. Monitoring & Review Cadence
- Review this register at the gate of **RBI-1** (decisions & scope), **RBI-7** (reconciliation & privacy controls), **RBI-9** (Wave-1 template sign-off), and **RBI-12** (scaling benchmarks & pilot go/no-go).
- Any newly discovered financial accuracy or fan-out defect is classified immediately as `HIGH` or `CRITICAL` and blocks release until covered by a regression test.
