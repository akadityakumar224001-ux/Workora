# WORKORA-RBI-TECH-DECISIONS-001
## Reports & Business Intelligence (RBI) Engine — Technology Evaluation & ADRs

**Service:** Service 03 — Reports & Business Intelligence (`ServiceCode.REPORTING_BI`)  
**Milestone:** RBI-0 (Architecture & Planning Baseline — **zero dependencies installed in RBI-0**)  
**Version:** 1.0  
**Aligned With:** `WORKORA-ENGINE-001` §4 ("Do not install every library at the beginning. Introduce dependencies only when the corresponding module is implemented."), `WORKORA-RBI-ARCHITECTURE-001.md`, `WORKORA-RBI-ROADMAP-001.md`

---

## 1. Current Environment Baseline (Verified)
- Python `3.14.2` (`requires-python = ">=3.12"`), Linux offline sandbox.
- `workora-engine/pyproject.toml` runtime `dependencies = []` (zero third-party runtime packages).
- Installed dev tools: `pytest`, `mypy` (`strict = true`), `flake8`, `bandit`.
- Absent: `pydantic`, `pandas`, `polars`, `duckdb`, `pyarrow`, `openpyxl`, `xlsxwriter`, `typer`, `ruff`, `hypothesis`, `pip-audit`.
- Host-only undeclared package: `defusedxml` (`DEF-010`).

---

## 2. Technology Evaluation Matrix

