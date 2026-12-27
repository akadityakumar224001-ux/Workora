# WORKORA-RBI-METRICS-001
## Reports & Business Intelligence (RBI) Engine — KPI & Business Metric Framework

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-0 (Architecture & Planning Baseline — **NOT implemented**)  
**Version:** 1.0  
**Aligned With:** `WORKORA-RBI-ARCHITECTURE-001.md`, `WORKORA-RBI-DATA-MODEL-001.md`, `WORKORA-DEV-001` Task M2

---

## 1. Core Design Guarantees

1. **Explicit & version-controlled:** Every KPI/metric has an immutable semantic version (`metric_id@version`). Changing a formula creates a new version; historical report snapshots remain bound to the version used when they ran.
2. **Exact financial arithmetic:** All monetary and ratio math uses `decimal.Decimal` with explicit context precision and rounding mode (`ROUND_HALF_UP` or `ROUND_HALF_EVEN`, configurable; default pending owner sign-off in `WORKORA-RBI-ARCHITECTURE-001.md` §12). Binary `float` is forbidden for financial metrics.
3. **Zero AI-invented or silent KPIs:** No LLM, heuristic, or template fallback may invent, alter, or activate a KPI formula without explicit Workora analyst / customer sign-off recorded in version history.
4. **Zero arbitrary code execution:** Metric definitions use a declarative, allowlisted expression AST — never Python `eval()`, `exec()`, lambdas, Jinja expressions, Excel formulas, or raw SQL strings.
5. **No fake completeness:** Missing inputs, missing historical periods, partial periods, mixed currencies without approved FX rates, and zero denominators produce explicit typed status flags — never silently coerced to `0` unless explicitly configured.

---

## 2. Formal Metric Definition Contract (`MetricDefinition`)

Every metric MUST define the following contract fields:

| # | Field | Type / Format | Required | Description |
|---|---|---|---|---|
| 1 | `metric_id` | snake_case ID | Yes | Globally stable identifier (e.g., `gross_margin_pct`) |
| 2 | `version` | SemVer (`1.0.0`) | Yes | Immutable definition version |
| 3 | `display_name` | string | Yes | Customer-facing label |
| 4 | `description` | string | Yes | Plain-English business meaning, inclusions, and exclusions |
| 5 | `domain` | enum | Yes | `DESCRIPTIVE`, `DIAGNOSTIC`, `FINANCIAL`, `SALES`, `OPERATIONS`, `WORKFORCE`, `INVENTORY`, `CUSTOMER`, `DATA_QUALITY` |
| 6 | `owner_entity` | `entity_id` | Yes | Base table whose grain governs aggregation (prevents fan-out!) |
| 7 | `input_fields` | tuple of refs | Yes | Required canonical `(entity_id, column_name)` fields |
| 8 | `depends_on_metrics` | tuple of IDs | Optional | Upstream `metric_id@version` refs (DAG-validated; cycles rejected!) |
| 9 | `formula` | `FormulaAST` | Yes | Declarative expression tree (see §4) |
| 10 | `filters` | tuple of predicates | Optional | Explicit declarative inclusion/exclusion rules (e.g., `status IN ('APPROVED', 'POSTED')`) |
| 11 | `aggregation_type` | enum | Yes | `SUM`, `AVG`, `MIN`, `MAX`, `COUNT`, `COUNT_DISTINCT`, `WEIGHTED_AVG`, `LAST_VALUE`, `DERIVED_RATIO` |
| 12 | `additivity` | enum | Yes | `ADDITIVE`, `SEMI_ADDITIVE`, `NON_ADDITIVE` (per `WORKORA-RBI-DATA-MODEL-001.md` §7) |
| 13 | `granularity_constraints` | spec | Yes | Allowed group-by dimensions & forbidden roll-ups (e.g., cannot sum headcount across time) |
| 14 | `currency_policy` | spec | Conditional | Single currency code, `PER_CURRENCY_GROUP`, `CONVERT_VIA_FX_TABLE`, or `UNITLESS` |
| 15 | `date_basis` | spec | Yes | Active role-playing date (e.g., `invoice_date`, `payment_date`, `order_date`) + calendar/fiscal convention |
| 16 | `null_policy` | enum | Yes | `PROPAGATE_NULL`, `SKIP_NULL_IN_AGG`, `FAIL_ON_NULL`, `TREAT_AS_ZERO_APPROVED` |
| 17 | `zero_denominator_policy` | enum | Yes | `RETURN_NULL_WITH_FLAG` (default), `RETURN_ZERO_APPROVED`, `FAIL_METRIC`, `NOT_APPLICABLE` |
| 18 | `rounding_spec` | spec | Yes | Decimal scale (e.g., `2` for currency, `4` for rates) + rounding mode (`ROUND_HALF_UP` / `ROUND_HALF_EVEN`) |
| 19 | `display_unit` | enum | Yes | `CURRENCY`, `PERCENTAGE`, `RATIO`, `COUNT`, `DAYS`, `HOURS`, `UNITS`, `SCORE` |
| 20 | `validation_rules` | tuple | Yes | Bounds (e.g., margin `[-500%, 100%]`), reconciliation pairing, expected sign |
| 21 | `owner` & `approval_status` | metadata | Yes | `DRAFT` / `PENDING_APPROVAL` / `APPROVED` / `DEPRECATED`, owner role, effective date |

