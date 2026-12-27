# WORKORA — ENGINE IMPLEMENTATION PLAN

**Document ID:** WORKORA-ENGINE-PLAN-001  
**Date:** 2026-12-27  
**Status:** Draft for architectural review (aligned to `WORKORA-ENGINE-001` v1.0 approved baseline)  
**Target component:** Standalone, platform-independent Python processing engine (`workora-engine/`)  
**Architecture style:** Modular monolith (no microservices, Kubernetes, Redis, or complex cloud infrastructure)  
**Current phase:** E0 (Assessment) → E1 (Package Foundation) + minimal E2 (Core models, errors, config, logging, storage interfaces, CLI)

---

## 0. Document Inventory & Requirements Reconciliation

### 0.1 Source documents inspected

All files inside `/workspaces/Workora/Workora/` were inspected and read in full (original files remain untouched):

| File | Document ID & Title | Declared Status | Bytes / Lines | SHA-256 (prefix) | Notes |
|---|---|---|---|---|---|
| `WORKORA-ENGINE-001 - Core Engine Architecture & Reliability Specification` | `WORKORA-ENGINE-001` v1.0 — Core Engine Architecture & Reliability Specification | **Approved architecture baseline** | 24,934 / 924 | `377d167ae2d7` | No file extension (Markdown content). Primary authority for engine architecture. |
| `WORKORA-TECH-001 - Technical Architecture & System Design.txt` | `WORKORA-TECH-001` v1.0 — Technical Architecture & System Design | Proposed architecture baseline | 63,605 / 2,435 | `6e0741cdb10c` | Full-stack platform + processing worker design. |
| `WORKORA-DEV-001 - Implementation Blueprint & Development Tasks.txt` | `WORKORA-DEV-001` v1.0 — Implementation Blueprint & Development Tasks | Proposed V1 development baseline | 39,741 / 1,809 | `52965fece547` | Platform-first sprint blueprint and AI execution protocol. |
| `Workora - Product Idea.txt` | `WORKORA-PRD-001` v1.0 — Customer Request & Quotation Journey | Product specification | 53,042 / 2,005 | `1bbbe883421e` | Filename does not include `WORKORA-PRD-001`. |
| `WORKORA-OPS-001 - Internal Operating Model & Service Delivery.txt` | **Duplicate of `WORKORA-PRD-001`** | — | 53,042 / 2,005 | `1bbbe883421e` | **Byte-for-byte identical** to `Workora - Product Idea.txt`. Actual OPS-001 content is missing from the workspace. |
| `New Text Document - Copy.txt` | Empty file | — | 0 / 0 | `e3b0c44298fc` | Empty placeholder; no requirements content. |

Also inspected: `/workspaces/Workora/README.md` (2 lines, product summary).

### 0.2 Conflicts identified & reconciliation policy

Where documents conflict, the latest **explicitly approved** baseline (`WORKORA-ENGINE-001` v1.0, reinforced by the master initialization mandate) governs the initial Python engine foundation. Unresolved cross-document items are preserved for review rather than silently overwritten.

| # | Conflict / Gap | Conflicting Sources | Resolution Applied for Now | Status |
|---|---|---|---|---|
| C1 | **Existing Next.js repository assumed vs. actual empty workspace** | PRD-001 §23, TECH-001 §1.4, DEV-001 §3 assume Next.js 16.4.6 / React 19.2.4 / TypeScript 5.8.2 / Playwright 1.65.1 exist. Actual repo has only `README.md` and untracked `Workora/`. | Proceed with standalone Python engine under `workora-engine/` without fabricating a Next.js app. | **Open — confirm if Next.js repo lives elsewhere** |
| C2 | **Build order: Platform-first vs. Engine-first** | DEV-001 §2.2 & TECH-001 §26 sequence website/auth/DB/requests before the Data Processing Engine (Phase 6 / Milestone K). ENGINE-001 §1 & §25 + user mandate prioritize the shared Python engine first. | Follow approved `WORKORA-ENGINE-001` + user mandate: build standalone engine first, platform-independent. | **Resolved for initial scope; confirm platform roadmap** |
| C3 | **Python folder layout** | TECH-001 §4.2 & DEV-001 §5 place code in `processing/` (`common/`, `engines/`, `worker/`). ENGINE-001 §5 specifies standalone `workora-engine/` (`src/workora_engine/...`). | Use `workora-engine/` per approved ENGINE-001 §5. Avoids any future `src/` collision if Next.js is added at repo root later. | **Resolved for engine; confirm monorepo vs. multi-repo** |
| C4 | **Job lifecycle states differ** | ENGINE-001 §6 defines 14 states (`CREATED`, `VALIDATING_INPUT`, `INPUT_REJECTED`, `READY`, `QUEUED`, `RUNNING`, `PAUSED`, `RETRY_PENDING`, `PARTIALLY_COMPLETED`, `COMPLETED`, `COMPLETED_WITH_WARNINGS`, `FAILED`, `CANCELLED`, `EXPIRED`). TECH-001 §9.3 defines 10 states (`CREATED`, `QUEUED`, `CLAIMED`, `RUNNING`, `RETRY_WAIT`, `FAILED`, `CANCELLED`, `VALIDATING_OUTPUT`, `QUALITY_REVIEW_REQUIRED`, `COMPLETED`). | Implement ENGINE-001's 14 states in `core/status.py`. Document mapping and gaps (`CLAIMED`, `VALIDATING_OUTPUT`, `QUALITY_REVIEW_REQUIRED`, `RETRY_WAIT` vs. `RETRY_PENDING`) in §8. | **Unresolved — reconcile before worker integration** |
| C5 | **Error taxonomy granularity** | ENGINE-001 §10 defines 5 categories (`INPUT`, `DATA`, `PROCESSING`, `INFRASTRUCTURE`, `SECURITY`). TECH-001 §15.1 defines 14 flat error codes (including platform-level `AUTHENTICATION_ERROR`, `AUTHORIZATION_ERROR`). | Implement ENGINE-001's 5 categories as the primary taxonomy + fine-grained engine `ErrorCode` values mapped cleanly to TECH-001 codes (§7). Omit web-auth codes from the engine core until worker integration. | **Reconciled via mapping; verify before API integration** |
| C6 | **Initial metadata & storage backend** | ENGINE-001 §4 & §19 specify local filesystem + SQLite first (PostgreSQL + object storage later). TECH-001 §7.1 & DEV-001 §8 specify PostgreSQL + private object storage. | Define provider-neutral interfaces (`StorageBackend`, `MetadataStore`) for local/SQLite first and PostgreSQL/object storage later. | **Reconciled via abstraction** |
| C7 | **Quality outcome naming** | ENGINE-001 §13 uses `PASS`, `PASS_WITH_WARNINGS`, `REVIEW_REQUIRED`, `FAIL`. TECH-001 §10.2 uses `PASS`, `WARNING`, `FAIL`, `REVIEW_REQUIRED`, `NOT_APPLICABLE`. | Use ENGINE-001's 4 states for job/dataset-level quality outcomes (`QualityStatus`), and record `ValidationRuleStatus` (`NOT_APPLICABLE`, etc.) as a separate decision when E7 is implemented. | **Open for E7 confirmation** |
| C8 | **Supported initial input formats** | ENGINE-001 §7 & §23 emphasize Excel and CSV. TECH-001 §5.1 & DEV-001 §16 also list XLS, TSV, JSON. PRD-001 §7.2 mentions ZIP archives. | Start E3 with XLSX + CSV (safest, highest priority), then add TSV and JSON explicitly. Defer legacy binary XLS and ZIP ingestion until security assessment and approval. | **Open — confirm E3 format scope** |
| C9 | **Missing `WORKORA-OPS-001` content** | DEV-001 §1.1 requires reading `WORKORA-OPS-001`. The file in `Workora/` is an exact copy of `WORKORA-PRD-001`. | Flag as missing; do not invent operating procedures or SLA commitments. | **Open — user must supply actual OPS-001** |
| C10 | **Config format vs. installed packages** | ENGINE-001 §4 lists `YAML / JSON with schema validation` and §5 shows `*.yaml`. Current environment does not have `PyYAML` inside the `pytest` venv and has no `pydantic`, `typer`, or `ruff`. | Foundation uses strict stdlib JSON configuration (`config/*.json`) with explicit validation; YAML support deferred until `PyYAML` dependency is approved and pinned in a single project venv. | **Open — approve dependency install step** |
| C11 | **`core/exceptions.py` vs. `exceptions/` package naming** | ENGINE-001 §5 lists both `core/exceptions.py` (runtime errors) and `exceptions/` (data-quality exception records & reports). | Valid in Python (distinct module paths), but clarify convention: runtime errors end in `Error` (`WorkoraError`, `InputError`); business/data-quality records live in `exceptions/` (e.g., `DataException`, `ExceptionReport`). | **Design clarification recorded** |