| Technology | Status in Workspace | Primary Need for RBI | Overlap with Existing Engine | Operational / Security Complexity | Recommendation (Now vs. Deferred) |
|---|---|---|---|---|---|
| **Python 3.12+ stdlib** (`csv`, `decimal`, `sqlite3`, `json`, `zipfile`, `hashlib`) | **Installed** | Core engine, exact `Decimal`, streaming CSV/JSONL, OOXML XLSX, safe AST evaluator | Baseline of entire repo | Lowest — zero supply-chain risk | **USE NOW (RBI-1..RBI-12)** |
| **Existing `core.logging` + `LocalStorageBackend` + `ArtifactRegistry`** | **Implemented** | Structured JSON logs, redaction, `0o700`/`0o600` atomic storage, immutable package versions | Exact fit | Zero added complexity | **REUSE AS-IS** |
| **Pydantic** | Absent | Runtime JSON/YAML contract & config validation | Overlaps handwritten frozen dataclasses + validators in `core/`/`schema/`/`dex*` | Low–Medium (Rust `pydantic-core` wheel on Python 3.14!) | **DEFER** unless API/FastAPI layer lands; avoid mixing two model systems mid-engine |
| **pandas** | Absent | General tabular transforms & joins | High overlap with E5/RBI pure-stdlib streaming for <=100k rows; weak exact-Decimal ergonomics (`float64` pitfalls!) | High RAM bloat (3–10× raw CSV size), C/NumPy wheel weight | **DO NOT ADOPT** as default (prefer Polars or DuckDB if columnar scale needed!) |
| **Polars** | Absent | Fast multi-threaded columnar ETL & joins (100k–10M+ rows) | Partial overlap with DuckDB; Rust `Decimal` support exists | Medium (native wheel, fast, strict schemas; check Python 3.14 wheel availability) | **DEFER until benchmark gate (RBI-12)** triggers >100k-row SLA gap |
| **DuckDB** | Absent | Embedded OLAP SQL joins, window functions, `DECIMAL`, Parquet/CSV streaming directly on disk (spills to disk!) | Solves heavy multi-fact aggregation & `MoM`/`YoY` windows cleanly | Medium (native binary + strict rule: **engine-generated parameterised queries ONLY — never customer SQL!**) | **PRIMARY ESCALATION CANDIDATE** after RBI-12 benchmark (prefer over pandas for OLAP!) |
| **SQLite** (stdlib `sqlite3`) | **Installed** | Persistent job/batch/snapshot/template metadata registry, local crash-safe index | Solves `DEF-003` (in-memory registries) with zero external packages | Low (single-file ACID WAL; avoid multi-writer network FS) | **USE FOR METADATA** when persistent registry milestone runs (not OLAP!) |
| **PostgreSQL** | Absent | Multi-user cloud platform metadata (`WORKORA-TECH-001` tables: `service_templates`, `template_versions`, jobs) | Replaces local SQLite in cloud deployment | High (server, ops, migrations, backups) | **DEFER to cloud platform phase** |
| **openpyxl** | Absent | Rich formatted Excel reports (charts, conditional formatting, formulas, styles) | Overlaps `delivery/xlsx_writer.py` for plain data sheets | Medium (RAM-heavy in write mode; read-only mode safe with `defusedxml`) | **DEFER** — use shared pure-stdlib `write_multisheet_xlsx` first; adopt `xlsxwriter`/`openpyxl` only if customer-facing native Excel charts/styling required |
| **xlsxwriter** | Absent | Fast write-only Excel with native charts, conditional formatting, rich layouts | Complements `write_multisheet_xlsx` (write-only, no reading) | Low (pure Python, constant-memory mode) | **PREFERRED FUTURE EXCEL WRITER** if styled/chart XLSX deliverables are approved |
| **Parquet (`pyarrow`)** | Absent | Compact typed columnar analytical snapshots & inter-stage cache (`DEF-007`) | Overlaps JSONL/CSV (but 5–10× smaller & typed!) | High wheel size (`pyarrow` heavy C++ lib; DuckDB includes built-in Parquet I/O!) | **DEFER** — if DuckDB is adopted later, prefer DuckDB's Parquet engine over standalone `pyarrow` |
| **pytest** | **Installed** | Unit, integration, E2E, security tests | Existing baseline (`243 passed`) | None | **USE NOW** |
| **Hypothesis** | Absent | Property-based tests (fan-out invariants, roll-up conservation, DSL fuzzing) | Complements golden tests | Low (dev-only) | **ADOPT IN DEV EXTRAS** once PyPI access is approved |
| **Ruff** | Absent | Fast linting/formatting (`[tool.ruff]` already configured in `pyproject.toml`!) | Overlaps `flake8` | Low (dev-only) | **ADOPT IN DEV EXTRAS** once PyPI access is approved; keep `flake8` until then |
| **mypy / Pyright** | `mypy` **Installed** | Strict static type checking (`strict = true` clean on 126 files) | `mypy` already enforced; no need to run two checkers | None | **KEEP `mypy --strict`** |
| **Typer** | Absent | Ergonomic CLI wrapper | Overlaps stdlib `argparse` already powering 16 commands in `cli/main.py` | Low | **DEFER** — keep `argparse` consistent with existing 16 CLI commands |
| **PDF rendering** (e.g., WeasyPrint / ReportLab) | Absent | Executive PDF summaries | New capability (`ExecutiveSummarySpec` JSON avoids lock-in) | High (system libs like Cairo/Pango for WeasyPrint) | **DEFER** pending customer PDF demand & licensing/system-lib check |
| **Power BI / Tableau / Web BI** | Absent | Interactive customer dashboards | `DashboardSpec` JSON keeps core decoupled | Very High (licensing, embedding, tenant auth, refresh infra) | **DEFER** per `WORKORA-TECH-001` §5.3 pending customer licensing & access model |

---

## 3. Architecture Decision Records (ADRs)

### ADR-RBI-001 — Keep Pure Python Stdlib (`dependencies = []`) Through RBI-1..RBI-11
- **Context:** Offline sandbox, existing 46,920 LOC engine runs cleanly with zero third-party runtime dependencies, strict `mypy`/`flake8`/`bandit`, and exact `Decimal` semantics.
- **Decision:** Implement RBI-1..RBI-11 using Python stdlib + existing Workora modules (`core`, `ingestion`, `schema`, `validation`, `exceptions`, `processing`, `delivery`, `storage`, `operations`).
- **Consequences:** Zero supply-chain bloat, immediate testability, deterministic `Decimal` math. Trade-off: slower throughput on >250k-row multi-table joins — addressed cleanly via ADR-RBI-003.

### ADR-RBI-002 — Use Constrained Declarative `FormulaAST` (Zero `eval`/`exec`/Customer SQL)
- **Context:** Business users and templates need flexible metrics (ratios, conditionals, YoY, variance), while untrusted configs or future AI-assisted drafts pose code-injection risks.
- **Decision:** Represent all KPI formulas and filters as a validated, depth-bounded AST with allowlisted operators and `Decimal` evaluation.
- **Consequences:** Eliminates arbitrary code execution and SQL injection completely; slightly constrains exotic ad-hoc expressions (add explicit safe operators via versioned engine releases instead).

