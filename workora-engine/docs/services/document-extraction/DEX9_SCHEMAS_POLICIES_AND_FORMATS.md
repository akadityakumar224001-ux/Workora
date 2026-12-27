# DEX-9 — Schemas, Release Policies, Formats, Manifest & Recovery Guide

---

## 1. Delivery Policies (`DeliveryPolicy`)

| Policy | `PASS` | `PASS_WITH_WARNINGS` | `REVIEW_REQUIRED` / `FAILED` | `REJECTED` / `CANCELLED` |
|---|---|---|---|---|
| `APPROVED_ONLY` | Primary | Segregated to review | Segregated to review | Excluded dataset |
| `APPROVED_WITH_WARNINGS` | Primary | Primary (marked) | Segregated to review | Excluded dataset |
| `REVIEW_EXPORT` | Primary | Segregated to review | Segregated to review | Excluded dataset |
| `DIAGNOSTIC_EXPORT` | Primary | Primary | Primary (marked unapproved!) | Excluded dataset |

Every submitted document **always** appears in `processing_summary.csv`. Review cases marked `APPROVED` or `CLOSED` enter primary outputs **only** when `release_eligibility == ELIGIBLE_FOR_RELEASE_GATE`.

---

## 2. Output Package Structure

```text
README.txt
DELIVERY_MANIFEST.json
01_PRIMARY_OUTPUTS/
  invoice_summary.csv          (23 cols, dex9.v1)
  line_items.csv               (16 cols, FK -> document_id)
  tax_details.csv              (8 cols, FK -> document_id)
  invoice_delivery.xlsx        (6 sheets; auto-split as Name_1, Name_2...)
  invoices_canonical.json      (nested invoice -> line_items -> tax_entries)
  invoices_stream.jsonl        (1 NDJSON record envelope per line)
02_EXCEPTIONS_AND_REVIEW/
  exceptions.csv               (11 cols)
  review_required_invoices.csv (included when non-empty)
  excluded_documents.csv       (included when non-empty)
03_SUMMARY_AND_SCHEMA/
  processing_summary.csv       (12 cols — every submitted document)
  data_dictionary.csv          (10 cols — every field documented)
```

---

## 3. Financial, Date, Identifier & Formula-Safety Rules

- **Financials:** Exact `Decimal` strings in CSV/JSON/JSONL and exact `<v>` numeric cells in XLSX — zero silent rounding.
- **Currencies:** `currency_totals` keyed strictly by `<INVOICE_TYPE>:<ISO_CURRENCY>` (e.g., `INVOICE:GBP`, `INVOICE:EUR`, `CREDIT_NOTE:GBP`). Zero implicit FX conversion.
- **Credit notes:** Document type `CREDIT_NOTE` and negative sign preserved verbatim.
- **Dates:** ISO-8601 `YYYY-MM-DD`; ambiguous source dates left blank.
- **Identifiers:** Always stored as text (`inlineStr` in XLSX) to protect leading zeros (`00101`).
- **Formula injection:** Text cells starting with `=`, `+`, `-`, `@`, `\t`, or `\r` are prefixed with `'` via E5 `sanitize_spreadsheet_cell`.

---

## 4. Manifest Schema (`dex9.manifest.v1`)

Includes: `package_id`, `package_version`, `version_number`, `batch_ids`, `job_id`, `execution_id`, `engine_version`, `extraction_pipeline_version`, `configuration_version`, `output_schema_version`, `manifest_version`, `release_policy`, `counts_by_classification`, `record_counts`, `currency_totals`, `artifacts` (relative name, format, size, SHA-256, row count), `validation_summary`, `review_summary`, `warning_count`, `provenance_refs`, `content_tree_sha256`, `generated_at`. Zero secrets.

---

## 5. Error Handling, Recovery & Safe Retrieval

- Staging occurs inside `storage.root_dir/.dex9_stage_*` (`0o700`); `finally: shutil.rmtree(...)` guarantees zero orphaned partial packages on interruption or disk failure.
- Published versions are immutable in `ArtifactRegistry`. Re-running identical content returns the existing published package (`reused_existing=True`); regenerating with changed data/policy allocates `vN+1` and marks `vN` `SUPERSEDED` while preserving `vN`.
- `retrieve_verified_artifact(package_id, artifact_id, registry=..., storage=...)` verifies package membership (`SecurityError`) and SHA-256 integrity (`ProcessingError(OUTPUT_VALIDATION_ERROR)`). Arbitrary filesystem path retrieval is prohibited.