---

## 1. Requirements Summary

### 1.1 Business & product goals
- **Company:** Workora — managed business services company (*"We handle the work behind your business."*).
- **Customer contract:** Customers describe *what* they need and submit files; Workora handles *how* to process, validate, handle exceptions, and deliver verified business outcomes. Customers must never need to install Python, configure automation tools, write code, or manage workflows.
- **Initial three launch services (internal codes per `WORKORA-TECH-001` §1.2):**
  1. `DATA_PROCESSING` — Data Processing & Consolidation (**first implementation priority**).
  2. `DOCUMENT_EXTRACTION` — PDF & Invoice Extraction (deferred; optional reconciliation add-on must remain separately quoted).
  3. `REPORTING_BI` — Reports & Business Intelligence (deferred; 8-template catalogue defined in PRD/TECH).
- **Explicit V1 exclusions:** Business Workflow Automation, self-service automation builders, mandatory n8n, autonomous AI approvals/pricing/commitments, customer-facing code editors, Gmail/Outlook/Slack live integrations at initial launch, Kubernetes, microservices, custom model training.

### 1.2 Engine functional requirements (Phase 1 scope — Shared Core + Data Processing)
1. Platform-independent Python execution via CLI and programmatic Python API.
2. Unique job identifiers, execution identifiers, and traceable lifecycle transitions.
3. Untrusted file ingestion with content-signature detection, SHA-256 hashing, size/archive limits, encoding validation, password/corruption detection, and metadata recording.
4. Excel (empty/hidden sheets, merged cells, cached formula caveats, zero macro execution) and CSV (encoding, delimiter/quoting, jagged rows, blank lines, no silent drops) readers.
5. Schema discovery, profiling, explicit/aliased/customer-approved mapping (no silent AI overrides), schema-change detection.
6. Standardisation (dates, decimals/currency, text trimming, casing, identifiers, nulls), configurable transformations, multi-file/multi-sheet consolidation, deduplication, conflicting-record detection.
7. Exact decimal arithmetic for financial values (never binary float assumptions).
8. Record-count reconciliation (input = accepted + rejected, adjusted deterministically by documented dedup/filter rules) and quality outcomes.
9. First-class, business-readable exception records and configurable review thresholds.
10. Atomic staged output generation (XLSX, CSV, JSON, summary, exception report, execution manifest) with reopen/re-verify integrity checks.
11. Checkpointing, selective bounded retries (exponential backoff + jitter), idempotency / duplicate-run protection.
12. Provider-neutral storage and metadata interfaces (local filesystem + SQLite initially; object storage + PostgreSQL later).

### 1.3 Non-functional requirements
- **Reliability:** Zero silent record loss, zero silent default substitution, no partial outputs presented as completed deliverables, deterministic execution for identical inputs + config.
- **Security & privacy:** Untrusted input assumption, path traversal rejection, zero macro/script execution, zero unsafe deserialisation, isolated temp working directories, secret hygiene, redacted structured logging, malware-scan gate prior to production customer data, explicit customer authorisation before any external AI API receives data.
- **Maintainability:** Strict type annotations, small testable functions, explicit data contracts, modular monolith boundaries, Ruff + static typing + pytest + property/security/regression testing.
- **Honesty:** Benchmarks before SLA/performance claims; no unexecuted test claims; no premature production-readiness declarations.

