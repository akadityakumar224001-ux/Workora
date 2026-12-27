# Declarative Transformation Rules & Source Lineage (Milestone E5)

All transformation rules live in validated configuration (`ConsolidationConfig.transformation_rules`). **Arbitrary Python execution, `eval()`, and `exec()` are strictly prohibited.**

## Supported Operations (`RuleOperation`)

| Operation | Purpose | Key `params` |
|---|---|---|
| `TRIM_TEXT` | Strip leading/trailing whitespace | — |
| `NORMALISE_WHITESPACE` | Collapse internal whitespace runs | `unicode_form` |
| `CASE_NORMALISE` | Explicit case conversion (`LOWER`, `UPPER`, `TITLE`, `NONE`) | `case_mode` |
| `UNICODE_NORMALISE` | NFC/NFKC/NFD/NFKD normalisation | `unicode_form` |
| `STANDARDISE_NULLS` | Replace configured null markers | `null_tokens`, `replacement` |
| `REQUIRE_NON_NULL` | Reject/warn blank or null values | — |
| `PARSE_DATE` | Parse explicit date format to ISO | `input_date_formats`, `output_date_format` |
| `PARSE_DATETIME` | Parse ISO/explicit datetime + timezone | `input_date_formats`, `assume_timezone`, `output_timezone` |
| `PARSE_INTEGER` | Exact integer check (protects leading zeros) | — |
| `PARSE_DECIMAL` | Exact `Decimal` (no silent rounding) | — |
| `PARSE_CURRENCY` | Exact monetary `Decimal` + code | — |
| `PARSE_PERCENTAGE` | Exact percentage `Decimal` | — |
| `PARSE_BOOLEAN` | Normalise `true/false/yes/no` | — |
| `PRESERVE_IDENTIFIER` | Trim/normalise keeping leading zeros | — |
| `VALUE_MAP` | Explicit lookup dictionary | `mapping`, `strip`, `case_insensitive`, `allow_unmapped` |
| `DERIVE_DECIMAL_EXPR` | Exact `Decimal` binary op (`add`, `sub`, `mul`, `div`) | `op`, plus exactly one of `right_field` or `constant` |

## Error Behaviour (`RuleErrorMode`)

- `REJECT_RECORD` (default in `PERMISSIVE` mode): routes record to `rejected_records.csv` and omits it from consolidated output.
- `WARN_KEEP_ORIGINAL`: routes warning to `warning_records.csv` and keeps record as `ACCEPTED_WITH_WARNINGS`.
- `FAIL_JOB` (or any rule failure in `STRICT` mode): halts immediately, cleans staging, and publishes nothing.

## Source Lineage

When `include_lineage_columns=True`, consolidated rows include:
- `_source_file_id` (opaque internal ID)
- `_source_worksheet` (worksheet name or blank for CSV)
- `_source_row_number` (1-indexed row number in source)
- `_execution_id` (execution UUID)
- `_source_filename` (omitted by default; enabled only when `include_source_filename_in_output=True`)

Column-level lineage is written to `lineage.json`, capturing `source_file_id`, `source_worksheet`, `source_column`, `normalised_column`, `canonical_field`, `mapping_method`, and `rules_applied`.