---

## 3. Supported Metric & Calculation Patterns

| Pattern | Example | Calculation Rule & Safeguard |
|---|---|---|
| **Simple Aggregation** | Total Revenue, Total Tax, Units Sold | `SUM(amount)` on `owner_entity` after approved filters |
| **Conditional Aggregation** | Overdue AR, Refund Amount, Active Customers | `SUM(CASE WHEN condition THEN field ELSE 0 END)` using declarative predicates |
| **Distinct Count** | Unique Customers, Active SKUs | Exact set count at declared group grain (`NON_ADDITIVE` across groups!) |
| **Simple Ratio** | Average Order Value, Cost per Unit | `SUM(numerator) / SUM(denominator)` — NEVER average of row-level ratios! |
| **Percentage** | Gross Margin %, Return Rate %, On-Time % | `(num / denom) * 100` with explicit zero-denom & rounding scale |
| **Weighted Average** | Weighted Avg Discount, Avg Unit Cost | `SUM(value * weight) / SUM(weight)` — guards against unweighted average distortion |
| **Period-over-Period (`MoM`, `QoQ`, `YoY`)** | Revenue MoM %, YoY Growth | Compares aligned full periods via `dim_date`; flags `PARTIAL_PERIOD` or `MISSING_PRIOR_PERIOD` |
| **Growth Rate** | `((current - prior) / abs(prior)) * 100` | Explicit policy for negative prior basis (e.g., net loss → profit flips are flagged `SIGN_CHANGE_BASE`, never misleading `%`) |
| **Running Total (YTD / Cumulative)** | YTD Revenue, Cumulative Cash Flow | Ordered partition accumulation on gap-free `dim_date` |
| **Moving Average** | 3-Month / 7-Day Rolling Avg | Explicit window `N`; emits `INSUFFICIENT_WINDOW` when fewer than `N` complete periods exist |
| **Target vs. Actual** | Budget vs. Actual Revenue | Joins pre-aggregated Actual and Target at conformed grain (zero fan-out!) |
| **Variance (Abs & %)** | Budget Variance = `Actual - Target` | Declares polarity (`HIGHER_IS_BETTER` vs. `LOWER_IS_BETTER` for costs/defects) |

---

## 4. Safe Constrained Expression DSL (`FormulaAST`)

### 4.1 Design Rules
Metrics are authored as structured JSON/YAML AST trees (or parsed from a tiny deterministic grammar into that AST) containing ONLY allowlisted nodes:
- **Literals:** `Decimal` string literals (`"100"` — never binary float literals), `str`, `bool`, `None`.
- **Field / Metric refs:** `FieldRef(entity, column)` and `MetricRef(metric_id, version)`.
- **Arithmetic ops:** `ADD`, `SUB`, `MUL`, `DIV` (safe zero-denom handler), `ABS`, `NEG`, `MIN`, `MAX`, `ROUND`, `COALESCE`.
- **Comparisons & logic:** `EQ`, `NE`, `LT`, `LE`, `GT`, `GE`, `IN`, `IS_NULL`, `AND`, `OR`, `NOT`, `COND` (if/then/else).
- **Aggregations:** `SUM`, `AVG`, `MIN`, `MAX`, `COUNT`, `COUNT_DISTINCT`, `WEIGHTED_AVG`, `LAST_VALUE`.
- **Time-intelligence ops:** `PRIOR_PERIOD(metric, granularity, lag)`, `YTD(metric)`, `ROLLING(metric, window, fn)`.