---

## 2. Existing Workspace Assessment

### 2.1 Directory & Git state (inspected 2026-12-27)
- **Root:** `/workspaces/Workora`
- **Git repository:** Initialized, branch `main` tracking `origin/main`, single commit `7870d02 Initial commit`.
- **Tracked files:** `README.md` (237 bytes, 2 lines).
- **Untracked files:** `Workora/` directory containing the 6 documentation files listed in §0.1.
- **Existing code / config / tests:** None. No `pyproject.toml`, `requirements*.txt`, `package.json`, `tsconfig.json`, `.gitignore`, `.env.example`, Python modules, Next.js files, or test suites exist.
- **Secrets check:** No `.env` files or credentials exist in the workspace.

### 2.2 Runtime & installed tooling environment
- **OS:** Linux (codespace container).
- **Python:** CPython `3.14.2` at `/usr/local/python/current/bin/python3`, `pip 26.2.2`.
- **Installed Python packages (system env):** Jupyter stack plus `PyYAML 6.0.3`, `jsonschema 4.26.0`, `python-dateutil 3.0.0`, `defusedxml 0.7.1`, `charset-normalizer 3.5.2`, `psutil 7.2.2`, `typing_extensions 4.16.0`, `requests 2.34.2`, `httpx 0.28.1` (no `pydantic`, `typer`, `pandas`, `polars`, `openpyxl`, `pyarrow`, `hypothesis`).
- **Isolated QA tools in `/usr/local/py-utils/bin/` (all Python 3.14.2):**
  - `pytest 9.2.0` (note: isolated venv does **not** include `PyYAML` or system site-packages)
  - `mypy 2.4.0` (compiled)
  - `bandit 1.9.4`
  - `flake8 7.4.1`
  - `black`, `pylint`, `pydocstyle`
  - **Not installed:** `ruff`, `pyright`, `hypothesis`

### 2.3 Location recommendation
- **Recommended engine root:** `/workspaces/Workora/workora-engine/`
- **Justification:** Matches `WORKORA-ENGINE-001` §5 directly, leaves `/workspaces/Workora/Workora/` untouched, avoids overwriting root `README.md`, and keeps repository root free for future coexistence with a Next.js platform (`src/app/...`) without colliding on `src/`. Can also be split into its own Git repository later with zero refactoring.
- **No duplicate project created:** Workspace has no existing Python or Node project.

---

## 3. Proposed Python Project Structure

Incremental target structure under `/workspaces/Workora/workora-engine/` (aligned to `WORKORA-ENGINE-001` §5). Only **marked `[FOUNDATION]`** files are created in this initial session; all others wait for their assigned milestone.

```text
workora-engine/
├── pyproject.toml                   [FOUNDATION] Packaging, tool configs (ruff/mypy/pytest/flake8)
├── README.md                        [FOUNDATION] Developer guide, commands, scope, limitations
├── .gitignore                       [FOUNDATION] Python/venv/temp/secrets/output ignores
├── .env.example                     [FOUNDATION] Placeholder-only env variable names
├── config/
│   ├── engine.json                  [FOUNDATION] Default engine & logging config (JSON, stdlib-validated)
│   └── limits.json                  [FOUNDATION] Default file, record, archive & execution limits
├── src/
│   └── workora_engine/
│       ├── __init__.py              [FOUNDATION] Package exports & version
│       ├── __main__.py              [FOUNDATION] Supports `python -m workora_engine`
│       ├── core/
│       │   ├── __init__.py          [FOUNDATION]
│       │   ├── version.py           [FOUNDATION] Engine & schema version constants
│       │   ├── status.py            [FOUNDATION] JobStatus, QualityStatus, ExceptionSeverity, transitions
│       │   ├── exceptions.py        [FOUNDATION] ErrorCategory, ErrorCode, WorkoraError hierarchy
│       │   ├── models.py            [FOUNDATION] Type-safe JobId, ExecutionId, InputFileRef, JobRecord, Manifest
│       │   ├── config.py            [FOUNDATION] Strict validated config loader (JSON; YAML deferred)
│       │   ├── logging.py           [FOUNDATION] Structured JSON logger, context fields, secret redaction
│       │   └── security.py          [FOUNDATION] Safe filename/path validation, traversal checks, temp dir helper
│       ├── storage/
│       │   ├── __init__.py          [FOUNDATION]
│       │   └── interfaces.py        [FOUNDATION] StorageBackend & MetadataStore Protocols/ABCs
│       │   ├── local.py             [E3/E9]      Local filesystem backend (atomic writes, isolated dirs)
│       │   └── metadata.py          [E9]         SQLite metadata repository (WAL mode, backup helper)
│       ├── cli/
│       │   ├── __init__.py          [FOUNDATION]
│       │   └── main.py              [FOUNDATION] Minimal CLI (`version`, `validate-config`, `status-info`)
│       ├── ingestion/               [E3]         detector, validators, readers (csv/xlsx), metadata, hashing
│       ├── processing/              [E5/E9]      orchestrator, pipeline, checkpoints, execution, resource_manager
│       ├── validation/              [E6/E7]      framework, schema, records, reconciliation, quality
│       ├── exceptions/              [E7]         Data-quality exception records: manager, classifier, reports
│       ├── delivery/                [E8]         csv, excel, parquet, manifest, integrity
│       └── services/
│           ├── data_processing/     [E4–E8]      pipeline, schema_mapping, standardisation, consolidation,
│           │                                     deduplication, transformations, reconciliation
│           ├── document_extraction/ [DEFERRED]   PDF/OCR & invoice extraction
│           └── reporting/           [DEFERRED]   KPI & BI reporting engine
├── tests/
│   ├── unit/                        [FOUNDATION] Core models, status, errors, config, logging, security, CLI, interfaces
│   ├── integration/                 [E3–E9]
│   ├── regression/                  [E10]
│   ├── performance/                 [E10]
│   ├── security/                    [FOUNDATION+] Foundation path-traversal/config tests + E10 malicious file suite
│   └── fixtures/                    [E3+]        Synthetic test fixtures only (never real customer data)
├── examples/data_processing/        [E5+]
├── scripts/                         [E10+]
└── docs/
    └── architecture.md              [FOUNDATION] Concise developer architecture & conventions note
    ├── error-handling.md            [E7/E9]
    ├── security.md                  [E10]
    └── operations.md                [E11]
```

