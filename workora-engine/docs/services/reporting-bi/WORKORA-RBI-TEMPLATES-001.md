# WORKORA-RBI-TEMPLATES-001
## Reports & Business Intelligence (RBI) Engine — Template Catalogue & Configuration Architecture

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-0 (Architecture & Planning Baseline — **ZERO templates implemented yet**)  
**Version:** 1.0  
**Aligned With:** `WORKORA-TECH-001` §5.3, `WORKORA-DEV-001` Tasks D6, M3, M4

---

## 1. Template Philosophy & Readiness Rules

1. **Working solutions, not empty shells:** Per `WORKORA-TECH-001` §5.3, a template is a configurable, versioned reporting definition that Workora maps to customer data, binds to KPIs, validates, reconciles, and delivers as a completed report.
2. **Never advertise unimplemented templates:** Per `WORKORA-DEV-001` Task D6, a template carries an explicit `readiness_status` (`PLANNED`, `SPEC_ONLY`, `IN_DEVELOPMENT`, `PILOT_READY`, `PRODUCTION_READY`) and MUST NOT be exposed as an available production service until verified against representative datasets.
3. **Templates NEVER bypass quality validation:** Selecting a template cannot disable E3 file security, E4 schema checks, E7 data quality gates, Stage 7 cardinality/fan-out checks, or Stage 11 reconciliation invariants.
4. **Do NOT build all 8 simultaneously:** Per `WORKORA-DEV-001` Task M4, implement the catalogue contract first, then operationalise 1–2 priority templates based on verified data availability and customer demand.

---

## 2. Template Configuration Contract (`ReportTemplateSpec`)

Mirrors `WORKORA-TECH-001` §5.3 & `WORKORA-DEV-001` Task M3, aligning with future platform tables `service_templates` and `template_versions`:

| Field | Required | Description |
|---|---|---|
| `template_id` | Yes | Stable ID (e.g., `rbi_finance_profitability`) |
| `name` & `description` | Yes | Customer-facing title, questions answered, intended audience |
| `service_category` | Yes | `REPORTING_BI` (with optional sub-domain tag) |
| `version` | Yes | Immutable SemVer pinned onto every job execution (`template_version`) |
| `readiness_status` | Yes | Currently **`SPEC_ONLY`** for all 8 templates |
| `required_entities` | Yes | Entity slots, expected grain, mandatory canonical fields & types |
| `optional_entities` | Optional | Optional enrichments (e.g., budget/target file, FX table, product hierarchy) |
| `mapping_rules` | Yes | Expected column aliases feeding E4 `schema/mapping.py` (ambiguous mappings require approval) |
| `data_model_ref` | Yes | Pinned star/snowflake/flat model definition (`WORKORA-RBI-DATA-MODEL-001.md`) |
| `metric_bundle_refs` | Yes | Pinned list of `metric_id@version` definitions (`WORKORA-RBI-METRICS-001.md`) |
| `quality_gates` | Yes | Minimum completeness/validity thresholds, reconciliation tolerances, fan-out policy (`BLOCK`!) |
| `privacy_policy` | Yes | PII tags, field masking, minimum group k-anonymity threshold (critical for HR/CRM) |
| `visual_config` | Yes | Platform-independent `DashboardSpec` layout (pages, KPI cards, charts, filters, drill paths) |
| `output_profile` | Yes | Enabled formats (CSV, multi-sheet XLSX, JSON/JSONL, `ExecutiveSummarySpec`) |
| `known_limitations` | Yes | Honest disclosures (e.g., *"Excludes FX translation unless approved rate table supplied"*) |
| `validation_scenarios` | Yes | Mandatory synthetic + golden reconciliation test fixtures required before `PILOT_READY` |

---

## 3. Initial 8-Template Catalogue (ALL `SPEC_ONLY` — None Implemented)

### T1 — Executive & Management Dashboard (`rbi_executive_management`)
- **Primary questions:** How is the business performing overall across revenue, costs, margin, volume, and operational KPIs versus prior period and target?
- **Required inputs:** Summary transactional or pre-aggregated fact table (date, entity/unit, revenue, cost/expense). Optional: budget/target, headcount, customer summary.
- **Core KPIs:** Revenue, Gross Profit/Margin %, Operating Expense, Net Margin %, Period Growth (MoM/QoQ/YoY), Target vs. Actual Variance, Top Variance Drivers.
- **Upstream reuse:** Consumes T2/T3/T7 conformed outputs or E5 consolidated datasets.
- **Key limitations & edge cases:** High risk of inconsistent definitions across departments; partial-month comparisons; multi-entity eliminations (intercompany transactions) NOT automated unless explicitly flagged in inputs.
- **Recommended wave:** Wave 3 (after T2/T3 core metrics mature).

