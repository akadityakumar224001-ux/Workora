# RBI-4 — Metric & KPI Definition Engine Documentation & Report

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-4 (Implemented & Tested — **STOP before RBI-5**)  
**Runtime Baseline:** Python `3.14.2`, `dependencies = []` (pure stdlib)  
**Aligned With:** `WORKORA-ENGINE-001` v1.0, `WORKORA-RBI-METRICS-001.md`, `RBI4_BASELINE_ASSESSMENT.md`

---

## 1. Architecture Summary

Separates metric **definitions & governance** cleanly from `RBI-5` execution:
- **`metric_models.py`:** `MetricId` (`rmet_<32hex>`), `MetricDefinition`, `MetricInputBinding`, `MetricFilterGroup`/`Condition`, `MetricTimeSemantics`, `MetricCurrencySemantics`, `MetricPrecisionConfig`, `MetricDependencyRef`, `FormulaComplexityLimits`, `MetricAuditEntry`, `MetricValidationReport`.
- **`formula_ast.py`:** Safe recursive-descent parser & typed frozen AST (`LiteralNode`, `FieldRefNode`, `MetricRefNode`, `UnaryOpNode`, `BinaryOpNode`, `FunctionCallNode`). Zero `eval()`, `exec()`, `compile()`, SQL, imports, lambdas, dunders, or deep attribute traversal.
- **`metric_validation.py`:** `validate_metric_definition()`, `build_dependency_graph()`, `detect_metric_cycles()` (iterative 3-colour DFS), `find_affected_dependents()` (excludes self-cycle).
- **`metric_registry.py`:** Thread-safe `MetricRegistry` persisting atomically (`0o600` JSON) under `<workspace>/registry/reporting_metrics/` (auto-backed up by E10 `operations/backup.py`). Enforces tenant isolation, immutable approved versions, audit log, version diffing, and validated JSON export/import.
- **`metric_library.py`:** 26 illustrative `DRAFT` templates across `FINANCE` (8), `SALES` (6), `CUSTOMER` (4), `OPERATIONAL` (4), and `INVENTORY` (4) — all flagged `is_illustrative_template=True`.

---

## 2. Safe FormulaAST & Complexity Limits
- **Allowed arithmetic:** `+`, `-`, `*`, `/`, `%`, unary `-`.
- **Allowed comparisons & logic:** `==`, `!=`, `>`, `<`, `>=`, `<=`, `AND`, `OR`, `NOT`.
- **Allowed functions:** `SUM`, `COUNT`, `COUNT_DISTINCT`, `MIN`, `MAX`, `AVG`, `IF`, `CASE`, `COALESCE`, `NULLIF`, `METRIC(name[, version])`.
- **Blocked security patterns:** `__`, `import `, `exec(`, `eval(`, `compile(`, `open(`, `lambda`, `getattr`, `setattr`, `delattr`, `globals(`, `locals(`, `os.`, `sys.`, `subprocess`, `;`, `--`, `/*`, `*/`, SQL DDL/DML keywords, nested `a.b.c` attribute traversal, disallowed chars.
- **Default `FormulaComplexityLimits`:** `max_formula_length=2048`, `max_ast_depth=16`, `max_operators=64`, `max_filter_depth=6`, `max_dependency_depth=12`, `max_metric_references=16`.

---

## 3. Semantics, Validation & Governance Rules
- **Aggregation & Additivity:** Blocks `SUM` on `NON_ADDITIVE` metrics (`METRIC_FORMULA_INVALID`); warns on `AVERAGE` of `NON_ADDITIVE`.
- **RBI-3 Model Integration:** Rejects metrics bound to models with blocking issues, unapproved active relationships (`UNRESOLVED_RELATIONSHIP`), or `MANY_TO_MANY` without approved bridge (`JOIN_FANOUT_DETECTED`). Checks bound dataset names, column existence, numeric types for `SUM`, and filter field existence.
- **Currency & Time:** `CONVERT_VIA_FX_SOURCE` requires `fx_source_ref` (`FX_RATE_MISSING`); `SINGLE_CURRENCY_ASSERTED` requires ISO-4217 `source_currency` (`CURRENCY_MISMATCH`); period-bounded metrics without `date_field` emit warning; supports calendar & configurable fiscal-year calendars, inclusive/exclusive boundaries, and explicit `incomplete_period_policy`.
- **Null, Zero & Precision:** Explicit `NullHandlingPolicy` (`EXCLUDE`, `TREAT_AS_ZERO`, `ERROR`, `REVIEW_REQUIRED`, `PROPAGATE_NULL`), `ZeroDenominatorPolicy`, `intermediate_precision=28`, `presentation_scale=2`, and `RoundingMode`.
- **Lifecycle & Tenant Isolation:** `DRAFT`, `VALIDATING`, `REVIEW_REQUIRED`, `APPROVED` (immutable), `REJECTED`, `DEPRECATED` (returns transitive dependents!), `ARCHIVED`. `GLOBAL` vs `TENANT` scope enforces `ACCESS_VIOLATION` on cross-tenant reads.
- **Additive `ErrorCode`s (6, aligned with `WORKORA-RBI-ARCHITECTURE-001.md` §9.1):** `METRIC_CYCLE_DETECTED`, `METRIC_FORMULA_INVALID`, `METRIC_ZERO_DENOMINATOR`, `FX_RATE_MISSING`, `PARTIAL_PERIOD_UNAPPROVED`, `UNSAFE_EXPRESSION_REJECTED`.

---

## 4. Real Benchmark Results (Measured)
500-metric dependency chain (`kpi_000..kpi_499`), Python `3.14.2`:

| Operation | Measured Time (s) | Result | Peak `tracemalloc` (MB) |
|---|---:|---|---:|
| Parse 500 formulas | 0.0837 | 500 parsed | — |
| Build DAG + cycle check (500) | 0.0193 | 0 cycles | — |
| Validate first 100 metrics in chain | 1.1972 | 13 valid (`depth <= 12`), 87 blocked cleanly | 10.53 (overall) |

*(Reports Python heap via `tracemalloc`, not total OS process RSS.)*

---

## 5. Known Limitations & RBI-5 Integration Guide
1. **No metric execution in RBI-4:** Formulas are parsed into ASTs and validated only (`RBI-5` executes them using exact `Decimal`).
2. **File-backed single-process JSON registry** (`registry/reporting_metrics/`); audit log rewrites single `audit_log.json` atomically.
3. **Illustrative library `sales_growth_pct`:** Uses a placeholder same-period expression referencing `net_revenue` until `RBI-5` adds `PRIOR_PERIOD()` time-intelligence execution binding.
4. **No standalone external FX lookup** (only `fx_source_ref` governance check).
5. **RBI-5 integration contract:** Read approved `MetricDefinition` via `MetricRegistry.get_metric(metric_id, tenant_id=...)` (check `status == MetricStatus.APPROVED`), parse `metric.formula_expression` via `parse_formula()`, honour `input_bindings`, `filters`, `calculation_grain`, `time_semantics`, `currency_semantics`, `null_policy`, `zero_denominator_policy`, `precision`, and `dependencies` (evaluated in topological order from `build_dependency_graph()`).