### 4.2 Explicitly Rejected Constructs (`UNSAFE_EXPRESSION_REJECTED`)
- Python calls, imports, attribute lookups (`.__class__`, `.__dict__`), comprehensions, lambdas, f-strings.
- Raw SQL keywords / subqueries / semicolons.
- Unbounded regexes, recursion, or expressions exceeding configured AST depth/node limits (e.g., `max_depth = 16`, `max_nodes = 128`).
- Circular metric dependencies (`A → B → A`), detected via topological sort (`METRIC_CYCLE_DETECTED`).

---

## 5. Multi-Currency & Mixed-Unit Safety

1. **Zero implicit FX conversion:** Summing `USD 1,000 + EUR 800` without an explicit approved policy raises `FX_RATE_MISSING` / `CURRENCY_MISMATCH`.
2. **Three legal modes:**
   - `SINGLE_CURRENCY_ASSERTED` — verify every row matches the declared ISO-4217 code.
   - `PER_CURRENCY_GROUP` — compute and report each currency separately (never blended).
   - `CONVERT_VIA_FX_TABLE` — join an approved versioned `REFERENCE_FX` table on `(txn_date_or_period_end, from_currency, to_currency, rate_type)` using `Decimal` multiplication; flag missing dates (`FX_RATE_MISSING`) and record FX table hash in the report manifest!
3. **Unit consistency:** Quantities in mixed units (`kg` vs. `lb`, `box` vs. `each`) MUST NOT be summed without an approved conversion factor table.

---

## 6. Analytics Domains & Illustrative Core KPI Catalogue (Examples Only — Activated via Templates)

| Domain | Representative Metrics (Recomputed on Exact Grain) | Critical Caveats |
|---|---|---|
| **Descriptive** | Record counts, totals, distributions, min/max/median/percentiles, share-of-total | Separate `NULL` vs. `0`; state full vs. sampled |
| **Diagnostic** | Period variances, contribution-to-change, Pareto/top-N concentration, anomaly flags | Correlation ≠ causation; require operator narrative review |
| **Financial** | Gross/Net Revenue, COGS, Gross Profit & Margin %, Operating Expense, EBITDA proxy, AP/AR Totals, Aging Buckets, Tax Collected/Paid, DSO/DPO | Exclude drafts/cancelled/unapproved DEX-9 records unless policy opts in; preserve credit-note signs |
| **Sales** | Bookings, Invoiced Sales, Average Order Value, Refund/Return Rate, Discount %, YoY/MoM Growth, Sales by Rep/Region/SKU | Distinguish order date vs. invoice date vs. cash date |
| **Operations** | Throughput, Cycle Time, On-Time Delivery %, SLA Attainment %, Backlog, Defect/Rework Rate | Weight SLA/on-time by volume, never average daily %s |
| **Workforce / HR** | Period-end Headcount (`SEMI_ADDITIVE`), Voluntary/Involuntary Turnover %, Absence Rate, Overtime Hours & Cost, Tenure | Enforce k-anonymity minimum cell size on sensitive slices |
| **Inventory** | Stock On Hand (`SEMI_ADDITIVE`), Stockout Rate, Inventory Turnover, Days Inventory Outstanding, Dead/Slow Stock Value | Reconcile snapshot timestamps; avoid summing snapshots across months |
| **Data Quality** | Completeness %, Validity %, Duplicate Rate, Unmatched/Orphan FK %, Reconciliation Variance, Exception Counts by Severity | Reuse E7 `compute_quality_scorecard` & E6 stats directly |

---

## 7. Metric Result & Explanation Contract (`MetricResult`)

Every computed KPI emits a self-documenting record:
- `metric_id`, `metric_version`, `period_key`, `slice_dimensions`
- `value: Decimal | None` (plus canonical formatted string respecting `rounding_spec`)
- `currency` / `unit`
- `status`: `VALID` | `PARTIAL_PERIOD` | `MISSING_PRIOR_PERIOD` | `NULL_INPUT` | `ZERO_DENOMINATOR` | `INSUFFICIENT_WINDOW` | `SIGN_CHANGE_BASE` | `EXCLUDED_LOW_COUNT_PRIVACY` | `RECONCILIATION_FAILED`
- `source_row_count`, `null_input_count`, `excluded_row_count`
- `lineage_ref` (model version, input SHA-256, filter hash)
- `reconciliation_check_passed: bool`