### T2 — Sales & Revenue Dashboard (`rbi_sales_revenue`)
- **Primary questions:** What are our sales trends, top products/customers/regions, discount/refund leakage, and period-over-period growth?
- **Required inputs:** Order/sales line items (`order_id`/`invoice_id`, `date`, `amount`, `quantity`, `currency`, `customer_id`, `product_id`). Optional: returns/credit notes, sales rep, target, region.
- **Core KPIs:** Gross Sales, Net Sales, Returns/Credits, Discounts, Average Order Value, Units Sold, Active Customers (`COUNT_DISTINCT`), Repeat Customer %, YoY/MoM Growth, Concentration (Top-10 share).
- **Upstream reuse:** E5 consolidated sales CSV/XLSX; optional DEX-9 invoice sales lines.
- **Key limitations & edge cases:** Order date vs. invoice date vs. cash date distinction; credit-note sign handling; M:N product-category attribution; mixed currencies without FX table.
- **Recommended wave:** **Wave 1/2 candidate.**

### T3 — Finance & Profitability Dashboard (`rbi_finance_profitability`)
- **Primary questions:** What are our revenues, costs, tax liabilities, supplier spend, invoice aging, and profitability by period, vendor, account, or cost centre?
- **Required inputs:** GL/journal or invoice header + line items (`txn_id`, `posting_date`, `account/category`, `amount`, `tax`, `currency`, `sign/type`). Optional: payments, vendor master, budget, FX table.
- **Core KPIs:** Revenue, COGS, Gross Margin %, OpEx, Tax Summary, AP/AR Totals, Aging Buckets (`0–30`, `31–60`, `61–90`, `90+`), Vendor Spend Concentration, Budget vs. Actual Variance.
- **Upstream reuse:** **Direct consumer of Service 2 DEX-9 bundles** (`invoice_summary`, `line_items`, `tax_details`, release-policy filtered!) + E5/E6 consolidated ledgers.
- **Key limitations & edge cases:** Must segregate `REVIEW_REQUIRED`/`FAILED` DEX-9 invoices; header-vs-line-vs-payment fan-out trap (`WORKORA-RBI-DATA-MODEL-001.md` §5.3); fiscal year boundaries; accrual vs. cash basis.
- **Recommended wave:** **Wave 1 candidate** (strong synergy with Service 2!).

### T4 — HR & Workforce Analytics (`rbi_hr_workforce`)
- **Primary questions:** How are headcount, turnover, hiring, tenure, absence, and overtime changing by department or location?
- **Required inputs:** Periodic employee snapshot (`snapshot_date`, `employee_id`, `department`, `location`, `status`, `hire_date`, `termination_date`). Optional: termination reason, absence/overtime hours, compensation bands.
- **Core KPIs:** Period-End Headcount (`SEMI_ADDITIVE`), Net Hires, Voluntary/Involuntary Turnover %, Retention %, Average Tenure, Absence Rate, Overtime Hours/Cost.
- **Upstream reuse:** E4/E5 standardisation (ID leading zeros preserved!).
- **Key limitations & edge cases:** **HIGH PII sensitivity** — mandatory `PII` field tagging, zero raw names/salaries in logs, and configurable **k-anonymity suppression** (e.g., suppress slice counts `< 5`) so individuals cannot be re-identified! Rehires and SCD-2 department transfers.
- **Recommended wave:** Wave 3 (requires privacy suppression module mature first).

### T5 — Customer & CRM Analytics (`rbi_customer_crm`)
- **Primary questions:** How healthy is our pipeline, conversion funnel, customer retention, churn, and cohort revenue?
- **Required inputs:** CRM opportunities/deals (`deal_id`, `customer_id`, `stage`, `created_date`, `close_date`, `amount`, `status`) and/or customer transactions. Optional: lead source, segment, ticket counts.
- **Core KPIs:** Pipeline Value, Weighted Pipeline, Win Rate %, Sales Cycle Days, New vs. Retained vs. Churned Customers, Cohort Retention, ARPU/LTV proxy (labelled explicitly as observed historical proxy, NOT predictive ML).
- **Upstream reuse:** E5/E6 deduplication critical (CRM exports frequently duplicate companies/contacts!).
- **Key limitations & edge cases:** High duplicate/fuzzy-match risk; PII contact fields; stage-history snapshots required for true historical funnel conversion.
- **Recommended wave:** Wave 3.