**Design note:** Do not create empty placeholder modules for future milestones (`ingestion/`, `processing/`, `services/`, etc.) until those milestones begin.

---

## 4. Shared Core Architecture

Six-layer logical architecture per `WORKORA-ENGINE-001` §3:

```text
Layer A: Interface & Execution (CLI / Python API / future worker adapter)
   ↓
Layer B: Shared Core (core models, errors, config, logging, security, ingestion,
         schema discovery, validation, data exceptions, reconciliation, delivery)
   ↓
Layer C: Service Engines (data_processing first; document_extraction & reporting later)
   ↓
Layer D: Execution Infrastructure (job lifecycle, checkpoints, retries, temp dirs, limits)
   ↓
Layer E: Quality & Verification (counts, decimal totals, integrity checks, quality sign-off)
   ↓
Layer F: Delivery (atomic staged XLSX/CSV/JSON, summary, exception report, manifest)
```

### Foundation invariants
- **Strict module direction:** `core/` imports only Python stdlib. `storage/interfaces.py` imports only `core/` + stdlib. `cli/` calls `core/` (and later `processing/`). `services/` never depend on `cli/` or web framework code.
- **Immutability & type safety:** Core identifiers (`JobId`, `ExecutionId`), references (`InputFileRef`, `OutputArtifactRef`), and configuration dataclasses use `frozen=True, slots=True` and validate invariants on construction.
- **Zero hidden global state:** Configs, loggers, storage backends, and metadata stores are explicitly passed into callers.
- **Deterministic identifiers & hashes:** `JobId` (`job_<uuid4 hex>` or `UUID` string, validated pattern) and `ExecutionId` (`exec_<uuid4 hex>`) generated explicitly; input/config fingerprints use SHA-256 over canonical JSON / raw file bytes.
- **Safe failure boundary:** Internal exceptions carry both a technical diagnostic message (for internal logs only) and a sanitised `customer_message` (safe to show customers — zero paths, stack traces, or secrets).

---

## 5. Data Processing Engine Architecture (Milestones E3–E8 — Planned)

Not implemented in this foundation session. Target 12-stage deterministic pipeline per `WORKORA-ENGINE-001` §9:

1. **Input registration** — assign internal IDs, copy/stage into isolated job workspace, record immutable metadata & SHA-256.
2. **File validation** — size/count/total-size checks, magic-byte/content-type inspection (OOXML zip structure validation without trusting extension), encoding probe, corruption/password detection, duplicate-upload fingerprint check, archive-bomb limits.
3. **Schema discovery** — inspect sheets/tables, column names, duplicate headers, inferred types, null %, distinct counts, date/numeric patterns, identifier candidates.
4. **Schema mapping** — exact match → configured aliases → customer-approved explicit mapping → flagged suggestions for operator review (never silently override approved mappings).
5. **Standardisation** — explicit rules for trimming, case, Unicode normalisation, regional date parsing, decimal/currency parsing (using `decimal.Decimal` — never binary `float`), null tokens, identifier string preservation (preventing leading-zero loss).
6. **Transformation** — declarative, validated rules (filter, derive, lookup/map, group/aggregate, join) — never `eval()` / `exec()` / arbitrary Python from configs.
7. **Consolidation** — align schemas across files/sheets, inject mandatory traceability columns (`_source_file_id`, `_source_sheet`, `_source_row_number`), track schema drift.
8. **Deduplication** — explicit key/exact/fuzzy-flag rules; separate *exact duplicates* (dropped or retained per config, counted) from *conflicting duplicates* (same key, differing values → escalated to `exceptions/` for review, never silently overwritten).
9. **Reconciliation** — verify record-count invariant (`input_rows == accepted_rows + rejected_rows + deduped_rows`), numeric/financial `Decimal` control totals per source vs. consolidated output, cross-source comparisons where configured.
10. **Output validation** — threshold evaluation (max error %, required-field completeness), file reopen & structural inspection, formula-injection sanitisation check for spreadsheet exports.
11. **Report generation** — produce data quality summary, human-readable exception report (CSV/XLSX/JSON), processing summary, execution manifest with hashes & effective config snapshot.
12. **Delivery preparation** — verify hashes, atomic publish from staging to output location, record final `JobStatus` & `QualityStatus`, trigger cleanup of abandoned temp files.

---

## 6. Dependencies and Their Justification

**Policy (`WORKORA-ENGINE-001` §4 & approval rules):** Introduce dependencies incrementally only when the corresponding module is implemented. Verify license, maintenance, security advisories, Python 3.14 wheel availability, and pin exact versions in a lockfile (`requirements.lock` or `uv.lock`) at install time. Do **not** fabricate version pins before verifying against PyPI.

### 6.1 Foundation (implemented now — E1/minimal E2)
- **Runtime dependencies:** **None** (Python standard library only: `dataclasses`, `enum`, `json`, `logging`, `argparse`, `pathlib`, `re`, `hashlib`, `datetime`, `decimal`, `uuid`, `tempfile`, `typing`, `os`).
  - *Justification:* Zero supply-chain risk, works cleanly in offline sandbox and across Python 3.12–3.14 without conflicting venvs, enforces clean core boundaries.
- **Dev tools executed in current environment:** `pytest 9.2.0`, `mypy 2.4.0`, `flake8 7.4.1`, `bandit 1.9.4` (pre-installed in `/usr/local/py-utils/bin/`).

### 6.2 Planned future dependencies (require approval & pinning before install)