### ADR-RBI-003 — Benchmark First; Prefer DuckDB Over pandas for Future Analytical Scaling
- **Context:** `WORKORA-ENGINE-001` §4 mentioned pandas/Polars, while RBI workloads are relational star-schema joins, window functions, and `DECIMAL` aggregations.
- **Decision:** Do NOT adopt pandas blindly (float64 hazards + RAM overhead). At RBI-12, run the benchmark matrix (§5). If stdlib breaches target SLAs, evaluate **DuckDB** (embedded disk-spilling OLAP with native `DECIMAL` & Parquet support, engine-generated parameterised SQL ONLY) and **Polars** head-to-head.
- **Consequences:** Prevents premature native-binary lock-in and avoids float precision bugs in financial reporting.

### ADR-RBI-004 — Promote `write_multisheet_xlsx` to Shared `delivery/xlsx_writer.py`
- **Context:** `services/document_extraction/dex9_writers.py` already ships a tested, disk-spooled, formula-safe, pure-stdlib multi-sheet OOXML XLSX writer.
- **Decision:** In RBI-8, promote it to `src/workora_engine/delivery/xlsx_writer.py` and keep a thin re-export in `dex9_writers.py` so RBI never imports `services.document_extraction` internals for Excel writing.
- **Consequences:** Zero duplication, clean modular boundary, zero breaking change to DEX-9.

### ADR-RBI-005 — Platform-Independent `DashboardSpec` JSON Layer
- **Context:** Customer dashboard delivery tech (web UI, Power BI, Tableau) is explicitly unresolved (`WORKORA-TECH-001` §5.3).
- **Decision:** Emit validated `DashboardSpec` JSON describing pages, KPI cards, chart bindings, filters, drill paths, and lineage IDs with zero vendor SDK imports.
- **Consequences:** Unblocks core RBI development immediately; keeps future UI/BI adapters swappable without touching business calculations.

### ADR-RBI-006 — Exact `Decimal` Mandatory for All Financial & Ratio Calculations
- **Context:** Binary floating-point causes penny drift (`0.1 + 0.2 = 0.30000000000000004`) that breaks reconciliation invariants.
- **Decision:** All currency, tax, margin, growth, allocation weight, and reconciliation checks use `decimal.Decimal` with explicit precision and rounding mode.
- **Consequences:** Slightly slower than C `float64`, completely eliminates rounding discrepancies vs. accounting ledgers.

---

## 4. Scaling Benchmark Plan (Gate for RBI-12 Before Adopting DuckDB/Polars/Parquet)

Measure on representative synthetic star schemas (1 fact table + `dim_date` + `dim_customer` + `dim_product` + 1:N multi-fact header/line/payment reconciliation + 15 KPIs + multi-sheet XLSX export):

| Dataset Tier | Fact Rows | Dimension Rows | Target Wall Time | Target Peak RSS | Current Status |
|---|---|---|---|---|---|
| Small | 10,000 | 1,000 | < 5 s | < 128 MB | **Unmeasured** (RBI-12) |
| Medium | 50,000 | 5,000 | < 20 s | < 256 MB | **Unmeasured** (RBI-12) |
| Standard Cap | 100,000 | 10,000 | < 60 s | < 512 MB | **Unmeasured** (RBI-12) |
| Escalation Probe A | 250,000 | 25,000 | Measure only | Measure only | **Unmeasured** (triggers DuckDB/Polars review) |
| Escalation Probe B | 1,000,000 | 50,000 | Measure only | Measure only | **Unmeasured** (expected to justify DuckDB + Parquet) |

**Escalation rule:** Adopt DuckDB or Polars + Parquet ONLY when measured RBI-12 benchmarks fail the agreed SLA or customer dataset sizes demonstrably exceed the 100k-row tier. Verify Python 3.14 wheel compatibility, licence terms, CVE scan (`pip-audit`), and deterministic `DECIMAL` parity against the stdlib reference engine before switching.
