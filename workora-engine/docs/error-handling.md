# Error Handling & Classification

Workora classifies errors strictly via `workora_engine.core.exceptions` (`WorkoraError` subclasses) and never suppresses exceptions silently.

## Categories (`WORKORA-ENGINE-001` §10)

- `INPUT` (`InputError`, non-retryable): invalid, empty, oversized, corrupted, password-protected, or malformed input files.
- `DATA` (`DataError`, non-retryable): invalid business values, conflicts, reconciliation mismatches, threshold failures.
- `PROCESSING` (`ProcessingError`, non-retryable except bounded `TIMEOUT_ERROR`): config errors, illegal state transitions, resource limits.
- `INFRASTRUCTURE` (`InfrastructureError`, selectively retryable): `STORAGE_UNAVAILABLE`, `DATABASE_UNAVAILABLE`, `PROCESS_INTERRUPTED` retryable; `PERMISSION_DENIED` and `DISK_FULL` non-retryable.
- `SECURITY` (`SecurityError`, non-retryable): signature mismatches, path traversal, archive bombs, disallowed XML declarations, access violations.

## Milestone E3 Error Code Mapping

| Prompt Example | Engine `ErrorCode` | Mapped Platform Code (`WORKORA-TECH-001` §15.1) |
|---|---|---|
| `FILE_NOT_FOUND` | `FILE_NOT_FOUND` | `FILE_UPLOAD_ERROR` |
| `FILE_EMPTY` | `EMPTY_FILE` | `VALIDATION_ERROR` |
| `FILE_TOO_LARGE` | `FILE_TOO_LARGE` | `FILE_UPLOAD_ERROR` |
| `UNSUPPORTED_FORMAT` | `UNSUPPORTED_FORMAT` | `UNSUPPORTED_FORMAT` |
| `FILE_SIGNATURE_MISMATCH` | `INVALID_FILE_SIGNATURE` | `FILE_SECURITY_ERROR` |
| `FILE_CORRUPTED` | `CORRUPTED_FILE` | `VALIDATION_ERROR` |
| `FILE_PERMISSION_DENIED` | `PERMISSION_DENIED` | `STORAGE_ERROR` |
| `INVALID_ENCODING` | `INVALID_ENCODING` | `VALIDATION_ERROR` |
| `CSV_PARSE_ERROR` | `CSV_PARSE_ERROR` | `VALIDATION_ERROR` |
| `EXCEL_PARSE_ERROR` | `EXCEL_PARSE_ERROR` | `VALIDATION_ERROR` |
| `MISSING_HEADER` | `MISSING_HEADER` | `VALIDATION_ERROR` |
| `DUPLICATE_HEADER` | `DUPLICATE_HEADER` | `VALIDATION_ERROR` |
| `RESOURCE_LIMIT_EXCEEDED` | `RESOURCE_LIMIT_EXCEEDED` | `PROCESSING_ERROR` |
| `PATH_TRAVERSAL_ATTEMPT` | `PATH_TRAVERSAL_DETECTED` | `FILE_SECURITY_ERROR` |

## Milestone E4 Error Code Mapping

| Error Code | Category | Mapped Platform Code (`WORKORA-TECH-001` §15.1) |
|---|---|---|
| `SCHEMA_DISCOVERY_FAILED` | `PROCESSING` | `PROCESSING_ERROR` |
| `SCHEMA_EMPTY` | `DATA` | `VALIDATION_ERROR` |
| `DUPLICATE_COLUMN` | `DATA` | `VALIDATION_ERROR` |
| `COLUMN_NORMALISATION_COLLISION` | `DATA` | `VALIDATION_ERROR` |
| `TYPE_INFERENCE_AMBIGUOUS` | `DATA` | `BUSINESS_RULE_FAILURE` |
| `SCHEMA_INCOMPATIBLE` | `DATA` | `BUSINESS_RULE_FAILURE` |
| `MAPPING_CONFLICT` | `DATA` | `BUSINESS_RULE_FAILURE` |
| `REQUIRED_FIELD_UNMAPPED` | `DATA` | `BUSINESS_RULE_FAILURE` |
| `SCHEMA_DRIFT_DETECTED` | `DATA` | `BUSINESS_RULE_FAILURE` |
| `PROFILING_RESOURCE_LIMIT` | `PROCESSING` | `PROCESSING_ERROR` |

## Milestone E6 Error Code Mapping

| Error Code | Category | Mapped Platform Code (`WORKORA-TECH-001` §15.1) |
|---|---|---|
| `DUPLICATE_SOURCE_ID` | `DATA` | `VALIDATION_ERROR` |
| `CURRENCY_MISMATCH` | `DATA` | `BUSINESS_RULE_FAILURE` |
| `CONFLICTING_RECORDS` | `DATA` | `BUSINESS_RULE_FAILURE` |
| `RECONCILIATION_MISMATCH` | `DATA` | `BUSINESS_RULE_FAILURE` |
| `MISSING_REQUIRED_COLUMNS` | `INPUT` | `VALIDATION_ERROR` |

## Milestone E7 Error Code Mapping

| Error Code | Category | Mapped Platform Code (`WORKORA-TECH-001` §15.1) |
|---|---|---|
| `REFERENTIAL_INTEGRITY_FAILURE` | `DATA` | `BUSINESS_RULE_FAILURE` |
| `INVALID_QUALITY_RULE` | `PROCESSING` | `CONFIGURATION_ERROR` |

Note: Non-conflicting E6 duplicate groups surfaced by `validation/engine.py` currently reuse `ErrorCode.DUPLICATE_FILE` while conflicting duplicate groups emit `ErrorCode.CONFLICTING_RECORDS`; E7 rule-level `UNIQUE` checks emit `ErrorCode.CONFLICTING_RECORDS`.

## Milestone E8 Orchestration Error Classification

`workora_engine.processing.retry.classify_error()` maps runtime exceptions to 8 operational classes: `TRANSIENT_INFRASTRUCTURE` (bounded retry), `PERMANENT_VALIDATION`, `SECURITY`, `CONFIGURATION`, `RESOURCE_LIMIT`, `DATA_QUALITY`, `OUTPUT_DELIVERY`, and `PROCESSING` (only `TIMEOUT_ERROR` is retryable).

## Milestone E9 Delivery & Artifact Errors

E9 reuses existing `ErrorCode`s: `DUPLICATE_EXECUTION` (duplicate artifact/package publication or overwriting immutable versions), `OUTPUT_VALIDATION_ERROR` (missing required categories, checksum/manifest mismatch), `INVALID_STATE_TRANSITION` (packaging non-completed E8 executions), `UNSUPPORTED_FORMAT` / `CORRUPTED_FILE` / `EMPTY_FILE` / `FILE_TOO_LARGE` (artifact validation rejections), `PATH_TRAVERSAL_DETECTED` (unsafe keys or archive entries), `RESOURCE_LIMIT_EXCEEDED` (`max_package_bytes` / `max_artifacts`), and `DISK_FULL` / `STORAGE_UNAVAILABLE`.

## Customer-Safe vs. Internal Output

- Customer/CLI outputs use `WorkoraError.to_safe_dict()` and `ValidationResult.to_customer_dict()` (no stack traces, raw internal paths, or sensitive source data).
- Internal diagnostic logs use `to_diagnostic_dict()`, recursively redacting sensitive keys and bearer/token patterns via `core/logging.py`.
- Rejected files have their staged internal copies deleted immediately so failed ingestion never leaves misleading accepted artifacts behind.