| Dependency | Target Milestone | Purpose | Justification / Risk Notes |
|---|---|---|---|
| `pydantic` (v2) | E2 enhancement / E4 | Declarative schema & config validation | Evaluate whether stdlib validation becomes cumbersome; check Python 3.14 compiled wheels (`pydantic-core`). |
| `PyYAML` | E2 enhancement | YAML configuration support (`*.yaml`) | Optional if YAML config files are required alongside JSON; always use `yaml.safe_load()` only. |
| `ruff` | E1/E2 tooling | Fast linter & formatter (replaces flake8/black overlap) | Mandate in ENGINE-001 §4; not currently installed in sandbox. |
| `typer` | E3+ | Ergonomic CLI over `argparse` | Optional upgrade once CLI commands expand beyond basic inspection. |
| `openpyxl` | E3 | XLSX reading (`read_only=True`, `data_only` awareness) and writing | Standard pure-Python Excel library; pair with `defusedxml` against XML entity/billion-laughs attacks. |
| `defusedxml` | E3 | Harden XML parsing inside OOXML/XLSX files | Mitigates XXE / entity-expansion attacks in untrusted Excel files. |
| `charset-normalizer` | E3 | CSV character-encoding detection | Safer fallback when UTF-8 / UTF-8-SIG decoding fails; deterministic confidence reporting. |
| `pandas` and/or `polars` | E5 | Tabular transformation & large-dataset processing | Benchmark first before committing to both; avoid dual-library bloat unless measured wins justify it. |
| `pyarrow` | E8 | Parquet columnar intermediate/output storage | Add only when large-dataset staging/delivery benchmarks require Parquet. |
| `hypothesis` | E6/E10 | Property-based testing (reconciliation, dedup determinism) | Explicitly listed in ENGINE-001 §4 & §21. |
| `pip-audit` (dev) | E10 | Dependency vulnerability scanning | Explicitly required by ENGINE-001 §18. |
| `pypdf`/`pdfplumber`/OCR | Deferred (L) | Document extraction engine | Out of scope for Phase 1. |
| `fastapi` | Deferred (platform) | Optional HTTP worker API if needed | Out of scope for Phase 1. |

**Note on legacy `.xls`:** `xlrd` v2+ handles `.xls` only; legacy binary OLE2 files carry higher parser risk and should require explicit approval before inclusion.

---

## 7. Error and Exception Taxonomy

### 7.1 Runtime error hierarchy (`src/workora_engine/core/exceptions.py`)

Five primary categories per `WORKORA-ENGINE-001` §10, mapped to `WORKORA-TECH-001` §15.1 codes:

| Engine `ErrorCategory` | Engine Subclass | Engine `ErrorCode` values | Retryable? | Mapped `WORKORA-TECH-001` §15.1 Code |
|---|---|---|---|---|
| `INPUT` | `InputError` | `UNSUPPORTED_FORMAT`, `CORRUPTED_FILE`, `INVALID_CSV_STRUCTURE`, `EMPTY_FILE`, `MISSING_REQUIRED_COLUMNS`, `UNREADABLE_FILE`, `PASSWORD_PROTECTED_FILE`, `FILE_LIMIT_EXCEEDED`, `INVALID_ENCODING` | **No** | `UNSUPPORTED_FORMAT` / `VALIDATION_ERROR` / `FILE_UPLOAD_ERROR` |
| `DATA` | `DataError` | `INVALID_DATE`, `INVALID_NUMERIC`, `MISSING_MANDATORY_FIELD`, `CONFLICTING_RECORDS`, `INVALID_IDENTIFIER`, `UNEXPECTED_DATA_TYPE`, `RECONCILIATION_MISMATCH`, `QUALITY_THRESHOLD_EXCEEDED` | **No** | `BUSINESS_RULE_FAILURE` / `VALIDATION_ERROR` |
| `PROCESSING` | `ProcessingError` | `CONFIGURATION_ERROR`, `TRANSFORMATION_ERROR`, `INVALID_STATE_TRANSITION`, `CHECKPOINT_ERROR`, `RESOURCE_LIMIT_EXCEEDED`, `TIMEOUT_ERROR`, `DUPLICATE_EXECUTION`, `OUTPUT_VALIDATION_ERROR`, `UNEXPECTED_ERROR` | Only `TIMEOUT_ERROR` (bounded) or explicit transient subclass | `CONFIGURATION_ERROR` / `PROCESSING_ERROR` / `TIMEOUT_ERROR` / `UNKNOWN_ERROR` |
| `INFRASTRUCTURE` | `InfrastructureError` | `DISK_FULL`, `PERMISSION_DENIED`, `STORAGE_UNAVAILABLE`, `DATABASE_UNAVAILABLE`, `PROCESS_INTERRUPTED` | **Yes** (except `PERMISSION_DENIED`, `DISK_FULL` without remediation) | `STORAGE_ERROR` / `DATABASE_ERROR` / `EXTERNAL_PROVIDER_ERROR` |
| `SECURITY` | `SecurityError` | `MALICIOUS_FILE_DETECTED`, `INVALID_FILE_SIGNATURE`, `PATH_TRAVERSAL_DETECTED`, `ARCHIVE_BOMB_DETECTED`, `ACCESS_VIOLATION`, `UNSAFE_CONFIGURATION` | **No** (alert & halt) | `FILE_SECURITY_ERROR` / `AUTHORIZATION_ERROR` |

Every `WorkoraError` carries: `category`, `code`, `message` (internal technical detail), `customer_message` (safe, sanitised text), `retryable: bool` (explicitly enforced, derived conservatively from code), `stage`, `job_id`, `execution_id`, `details` (redacted metadata dict).

### 7.2 Business / data-quality exceptions (`src/workora_engine/exceptions/` — Milestone E7)
Distinct from Python runtime errors: a record-level validation failure (e.g., bad date on row 42 of `sales.csv`) is captured as a structured **exception record** (not swallowed, not crashing the whole batch unless threshold exceeded):
- `exception_id`, `job_id`, `execution_id`, `source_file`, `sheet_or_record_ref`, `field_or_column`, `original_value` (subject to access controls / PII masking policy), `category`, `description`, `severity` (`INFO` | `WARNING` | `ERROR` | `CRITICAL`), `suggested_resolution`, `resolution_status`.

---

## 8. Job Lifecycle

### 8.1 Engine states (per `WORKORA-ENGINE-001` §6 — implemented in `core/status.py`)

