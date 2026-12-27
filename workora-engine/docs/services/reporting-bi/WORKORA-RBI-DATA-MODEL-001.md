# WORKORA-RBI-DATA-MODEL-001
## Reports & Business Intelligence (RBI) Engine — Analytical Data Modelling Specification

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-0 (Architecture & Planning Baseline — **NOT implemented**)  
**Version:** 1.0  
**Aligned With:** `WORKORA-RBI-ARCHITECTURE-001.md`, `WORKORA-ENGINE-001` v1.0, `WORKORA-TECH-001` §5.3

---

## 1. Purpose

Define a deterministic, engine-validated analytical data model specification that allows Workora to represent single-table and multi-table customer business data safely, enforce explicit table granularity, validate relationships, and **mathematically prevent join multiplication (fan-out)** from corrupting financial or operational totals.

---

## 2. Supported Model Topologies

| Topology | When to Use | Typical Examples | Guardrails |
|---|---|---|---|
| **Flat / Single-Table** | Simple one-file or pre-consolidated E5 outputs | Monthly sales export, Data Quality scorecard, DEX-9 invoice register | Explicit primary grain key + duplicate check required |
| **Star Schema** *(preferred default)* | Multi-table analytical datasets with clear events and lookup attributes | `fact_sales` + `dim_date`, `dim_customer`, `dim_product`, `dim_region` | Every dimension FK MUST resolve uniquely (1:N from dim → fact) |
| **Snowflake Schema** | Deep, normalised reference hierarchies where flattening adds bloat or obscures SCD | `dim_product` → `dim_category` → `dim_department` | Explicit chain cardinality check; flatten safely only after uniqueness verified |
| **Multi-Fact / Conformed Dimensions** | Combining multiple processes at **different grains** (e.g., orders vs. shipments vs. payments) | `fact_invoice_header` (invoice grain) + `fact_invoice_line` (line grain) + `fact_payment` (payment grain) | **NEVER join two facts directly on non-unique keys** — drill across via conformed dimensions after separate aggregation |
| **Bridge Table Pattern** | Legitimate many-to-many (M:N) associations | Customer-to-segment, invoice-to-cost-centre allocation, employee-to-project | Explicit allocation weight summing to `1.0000` (if financial totals are split) OR distinct-count-only policy |
| **Denormalised Export Layer** | Downstream CSV/XLSX flat-file delivery | Wide management sheet | Generated *from* validated model *after* reconciliation; never used as source of truth for joins |

---

## 3. Core Entity Specification

### 3.1 Entity Types
- **`FACT`**: Event, transaction, or periodic snapshot table carrying additive/semi-additive/non-additive measures and FKs to dimensions.
  - Subtypes: `TRANSACTION` (orders, invoices, payments), `PERIODIC_SNAPSHOT` (month-end inventory, HR headcount), `ACCUMULATING_SNAPSHOT` (order lifecycle milestones).
- **`DIMENSION`**: Descriptive entity used for filtering, grouping, and labelling (customers, products, vendors, employees, accounts, locations).
- **`DATE_DIMENSION`**: Generated canonical calendar/fiscal table (see §6).
- **`BRIDGE`**: Explicit M:N resolution entity with optional allocation weights.
- **`REFERENCE_FX`**: Versioned exchange-rate table (`rate_date`, `from_currency`, `to_currency`, `rate_type`, `rate: Decimal`, `source_ref`).

### 3.2 Entity Contract (`AnalyticalEntitySpec`)
Every entity declared in a model MUST specify:

| Field | Required | Description |
|---|---|---|
| `entity_id` | Yes | Stable snake_case identifier (e.g., `fact_invoice_line`) |
| `entity_type` | Yes | `FACT`, `DIMENSION`, `DATE_DIMENSION`, `BRIDGE`, `REFERENCE_FX` |
| `model_version` | Yes | Semantic version pinned per execution |
| `grain_description` | Yes | Plain-English statement of what **one row** represents (e.g., *"One line item on one approved supplier invoice"*) |
| `primary_key` | Yes | Ordered tuple of 1+ columns uniquely identifying one row (`composite` supported) |
| `surrogate_key` | Optional | Engine-generated deterministic key (`canonical_sha256` of normalised natural key + version) |
| `natural_business_key` | Optional | Customer-meaningful key (leading zeros preserved as string — never cast to int!) |
| `schema_binding` | Yes | Reference to validated E4/E5 source table + column types (`Decimal`, `ISO date`, `text`, `bool`, `int`) |
| `time_column` | For `FACT` | Canonical date/datetime column binding into `dim_date` |
| `currency_column` | If monetary | Explicit ISO-4217 column or declared single constant currency code |
| `null_key_policy` | Yes | `REJECT`, `ROUTE_TO_UNKNOWN_MEMBER`, or `QUARANTINE` |
| `classification_tags` | Yes | Field-level tags (`FINANCIAL`, `PII`, `CONFIDENTIAL`, `PUBLIC_AGGREGATE`) |
| `lineage_source_ids` | Yes | Traceable source file IDs, E5 consolidation ID, or DEX-9 package ID |