### T6 — Inventory & Supply Chain Dashboard (`rbi_inventory_supply_chain`)
- **Primary questions:** What stock is on hand, where are stockouts/overstocks/dead stock, and how reliably are suppliers delivering?
- **Required inputs:** Periodic inventory snapshots (`snapshot_date`, `sku`, `warehouse`, `qty_on_hand`, `unit_cost`) and movements/POs (`po_id`, `order_date`, `promised_date`, `received_date`, `qty_ordered`, `qty_received`).
- **Core KPIs:** Stock On Hand (`SEMI_ADDITIVE`), Stock Value, Stockout Rate, Inventory Turnover, Days Inventory Outstanding, Slow/Dead Stock Value, Supplier On-Time In-Full (OTIF %).
- **Upstream reuse:** E5 standardisation + DEX-9 supplier invoices where linked.
- **Key limitations & edge cases:** **Summing snapshots across months is invalid**; mixed units of measure (`each` vs. `case` vs. `kg`) MUST be blocked without conversion table; negative stock anomalies.
- **Recommended wave:** Wave 2/3.

### T7 — Operations & Productivity Dashboard (`rbi_operations_productivity`)
- **Primary questions:** Where are bottlenecks, backlog growth, SLA misses, and throughput fluctuations across teams or processes?
- **Required inputs:** Operational events/tickets/tasks (`item_id`, `created_at`, `completed_at`, `status`, `queue/team`, `sla_target_hours`, `rework_flag`). Optional: capacity hours.
- **Core KPIs:** Throughput, Open Backlog (`SEMI_ADDITIVE`), Mean/Median Cycle Time, SLA Attainment % (volume-weighted!), Rework/Defect Rate %, Utilisation (where capacity provided).
- **Upstream reuse:** E5/E6 event logs; timezone discipline critical for elapsed-hour SLAs!
- **Key limitations & edge cases:** Business-hours vs. 24/7 calendar SLA differences; outlier tickets skewing averages (report median/p90 alongside mean); open vs. closed cohort bias.
- **Recommended wave:** Wave 2.

### T8 — Data Quality & Reconciliation Report (`rbi_data_quality_reconciliation`)
- **Primary questions:** Is our underlying business data trustworthy, complete, duplicate-free, reconciled, and safe to report on?
- **Required inputs:** E7 quality reports, E6 dedup/reconciliation outputs, E3/E4 ingestion & schema drift reports, or DEX-6/DEX-9 exception logs.
- **Core KPIs:** Completeness %, Validity %, Consistency %, Uniqueness %, Duplicate Rate, Unmatched/Orphan Key Rate, Source-vs-Target Reconciliation Delta, Exception Counts by Severity & Dimension, Resolution Aging.
- **Upstream reuse:** **Highest immediate reuse (~80%)** — wraps existing E3–E7 & DEX-9 outputs with minimal new modelling!
- **Key limitations & edge cases:** Must clearly distinguish format validity from real-world accuracy (`WORKORA-ENGINE-001` / E7 rule); coverage % must be shown alongside quality score.
- **Recommended wave:** **Wave 1 (recommended first operationalised template)** — validates the full RBI pipeline end-to-end with the lowest risk and immediate internal + customer value!

---

## 4. Recommended Template Rollout Priority

| Wave | Templates | Rationale |
|---|---|---|
| **Wave 1 (Pilot)** | **T8** (Data Quality & Reconciliation) + **T3** (Finance & Profitability) | Directly consumes E5–E7 and DEX-9 outputs already built; proves both flat-table and multi-fact fan-out-safe financial modelling |
| **Wave 2** | **T2** (Sales & Revenue) + **T7** (Operations & Productivity) | Broad SMB demand; exercises time intelligence, cohorts, SLAs, and timezone handling |
| **Wave 3** | **T1** (Executive), **T6** (Inventory), **T4** (HR — post privacy suppression), **T5** (CRM — post E6 fuzzy tuning) | Higher privacy, cross-domain, or multi-snapshot complexity |