```text
CREATED ──► VALIDATING_INPUT ──┬──► INPUT_REJECTED (terminal)
                               └──► READY ──► QUEUED ──► RUNNING
                                                            │
      ┌──────────────┬───────────────┬──────────────────────┼───────────────┐
      ▼              ▼               ▼                      ▼               ▼
   PAUSED      RETRY_PENDING   PARTIALLY_COMPLETED      COMPLETED   COMPLETED_WITH_WARNINGS
      │              │               │                                      
      └──► QUEUED    └──► QUEUED     └──► (terminal or manual resume/reprocess)
      └──► CANCELLED
                                       Also reachable from active states:
                                       FAILED (terminal), CANCELLED (terminal), EXPIRED (terminal)
```

- **Terminal states:** `INPUT_REJECTED`, `COMPLETED`, `COMPLETED_WITH_WARNINGS`, `FAILED`, `CANCELLED`, `EXPIRED`. (`PARTIALLY_COMPLETED` requires explicit operator disposition or new linked execution — never auto-presented as `COMPLETED`.)
- **Enforcement:** `validate_transition(current, target)` raises `ProcessingError(INVALID_STATE_TRANSITION)` on illegal jumps (e.g., `FAILED → COMPLETED`, `INPUT_REJECTED → RUNNING`, `COMPLETED → RUNNING`).
- **Required job record fields:** `job_id`, `execution_id`, `service_code`, `pipeline_version`, `config_version`, `config_fingerprint`, `created_at`, `started_at`, `completed_at`, `input_files` (refs + SHA-256), `status`, `current_stage`, `completed_stages`, `failed_stages`, `retry_count`, `duration_ms`, `resource_usage`, `output_artifacts`, `quality_status`, `error_summary`, `parent_job_id` (for deliberate reprocessing).

### 8.2 Cross-document reconciliation with `WORKORA-TECH-001` §9.3

| `WORKORA-ENGINE-001` State | `WORKORA-TECH-001` State | Notes |
|---|---|---|
| `CREATED` | `CREATED` | Exact match |
| `QUEUED` | `QUEUED` | Exact match |
| `READY` / `VALIDATING_INPUT` / `INPUT_REJECTED` | *(not listed)* | Engine pre-flight validation before queue |
| *(sub-state of `RUNNING` / worker layer)* | `CLAIMED` | Reconcile when platform worker queue is built |
| `RUNNING` | `RUNNING` | Exact match |
| *(stage inside `RUNNING`)* | `VALIDATING_OUTPUT` | Modeled as `current_stage="output_validation"` until reconciled |
| `RETRY_PENDING` | `RETRY_WAIT` | **Naming mismatch** — standardize in worker adapter contract |
| `COMPLETED_WITH_WARNINGS` / `PARTIALLY_COMPLETED` | `QUALITY_REVIEW_REQUIRED` | Reconcile mapping (`QualityStatus.REVIEW_REQUIRED`) |
| `COMPLETED` | `COMPLETED` | Means processing + automated validation finished, NOT customer delivery approval |
| `FAILED`, `CANCELLED` | `FAILED`, `CANCELLED` | Exact match |
| `PAUSED`, `EXPIRED` | *(not listed)* | Engine operational states |

---

## 9. Logging and Observability

- **Format:** Single-line structured JSON logs (JSONL) emitted via Python's stdlib `logging`.
- **Mandatory fields per event:** `timestamp` (UTC ISO-8601), `level`, `logger`, `message`, `component`, plus optional correlation context (`job_id`, `execution_id`, `stage`, `error_code`, `duration_ms`).
- **Sensitive-data redaction:** Formatter recursively redacts dict keys matching sensitive patterns (`password`, `passwd`, `secret`, `token`, `api_key`, `apikey`, `authorization`, `credential`, `private_key`, `access_key`, `session`, `cookie`) and masks bearer/credential-like strings. Never log raw file contents or full customer records.
- **Separation:** Operational diagnostic logs remain internal; customer-facing summaries/exception reports are generated separately with sanitised descriptions.
- **Metrics to capture (from E5/E9 onward):** total/succeeded/failed jobs, stage duration, retry count, peak RSS memory (`psutil` optional), temp disk usage, input/output/rejected/duplicate counts, exception rates, output validation failures.

---

## 10. Storage and Execution Design

- **Provider-neutral abstractions (`src/workora_engine/storage/interfaces.py`):**
  - `StorageBackend` (`Protocol` / ABC): `save_input`, `retrieve_input`, `save_intermediate`, `retrieve_intermediate`, `publish_output`, `delete_temporary`, `generate_reference`, `exists`.
  - `MetadataStore` (`Protocol` / ABC): `save_job`, `get_job`, `record_transition`, `record_execution_event`, `find_by_fingerprint`.
- **Initial local implementation (E3/E9):**
  - Isolated per-execution directories: `<workspace_root>/<job_id>/<execution_id>/{input,work,staging,output}/` with `0o700` permissions on Unix.
  - Internal generated filenames (e.g., `<file_id>.<safe_ext>`) — never customer-supplied paths.
  - Atomic writes: write temp file in same filesystem → `flush()` + `os.fsync()` → reopen/validate → `os.replace()`.
  - SQLite metadata store with `PRAGMA journal_mode=WAL;`, `PRAGMA foreign_keys=ON;`, busy timeout, explicit transaction boundaries, and verified `.backup()` snapshots.
- **Future cloud swap (no engine logic changes):** S3/GCS/Azure Blob implementing `StorageBackend` (private bucket, short-lived signed downloads) + PostgreSQL implementing `MetadataStore` (with `FOR UPDATE SKIP LOCKED` job claiming).
- **Idempotency:** Composite key = `(input_fingerprints_sorted, pipeline_version, config_fingerprint)`. Re-runs never append to or overwrite approved deliverables; deliberate reprocessing spawns a new `execution_id` linked to `parent_job_id`.

---

## 11. Security Controls