---

## 4. Keys, Identifiers & SCD (Slowly Changing Dimensions)

### 4.1 Key Discipline
- **Single & composite keys:** Composite keys MUST be stored as typed tuples (`("vendor_id", "invoice_number")`) — never naive concatenation without delimiter escaping (e.g., `"AB" + "1"` vs. `"A" + "B1"` collision bug!).
- **Leading-zero preservation:** Customer codes, invoice numbers, postal codes, GL accounts, SKU IDs, and employee IDs remain `STRING` (reusing E4 type-inference rule).
- **Unknown member convention:** Orphaned dimension FKs (when policy = `ROUTE_TO_UNKNOWN_MEMBER`) map to a sentinel row (`__UNKNOWN__`, `is_unknown_member = True`) rather than silently dropping fact rows from financial totals! Every routed count is recorded in the Quality & Reconciliation report.

### 4.2 Slowly Changing Dimension (SCD) Support
| SCD Strategy | Meaning | RBI Support Level |
|---|---|---|
| **Type 0 (Fixed)** | Attribute never changes | Supported in RBI-3 |
| **Type 1 (Overwrite)** | Latest attribute value applies to all history | Supported in RBI-3 (must warn in report footnotes that history reflects current attribute!) |
| **Type 2 (Effective-dated rows)** | Tracks history via `valid_from`, `valid_to`, `is_current` | Supported in RBI-4 via point-in-time range lookup (`fact.txn_date ∈ [valid_from, valid_to)`) — **overlapping intervals rejected as `MODEL_GRAIN_VIOLATION`** |
| **Type 3 (Previous value column)** | Single prior column (`prev_region`) | Supported naturally as regular dimension attributes |

---

## 5. Relationships, Cardinality Validation & Join-Multiplication Prevention

### 5.1 Relationship Contract (`RelationshipSpec`)
- `relationship_id`, `left_entity`, `right_entity`
- `left_keys` / `right_keys` (matched column tuples, identical canonical types)
- `declared_cardinality`: `ONE_TO_ONE` (`1:1`), `ONE_TO_MANY` (`1:N`), `MANY_TO_ONE` (`N:1`), `MANY_TO_MANY` (`M:N`)
- `join_policy`: `LEFT_KEEP_UNMATCHED` (default for facts → dims to prevent silent fact loss), `INNER_APPROVED`, or `FULL_RECONCILE`
- `on_missing_dim_key`: `ROUTE_TO_UNKNOWN_MEMBER` (default) | `FAIL_JOB` | `FLAG_EXCEPTION`
- `on_cardinality_mismatch`: `FAIL_JOB` (default) — never silently coerce `1:N` expectation into `M:N`
- `is_active`: boolean (resolves role-playing dates like `order_date` vs. `ship_date` vs. `invoice_date` cleanly)

### 5.2 Runtime Cardinality Validation (Mandatory Stage 7 Check)
Before ANY join executes, the engine MUST validate empirically against the actual data:
1. **Key uniqueness check:** Confirm the declared "1-side" key has `duplicate_count == 0` and `null_count == 0` (unless `null_key_policy` handles nulls before join).
2. **Orphan/referential integrity check:** Measure `% matched`, `unmatched_left_keys`, `unmatched_right_keys` (reuses `validation/` `REFERENTIAL_INTEGRITY` semantics).
3. **SCD-2 overlap check:** For temporal joins, confirm no key has overlapping `[valid_from, valid_to)` ranges.
4. **Type compatibility check:** Reject implicit `str` ↔ `int` joins that risk stripping leading zeros or failing on whitespace/case mismatch unless explicit normalisation is bound.

### 5.3 Concrete Join-Multiplication (Fan-Out) Trap & Prevention Rule

**Anti-pattern (BANNED):**
Suppose `fact_invoice_header` has 1 row: `(INV-001, total=1000.00)`.  
Suppose `fact_invoice_line` has 3 rows for `INV-001`: `(300.00, 500.00, 200.00)`.  
Suppose `fact_payment` has 2 partial payments for `INV-001`: `(400.00, 600.00)`.

A naive SQL/DataFrame join `header JOIN lines JOIN payments ON invoice_id` creates `3 × 2 = 6` rows:
- `SUM(header.total)` = **6,000.00** (6× inflation!)
- `SUM(line.amount)` = **2,000.00** (2× inflation!)
- `SUM(payment.amount)` = **3,000.00** (3× inflation!)