1. **Untrusted input posture:** Validate existence, size, total batch size, file count, magic bytes/file signature, archive expansion ratio & entry count (zip-bomb defense, reject symlinks and `..` entries inside ZIP/OOXML), encoding, corruption, and password protection before parsing.
2. **Path traversal protection (`core/security.py`):** Reject absolute paths, NUL bytes, `..` traversal segments, symlink escapes, and enforce `resolved_path.is_relative_to(base_dir)`. Sanitise display filenames separately from generated internal storage keys.
3. **No code or macro execution:** Never execute `.xlsm` macros, embedded OLE objects, external workbook links, shell commands built from input data, `eval()`, `exec()`, or `pickle` / `yaml.load()`.
4. **XML / OOXML hardening:** Parse XML via `defusedxml` when reading XLSX/OOXML (E3) to mitigate XXE / billion-laughs.
5. **Spreadsheet formula-injection protection (E8):** Neutralise or flag leading `=`, `+`, `-`, `@`, `\t`, `\r` in untrusted text cells when exporting CSV/XLSX deliverables, per documented policy (preserving numeric values typed explicitly as numbers).
6. **Resource limits (`config/limits.json`):** Enforce max single file size, max total input size, max file count, max archive decompressed size/ratio/entries/nesting depth, max rows per batch, max temp storage, execution timeout, max retry attempts, and max error threshold.
7. **Secrets & privacy:** Zero secrets in source code; `.env.example` contains placeholders only; redacted logs; least-privilege directory permissions (`0o700`); no real customer data in tests or dev fixtures; no customer data sent to external AI providers without explicit authorisation and privacy-term review.
8. **Pre-production security gate:** Integrate malware scanning (e.g., ClamAV or cloud equivalent) and dependency vulnerability scanning (`pip-audit`) before processing any real customer uploads.

---

## 12. Testing Strategy

- **Framework:** `pytest` (+ `Hypothesis` property tests in E6/E10).
- **Test layers:**
  - *Unit:* models, ID validation, state transitions, error taxonomy, config validation, log redaction, path traversal, CLI, storage interface contract checks. (Starts in foundation.)
  - *Integration (E3–E9):* multi-file ingestion, full pipeline, SQLite metadata persistence, checkpoint resume, simulated disk/storage failures, deliberate reprocessing.
  - *Regression (E10):* anonymized historical edge cases and every fixed bug gets a permanent test.
  - *Security (Foundation+ / E10):* spoofed extensions, malformed files, path traversal, symlink escape, zip bombs, XXE payloads, formula injection, macro-enabled workbooks, unsafe config values, secret redaction.
  - *Property-based (E6/E10):* record-count reconciliation invariant, deduplication determinism, standardisation idempotency, repeat-execution duplicate prevention.
  - *Performance (E10):* small (1k rows), medium (100k rows), large (1M+ benchmark target — not a guaranteed SLA), wide schemas (100+ cols), many-file batches, peak RSS and runtime profiling.
- **Dirty-data mandate:** Never certify using only clean sample files; include jagged CSVs, BOM/Latin-1/Windows-1252 encodings, merged Excel cells, uncached formulas, empty/hidden sheets, mixed dates, conflicting duplicate keys, missing required columns, and financial rounding cases.

---

## 13. Performance Strategy

- Measure first with repeatable benchmark scripts before choosing heavier libraries or guaranteeing SLAs.
- **CSV:** Streaming/chunked processing (`chunk_size` configurable) to bound peak RAM.
- **Excel:** `openpyxl(..., read_only=True)` for reading and `write_only=True` for large exports; enforce Excel row limit (1,048,576 rows including header) and automatically route/recommend CSV or Parquet when exceeded.
- **Tabular engine selection:** Benchmark pure-stdlib / Pandas / Polars on representative Workora datasets in E5/E10 before committing.
- **Temp storage & concurrency:** Configurable temp quota + sequential execution initially (avoid unbounded thread/process pools); fail cleanly with `RESOURCE_LIMIT_EXCEEDED` instead of crashing via OOM.
- **Target note:** The `1 million records` figure in `WORKORA-TECH-001` §5.1 is strictly a *benchmark target*, not an unconditional guarantee.

---

## 14. Recovery and Retry Strategy

- **Selective retries only:** Retry transient `INFRASTRUCTURE` failures (`STORAGE_UNAVAILABLE`, `DATABASE_UNAVAILABLE`, `PROCESS_INTERRUPTED`) and explicit transient timeouts. **Never** auto-retry `INPUT`, `DATA`, `SECURITY`, or deterministic `PROCESSING` errors (`CONFIGURATION_ERROR`, `INVALID_STATE_TRANSITION`, etc.).
- **Backoff policy:** Bounded exponential backoff with jitter: `delay = min(max_delay, base_delay * 2**(attempt - 1)) * jitter`, capped by `max_retries` and total retry window in config.
- **Checkpointing (E9):**
  - Atomic checkpoint writes (`tmp → fsync → os.replace`).
  - Bound each checkpoint to `(job_id, execution_id, stage, input_fingerprints, pipeline_version, config_fingerprint)`.
  - Verify hashes & dependency compatibility before resume; refuse stale checkpoints and restart from earliest safe stage.
  - Record every resume/recovery event in execution metadata.
- **Interrupted jobs & cleanup:** On startup/maintenance, detect stale `RUNNING` jobs (heartbeat timeout), transition safely, purge abandoned temp directories past retention, and keep partial outputs strictly isolated from approved deliverables.
- **Backup & restore (E11):** Automated SQLite `.backup()` verification + documented restoration drill before pilot customer data is accepted.

---

## 15. Implementation Milestones

Aligned to `WORKORA-ENGINE-001` §25. Advance only after passing each milestone's tests and acceptance review.