**Mandatory RBI Prevention Protocol:**
1. **Hard block on unsafe joins:** Any join where the **measure's owning entity** is on the "1-side" of a `1:N` or either side of an `M:N` join raises `JOIN_FANOUT_DETECTED` and halts unless handled by one of the approved patterns below.
2. **Pre-aggregate before join (default for multi-fact):** Aggregate `fact_invoice_line` to `invoice_id` grain (`SUM=1000.00`), aggregate `fact_payment` to `invoice_id` grain (`SUM=1000.00`), verify both are now `1:1` with `fact_invoice_header`, then join cleanly (`1` row: `total=1000.00, line_sum=1000.00, paid=1000.00`).
3. **Measure-grain binding:** Every metric declares its `owner_entity` (`fact_invoice_header` vs. `fact_invoice_line`). During Stage 9, measures are summed strictly on their owning grain *before* combining via conformed dimensions (`drill-across`).
4. **Weighted bridge allocation (for M:N):** A bridge table splitting a financial measure across segments MUST pass `SUM(allocation_weight) == Decimal("1.0000")` (within explicit tolerance, e.g., `0.0001` remainder assigned deterministically or flagged) per parent key.
5. **Post-join conservation invariant (Stage 11):**
   $$\text{post\_join\_row\_count} \stackrel{?}{=} \text{pre\_join\_fact\_row\_count}$$
   $$\sum \text{measure}_{\text{post-join}} \stackrel{?}{=} \sum \text{measure}_{\text{pre-join}}$$
   Any mismatch (even `Decimal("0.01")`) emits `KPI_RECONCILIATION_MISMATCH` and blocks `COMPLETED` status!

---

## 6. Canonical Date Dimension (`dim_date`) & Temporal Semantics

Every analytical model with a time axis generates a deterministic, gap-free `dim_date` spanning `[min_fact_date, max_fact_date]` extended to full calendar/fiscal year boundaries (plus explicit optional horizon for targets/budgets):

- **Attributes:** `date_key` (`YYYY-MM-DD`), `year`, `quarter`, `month`, `month_name`, `iso_year`, `iso_week`, `day_of_month`, `day_of_week`, `is_weekend`, `is_month_end`, `is_quarter_end`, `is_year_end`.
- **Fiscal calendar support:** Configurable `fiscal_year_start_month` (`1..12`), `fiscal_year`, `fiscal_quarter`, `fiscal_period` (`P01..P12` or `4-4-5` retail extension deferred).
- **Partial period flags:** `is_partial_period` (e.g., month-to-date snapshot ending on the 14th) computed from `as_of_date` so YoY/MoM comparisons do not falsely report `-53%` growth against a full prior month!
- **Timezone discipline:** All timestamps normalise to UTC or explicitly configured reporting timezone (no implicit host-locale timezone!). Date boundaries (`[start, end]` inclusive in reporting timezone) MUST be recorded in the manifest.
- **Role-playing dates:** Models with multiple dates (`order_date`, `invoice_date`, `due_date`, `payment_date`) define separate named relationship roles rather than duplicating ambiguous `date` columns.
- **Missing historical periods:** Gap-free `dim_date` surfaces missing months explicitly as `MISSING_SOURCE_PERIOD` (distinguished from observed `Decimal("0.00")`)!

---

## 7. Granularity & Additivity Classification

Every numeric measure MUST declare its additivity class so illegal roll-ups are refused automatically:

| Class | Meaning | Roll-up Rule | Examples |
|---|---|---|---|
| **`ADDITIVE`** | Valid to sum across ALL dimensions | `SUM` across time, entity, region | Revenue, cost, quantity sold, tax amount |
| **`SEMI_ADDITIVE`** | Valid across some dimensions, NOT across time | `LAST_VALUE` / `AVERAGE` across time; `SUM` across entities | Inventory on hand, bank balance, AR balance, HR headcount |
| **`NON_ADDITIVE`** | Cannot be summed across ANY dimension | Always recompute from base numerator/denominator or distinct set | Gross margin %, conversion rate, unit price, unique customer count, NPS |

Attempting to sum a `SEMI_ADDITIVE` stock snapshot across 12 months or average monthly `gross_margin_pct` values triggers `METRIC_FORMULA_INVALID` / non-additive validation warning.

---

## 8. Data Model Lineage & Provenance

Every output row in an aggregated table, report sheet, or `DashboardSpec` series preserves traceable lineage metadata back to source inputs:
- `model_id` & `model_version`
- `source_entity_ids` & `source_file_sha256`
- `upstream_job_ids` (e.g., E5 consolidation execution ID, DEX-9 package ID)
- `row_count_in`, `row_count_filtered`, `row_count_unknown_member`, `row_count_out`
- `applied_filters` & `reporting_period_bounds`
- `as_of_timestamp` & `generated_at`

Model definitions MUST contain zero raw customer records so fingerprints, schemas, and audit logs remain privacy-safe.