| Milestone | Deliverable | Status | Key Outputs |
|---|---|---|---|
| **E0** | Repository, docs & environment assessment | **Completed** | Full doc audit, conflict table, tool inventory, `WORKORA-ENGINE-IMPLEMENTATION-PLAN.md` |
| **E1** | Python package foundation | **Completed** | `workora-engine/` skeleton, `pyproject.toml`, configs, `.gitignore`, `.env.example`, CLI |
| **E2** | Shared core models, errors, config, logging, security & storage interfaces | **Completed (stdlib JSON)** | `core/*`, `storage/interfaces.py`, redacted structured logging (`_SafeStreamHandler`) |
| **E3** | File ingestion, hashing & validation (CSV, XLSX, XLSM) | **Completed** | `ingestion/`, `storage/local.py`, magic-byte detection, DTD/ENTITY/archive-bomb guards |
| **E4** | Schema discovery & mapping | **Completed** | `schema/`, streaming profiling, type inference, deterministic fingerprinting, drift |
| **E5** | Standardisation & consolidation | **Completed** | `services/data_processing/`, exact `Decimal`, declarative rules, atomic CSV/XLSX writers |
| **E6** | Deduplication & reconciliation | **Completed** | `deduplication.py`, `reconciliation.py`, `e6_delivery.py` |
| **E7** | Quality validation & exception reports | **Completed** | `validation/`, `exceptions/`, 6 dimensions, 12 rule types, 12 atomic reports |
| **E8** | Pipeline orchestration & execution management | **Completed** | `processing/`, `storage/metadata.py`, 8-stage DAG, retries, checkpoints, manifests |
| **E9** | Output packaging, delivery & artifact management | **Completed** | `delivery/`, `ArtifactRegistry`, `WORKORA_DELIVERY/` dir + streaming ZIP, retention |
| **E10** | Production reliability, observability & recovery | **Completed** | `operations/`, `MetricsCollector`, 10-check `diagnose`, recovery, orphan cleanup, metadata backup/restore |
| **E11** | Integration, end-to-end acceptance & readiness validation | **Completed (NOT production-ready)** | `tests/e2e/test_e11_acceptance.py`, Scenario F benchmarks, readiness assessment, runbooks |

*Deferred services (post-E11 or separately scheduled):* Document Extraction (`DOCUMENT_EXTRACTION`), Reports & BI (`REPORTING_BI`), Platform/Website/PostgreSQL worker integration (`WORKORA-DEV-001` Milestones A–J).

---

## 16. Acceptance Criteria

### 16.1 Foundation (E1 + initial E2 — this session)
- Original documentation under `Workora/` and root `README.md` are unmodified.
- `workora-engine/` contains valid `pyproject.toml`, configs, `.gitignore`, `.env.example`, docs, `src/workora_engine/`, and `tests/`.
- Type-safe core models, job/execution IDs, 14-state job lifecycle + transition enforcement, 5-category error hierarchy, strict config validator, redacted structured JSON logger, path/filename security helpers, storage/metadata ABC/Protocol interfaces, and minimal CLI are implemented.
- All executed tests pass (`pytest`), static typing passes (`mypy --strict`), lint/security scans (`flake8`, `bandit`) report zero blocking issues (or any findings fixed/documented).
- CLI executes cleanly (`version`, `validate-config`).
- Scope honored: no full Data Processing Engine, no PDF/OCR, no BI, no website.

### 16.2 Production readiness criteria (future — per `WORKORA-ENGINE-001` §24)
The engine MUST NOT be declared production-ready until E3–E11 are complete and verified against a defined workload and deployment environment, including: zero silent data loss, verified reconciliation, bounded selective retries, tested recovery, malware scanning, dependency vulnerability scan, backup/restore verification, documented capacity limits, and operational runbooks.

---

## 17. Unresolved Decisions and Risks

| ID | Decision / Risk | Impact | Owner / Trigger |
|---|---|---|---|
| U1 | **Missing `WORKORA-OPS-001` content** (file duplicates `WORKORA-PRD-001`). | Operating SLAs, review gates, escalation, and pilot support procedures cannot be aligned. | User — supply correct OPS-001 file before E11 / pilot. |
| U2 | **Missing Next.js repository** assumed by PRD/TECH/DEV. | Unclear whether platform lives in a separate repo or will be added later. | User — confirm repo strategy before platform work. |
| U3 | **Job lifecycle reconciliation** (`ENGINE-001` 14 states vs. `TECH-001` 10 states; `RETRY_PENDING` vs. `RETRY_WAIT`; `CLAIMED`, `VALIDATING_OUTPUT`, `QUALITY_REVIEW_REQUIRED`). | Platform-worker state-sync bugs if left unresolved. | Architecture review before worker integration. |
| U4 | **Quality status reconciliation** (`PASS_WITH_WARNINGS` vs. `WARNING`; `NOT_APPLICABLE`). | Inconsistent QA reporting between engine and platform. | Confirm before E7. |
| U5 | **Dependency approval & locking** (`ruff`, `pydantic`, `PyYAML`, `openpyxl`, `defusedxml`, `charset-normalizer`, `pandas`/`polars`, `pyarrow`, `hypothesis`, `pip-audit`). | Foundation runs stdlib-only until approved; Ruff could not be run in current sandbox. | User approval before E3. |
| U6 | **Input format scope** (XLS legacy binary risk, TSV, JSON, ZIP archive ingestion in E3 vs. later). | Security exposure and scope creep. | Confirm before E3. |
| U7 | **Single Python project venv** (currently `pytest`, `mypy`, system `python3` use separate venvs; Python 3.14.2 is very new and some third-party wheels may lag). | Environment drift between dev and CI; verify wheel availability for Python 3.14 vs. 3.12/3.13. | Before E3. |
| U8 | **Data privacy & retention policy** (exact retention windows, masking of `original_value` in exception reports, PII rules, jurisdictional compliance, customer authorisation for AI). | Legal/confidentiality exposure on real customer data. | Before E7 / pilot. |
| U9 | **Malware scanning engine** (ClamAV vs. cloud scanning service). | Cannot safely process real customer uploads in production without scanning. | Before E11 / pilot. |
| U10 | **Formula-value staleness & macro workbooks** (Excel files saved without recalculation, `.xlsm` policy: reject outright vs. strip/read values only with warning). | Silent wrong numbers or security exposure. | Confirm before E3. |
| U11 | **Hosting, PostgreSQL, object storage, and email providers** remain TBD in TECH-001. | Cloud deployment details deferred. | Before platform integration. |
| U12 | **Root `.gitignore` missing** (`Workora/` is currently untracked in Git; accidental commits of temp/secret files possible). | Hygiene risk if developer runs `git add .` at root. | User approval before creating root `.gitignore` and committing docs. |
