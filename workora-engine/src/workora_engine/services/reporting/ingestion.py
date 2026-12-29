"""Reporting Data Ingestion & Source Management Service (RBI-1).

Reuses shared core, E3 CSV/XLSX/XLSM readers and format detection, streaming
SHA-256 hashing, LocalStorageBackend (0o700/0o600 atomic writes), structured
logging/redaction, and E8 retry classification.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
import tracemalloc
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
    SecurityError,
    WorkoraError,
)
from workora_engine.core.logging import LogContext, get_logger, redact_sensitive_data
from workora_engine.core.models import ExecutionId, FileId, JobId, utc_now
from workora_engine.core.security import sanitize_filename
from workora_engine.core.status import ExceptionSeverity, JobStatus
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.ingestion.models import ValidationResult, WorksheetMetadata
from workora_engine.ingestion.readers.csv_reader import inspect_csv
from workora_engine.ingestion.readers.excel_reader import inspect_excel
from workora_engine.processing.retry import classify_error, compute_backoff_delay
from workora_engine.services.reporting.config import RbiIngestionConfig
from workora_engine.services.reporting.models import (
    BatchId,
    DatasetId,
    LogicalDatasetRecord,
    ReportingBatchResult,
    ReportingIngestionExecution,
    ReportingSourceRecord,
    SchemaDiscoveryStatus,
    SheetRefId,
    SnapshotId,
    SourceFormat,
    SourceId,
    SourceInputSpec,
    SourceIntegrityCheck,
    SourceProcessingStatus,
    SourceRecordChunk,
    SourceSnapshot,
    SourceSubmissionKind,
    SourceValidationIssue,
    SourceValidationStatus,
    WorksheetSourceRef,
)
from workora_engine.services.reporting.readers import (
    detect_reporting_format,
    inspect_json_file,
    inspect_jsonl_file,
    iter_source_chunks,
)
from workora_engine.services.reporting.registry import ReportingSourceRegistry
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    require_verified_tenant_context,
)
from workora_engine.storage.tenant_local import (
    TenantScopedStorageBackend,
    resolve_tenant_write_target,
)

_logger = get_logger("reporting.ingestion")

_SECURITY_CODES = frozenset(
    {
        ErrorCode.MALICIOUS_FILE_DETECTED,
        ErrorCode.ACTIVE_CONTENT_DETECTED,
        ErrorCode.INVALID_FILE_SIGNATURE,
        ErrorCode.PATH_TRAVERSAL_DETECTED,
        ErrorCode.ARCHIVE_BOMB_DETECTED,
        ErrorCode.SOURCE_INTEGRITY_FAILED,
        ErrorCode.HASH_MISMATCH,
    }
)


def _convert_e3_validation(val: ValidationResult) -> SourceValidationIssue:
    return SourceValidationIssue(
        category=val.category.value,
        severity=val.severity,
        error_code=val.error_code,
        message=val.message,
        technical_diagnostic=val.technical_diagnostic,
        can_continue=val.can_continue,
    )


def _quarantine_file_stream(
    storage: LocalStorageBackend | TenantScopedStorageBackend,
    job_id: JobId,
    file_id: FileId,
    source_path: Path,
    *,
    max_bytes: int,
) -> str | None:
    """Copy a suspicious file into isolated 0o600 quarantine storage (never executed)."""
    if not source_path.exists() or not source_path.is_file() or source_path.is_symlink():
        return None
    q_rel = f"quarantine/{job_id.value}/{file_id.value}.bin"
    target, q_key = resolve_tenant_write_target(
        storage, q_rel, label="ReportingIngestionService.quarantine"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    tmp_path: Path | None = None
    total = 0
    try:
        with source_path.open("rb") as src, tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".qtmp_", delete=False
        ) as dst:
            tmp_path = Path(dst.name)
            while True:
                chunk = src.read(65_536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ProcessingError(
                        "File exceeded quarantine copy cap.",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        tmp_path = None
        return q_key
    except (OSError, ProcessingError):
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        return None


def _select_worksheets(
    source_id: SourceId,
    worksheets: tuple[WorksheetMetadata, ...],
    *,
    requested_sheets: tuple[str, ...] | None,
    config: RbiIngestionConfig,
) -> tuple[tuple[WorksheetSourceRef, ...], list[SourceValidationIssue]]:
    policy = config.worksheet_policy
    issues: list[SourceValidationIssue] = []
    include_re = (
        re.compile(policy.include_name_pattern) if policy.include_name_pattern else None
    )
    exclude_re = (
        re.compile(policy.exclude_name_pattern) if policy.exclude_name_pattern else None
    )
    req_set = set(requested_sheets) if requested_sheets is not None else None
    available_names = {ws.name for ws in worksheets}

    if req_set is not None:
        missing = sorted(req_set - available_names)
        if missing:
            issues.append(
                SourceValidationIssue(
                    category="WORKSHEET",
                    severity=(
                        ExceptionSeverity.ERROR
                        if policy.fail_on_missing_requested_sheet
                        else ExceptionSeverity.WARNING
                    ),
                    error_code=ErrorCode.MISSING_WORKSHEET,
                    message=f"Requested worksheet(s) not found: {', '.join(missing)}.",
                    technical_diagnostic=f"Available sheets: {sorted(available_names)}.",
                    can_continue=not policy.fail_on_missing_requested_sheet,
                )
            )

    refs: list[WorksheetSourceRef] = []
    for ws in worksheets:
        is_hidden = ws.state.lower() != "visible"
        selected = True
        reason = "SELECTED_DEFAULT"

        if req_set is not None:
            if ws.name not in req_set:
                selected = False
                reason = "NOT_REQUESTED"
            else:
                reason = "EXPLICITLY_REQUESTED"
        else:
            if is_hidden and not policy.include_hidden_sheets:
                selected = False
                reason = "SKIPPED_HIDDEN"
            elif include_re is not None and include_re.search(ws.name) is None:
                selected = False
                reason = "EXCLUDED_BY_INCLUDE_PATTERN"
            elif exclude_re is not None and exclude_re.search(ws.name) is not None:
                selected = False
                reason = "EXCLUDED_BY_EXCLUDE_PATTERN"

        if selected and ws.is_empty:
            if req_set is not None and ws.name in req_set and policy.fail_on_empty_requested_sheet:
                selected = False
                reason = "REQUESTED_EMPTY_REJECTED"
                issues.append(
                    SourceValidationIssue(
                        category="WORKSHEET",
                        severity=ExceptionSeverity.ERROR,
                        error_code=ErrorCode.EMPTY_WORKSHEET,
                        message=f"Requested worksheet '{ws.name}' is empty.",
                        technical_diagnostic=f"Sheet index {ws.index} has zero populated rows.",
                        can_continue=False,
                        sheet_name=ws.name,
                    )
                )
            elif policy.skip_empty_sheets:
                selected = False
                reason = "SKIPPED_EMPTY"
                issues.append(
                    SourceValidationIssue(
                        category="WORKSHEET",
                        severity=ExceptionSeverity.WARNING,
                        error_code=ErrorCode.EMPTY_WORKSHEET,
                        message=f"Worksheet '{ws.name}' is empty and was skipped.",
                        technical_diagnostic=f"Sheet index {ws.index} has zero populated rows.",
                        can_continue=True,
                        sheet_name=ws.name,
                    )
                )

        if selected and config.require_header_in_excel and not ws.headers:
            issues.append(
                SourceValidationIssue(
                    category="HEADER",
                    severity=ExceptionSeverity.ERROR,
                    error_code=ErrorCode.MISSING_HEADER,
                    message=f"Worksheet '{ws.name}' is missing headers.",
                    technical_diagnostic=f"Sheet index {ws.index} header row empty.",
                    can_continue=False,
                    sheet_name=ws.name,
                )
            )

        if ws.formula_cell_count > 0 and selected:
            issues.append(
                SourceValidationIssue(
                    category="WORKSHEET",
                    severity=ExceptionSeverity.WARNING,
                    error_code=None,
                    message=(
                        f"Worksheet '{ws.name}' contains {ws.formula_cell_count} formula cell(s); "
                        "formulas are never executed."
                    ),
                    technical_diagnostic=(
                        f"formula_without_cached_value_count="
                        f"{ws.formula_without_cached_value_count}"
                    ),
                    can_continue=True,
                    sheet_name=ws.name,
                )
            )

        refs.append(
            WorksheetSourceRef(
                sheet_ref_id=SheetRefId.generate(),
                workbook_source_id=source_id,
                sheet_name=ws.name,
                sheet_index=ws.index,
                state=ws.state,
                is_empty=ws.is_empty,
                row_count=ws.row_count,
                column_count=ws.column_count,
                headers=ws.headers,
                duplicate_headers=ws.duplicate_headers,
                missing_header_positions=ws.missing_header_positions,
                merged_cell_count=ws.merged_cell_count,
                formula_cell_count=ws.formula_cell_count,
                formula_without_cached_value_count=ws.formula_without_cached_value_count,
                selected=selected,
                selection_reason=reason,
            )
        )

    if not any(r.selected for r in refs) and not any(not i.can_continue for i in issues):
        issues.append(
            SourceValidationIssue(
                category="WORKSHEET",
                severity=ExceptionSeverity.ERROR,
                error_code=ErrorCode.EMPTY_WORKSHEET,
                message="Workbook contains no selectable non-empty worksheets.",
                technical_diagnostic=f"Evaluated {len(refs)} worksheet(s); none selected.",
                can_continue=False,
            )
        )
    return tuple(refs), issues


class ReportingIngestionService:
    """Coordinated single/multi-source reporting ingestion & source management service."""

    def __init__(
        self,
        storage: LocalStorageBackend | TenantScopedStorageBackend,
        *,
        config: RbiIngestionConfig | None = None,
        registry: ReportingSourceRegistry | None = None,
        tenant_context: TenantExecutionContext | None = None,
    ) -> None:
        self._storage = storage
        self._config = config if config is not None else RbiIngestionConfig()
        persist_dir = storage.root_dir if self._config.persist_registry else None
        if registry is not None:
            self._registry = registry
        else:
            derived = (
                tenant_context
                if tenant_context is not None
                else (
                    storage.context
                    if isinstance(storage, TenantScopedStorageBackend)
                    else None
                )
            )
            self._registry = ReportingSourceRegistry(
                persist_dir=persist_dir,
                context=require_verified_tenant_context(derived),
            )

    @property
    def registry(self) -> ReportingSourceRegistry:
        return self._registry

    @property
    def config(self) -> RbiIngestionConfig:
        return self._config

    def _run_with_transient_retry(
        self,
        fn: Callable[[], tuple[str, str, int]],
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> tuple[str, str, int, int]:
        """Retry ONLY transient InfrastructureError failures with bounded backoff."""
        attempts = 0
        max_attempts = 1 + self._config.retry.max_retries
        while True:
            attempts += 1
            try:
                storage_key, sha256, size_bytes = fn()
                return storage_key, sha256, size_bytes, attempts
            except WorkoraError as exc:
                _cls, _code, retryable = classify_error(exc)
                if not retryable or attempts >= max_attempts:
                    raise
                delay = compute_backoff_delay(attempts, self._config.retry)
                if delay > 0:
                    sleep_fn(delay)

    def _ingest_one(
        self,
        spec: SourceInputSpec,
        *,
        job_id: JobId,
        execution_id: ExecutionId,
        batch_id: BatchId,
        remaining_bytes: int,
        deadline_monotonic: float,
        sleep_fn: Callable[[float], None],
    ) -> tuple[ReportingSourceRecord, LogicalDatasetRecord | None, int, int]:
        source_id = SourceId.generate()
        file_id = FileId.generate()
        raw_path = Path(spec.path)
        display_name = "invalid_filename"
        detected_format = SourceFormat.UNKNOWN
        storage_key: str | None = None
        quarantine_key: str | None = None
        sha256: str | None = None
        size_bytes = 0
        has_macros = False
        issues: list[SourceValidationIssue] = []
        ws_refs: tuple[WorksheetSourceRef, ...] = ()
        csv_summary: dict[str, Any] | None = None
        json_meta = None
        dataset_record: LogicalDatasetRecord | None = None
        attempts_used = 1
        ctx = LogContext(
            component="reporting.ingestion",
            job_id=job_id.value,
            execution_id=execution_id.value,
            stage="rbi_source_ingestion",
        )

        # Ensure logical dataset when requested.
        if spec.dataset_id is not None or spec.dataset_name is not None:
            ds_name = spec.dataset_name or spec.source_name or "Unnamed Reporting Dataset"
            dataset_record = self._registry.ensure_dataset(
                dataset_id=spec.dataset_id,
                dataset_name=ds_name,
                dataset_description=spec.dataset_description,
                dataset_category=spec.business_context.dataset_category,
            )

        retention_until = (
            utc_now() + timedelta(days=self._config.retention_days)
            if self._config.retention_days is not None
            else None
        )
        effective_ds_id = dataset_record.dataset_id if dataset_record is not None else None
        effective_source_name = spec.source_name or "Unnamed Source"

        try:
            # 1. Path traversal / NUL / filename safety checks.
            if ".." in raw_path.parts or "\x00" in str(raw_path):
                raise SecurityError(
                    "Input path contains traversal segments or NUL bytes.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    customer_message="The source path was rejected by security checks.",
                )
            display_name = sanitize_filename(raw_path.name)
            if spec.source_name is None:
                effective_source_name = display_name

            # 2. Symlink, existence, type, permission, size & batch quota checks.
            if raw_path.is_symlink() and not self._config.allow_symlinks:
                raise SecurityError(
                    "Symbolic link inputs are rejected by RBI-1 ingestion policy.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    customer_message="Symbolic link files are not accepted.",
                )
            if not raw_path.exists():
                raise InputError(
                    "Source file does not exist.",
                    code=ErrorCode.FILE_NOT_FOUND,
                    customer_message="The specified source file could not be found.",
                )
            if not raw_path.is_file():
                raise InputError(
                    "Source path is not a regular file.",
                    code=ErrorCode.UNREADABLE_FILE,
                    customer_message="Only regular files can be ingested.",
                )
            try:
                stat_info = raw_path.stat()
            except PermissionError as exc:
                raise InfrastructureError(
                    "Permission denied while accessing source file.",
                    code=ErrorCode.PERMISSION_DENIED,
                    customer_message="The source file could not be accessed due to permissions.",
                ) from exc

            size_bytes = stat_info.st_size
            if size_bytes == 0:
                raise InputError(
                    "Source file is empty (0 bytes).",
                    code=ErrorCode.EMPTY_FILE,
                    customer_message="The submitted source file is empty.",
                )
            if size_bytes > self._config.limits.max_file_size_bytes:
                raise InputError(
                    f"Source file size {size_bytes} exceeds max_file_size_bytes.",
                    code=ErrorCode.FILE_TOO_LARGE,
                    customer_message="The file exceeds the maximum permitted size.",
                )
            if size_bytes > remaining_bytes:
                raise InputError(
                    f"Source file size {size_bytes} exceeds remaining batch byte quota.",
                    code=ErrorCode.FILE_LIMIT_EXCEEDED,
                    customer_message="Adding this file exceeds the batch byte limit.",
                )

            # 3. Stream-copy into isolated 0o600 storage with SHA-256 (retry transient I/O only).
            cap = min(self._config.limits.max_file_size_bytes, remaining_bytes)
            storage_key, sha256, size_bytes, attempts_used = self._run_with_transient_retry(
                lambda: self._storage.stage_input_stream(
                    job_id, file_id, raw_path, max_bytes=cap
                ),
                sleep_fn=sleep_fn,
            )
            if size_bytes == 0:
                raise InputError(
                    "Source file became empty during ingestion.",
                    code=ErrorCode.EMPTY_FILE,
                    customer_message="The submitted source file is empty.",
                )
            staged_path = self._storage.resolve_internal_path(storage_key)

            # 4. Content-based format detection & allowed-format enforcement.
            detection = detect_reporting_format(
                staged_path, declared_filename=display_name, config=self._config
            )
            has_macros = detection.has_macros
            try:
                detected_format = SourceFormat(detection.detected_format)
            except ValueError:
                detected_format = SourceFormat.UNKNOWN

            if detection.extension_mismatch:
                raise SecurityError(
                    f"Declared extension '{detection.declared_extension}' does not match "
                    f"detected format '{detection.detected_format}'.",
                    code=ErrorCode.INVALID_FILE_SIGNATURE,
                    customer_message="File contents do not match its file extension.",
                )
            if detection.detected_format not in self._config.allowed_formats:
                raise InputError(
                    f"Format '{detection.detected_format}' is not enabled in allowed_formats.",
                    code=ErrorCode.UNSUPPORTED_FORMAT,
                    customer_message=f"Format '{detection.detected_format}' is not permitted.",
                )
            if detected_format is SourceFormat.XLSM and not self._config.excel_allow_xlsm:
                raise InputError(
                    "Macro-enabled workbooks (.xlsm) are disabled by policy.",
                    code=ErrorCode.UNSUPPORTED_FORMAT,
                    customer_message="Macro-enabled Excel workbooks are not permitted.",
                )

            # 5. Format-specific validation (reusing E3 readers for CSV/XLSX/XLSM).
            if detected_format is SourceFormat.CSV:
                csv_meta, e3_vals = inspect_csv(
                    staged_path,
                    file_id=file_id,
                    limits=self._config.limits,
                    options=self._config.to_e3_ingestion_options(),
                    deadline_monotonic=deadline_monotonic,
                )
                issues.extend(_convert_e3_validation(v) for v in e3_vals)
                if csv_meta is not None:
                    csv_summary = csv_meta.to_dict()
                    if csv_meta.data_row_count > self._config.csv_max_rows:
                        raise ProcessingError(
                            f"CSV row count {csv_meta.data_row_count} exceeds csv_max_rows "
                            f"({self._config.csv_max_rows}).",
                            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                            customer_message="The CSV file exceeds the maximum allowed rows.",
                        )
                    if len(csv_meta.headers) > self._config.csv_max_columns:
                        raise ProcessingError(
                            f"CSV column count {len(csv_meta.headers)} exceeds csv_max_columns "
                            f"({self._config.csv_max_columns}).",
                            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                            customer_message="The CSV file exceeds the maximum allowed columns.",
                        )
            elif detected_format in {SourceFormat.XLSX, SourceFormat.XLSM}:
                worksheets, e3_vals = inspect_excel(
                    staged_path,
                    file_id=file_id,
                    limits=self._config.limits,
                    options=self._config.to_e3_ingestion_options(),
                    has_macros=has_macros,
                    deadline_monotonic=deadline_monotonic,
                )
                issues.extend(_convert_e3_validation(v) for v in e3_vals)
                ws_refs, ws_issues = _select_worksheets(
                    source_id,
                    worksheets,
                    requested_sheets=spec.selected_sheets,
                    config=self._config,
                )
                issues.extend(ws_issues)
            elif detected_format is SourceFormat.JSON:
                json_meta, j_issues = inspect_json_file(
                    staged_path,
                    config=self._config,
                    records_key=spec.json_records_key,
                    deadline_monotonic=deadline_monotonic,
                )
                issues.extend(j_issues)
            elif detected_format is SourceFormat.JSONL:
                json_meta, j_issues = inspect_jsonl_file(
                    staged_path,
                    config=self._config,
                    deadline_monotonic=deadline_monotonic,
                )
                issues.extend(j_issues)
            else:
                raise InputError(
                    f"Unsupported reporting source format '{detection.detected_format}'.",
                    code=ErrorCode.UNSUPPORTED_FORMAT,
                    customer_message="This file format is not supported.",
                )

            # Check blocking structural/validation errors BEFORE classifying versions.
            if any(not issue.can_continue for issue in issues):
                self._storage.delete_object(storage_key)
                storage_key = None
                rec = ReportingSourceRecord(
                    source_id=source_id,
                    file_id=file_id,
                    dataset_id=effective_ds_id,
                    source_name=effective_source_name,
                    original_filename=display_name,
                    storage_key=None,
                    quarantine_storage_key=None,
                    detected_format=detected_format,
                    file_size_bytes=size_bytes,
                    sha256=sha256,
                    ingested_at=utc_now(),
                    business_context=spec.business_context,
                    batch_id=batch_id,
                    job_id=job_id,
                    execution_id=execution_id,
                    validation_status=SourceValidationStatus.REJECTED,
                    processing_status=SourceProcessingStatus.REJECTED,
                    schema_discovery_status=SchemaDiscoveryStatus.NOT_STARTED,
                    source_version=1,
                    submission_kind=SourceSubmissionKind.INITIAL,
                    worksheet_refs=ws_refs,
                    csv_metadata_summary=csv_summary,
                    json_metadata=json_meta,
                    validation_issues=tuple(issues),
                    retention_until=retention_until,
                    has_macros=has_macros,
                )
                self._registry.register_source(rec)
                if effective_ds_id is not None:
                    dataset_record = self._registry.get_dataset(effective_ds_id)
                return rec, dataset_record, 0, attempts_used

            # 6. Classify submission kind & version against dataset history.
            period_label = (
                spec.business_context.reporting_period.label
                if spec.business_context.reporting_period is not None
                else None
            )
            sub_kind, source_ver, parent_id, replaces_id, dup_of_id = (
                self._registry.classify_submission(
                    dataset_id=effective_ds_id,
                    original_filename=display_name,
                    sha256=sha256,
                    reporting_period_label=period_label,
                    version_intent=spec.version_intent,
                    parent_source_id=spec.parent_source_id,
                    replaces_source_id=spec.replaces_source_id,
                )
            )

            if sub_kind is SourceSubmissionKind.DUPLICATE_SUBMISSION:
                # Never double-store duplicate bytes; point back to canonical accepted source.
                self._storage.delete_object(storage_key)
                storage_key = None
                if self._config.fail_on_duplicate_in_dataset:
                    issues.append(
                        SourceValidationIssue(
                            category="FILE",
                            severity=ExceptionSeverity.ERROR,
                            error_code=ErrorCode.DUPLICATE_FILE,
                            message="Duplicate file content rejected by policy.",
                            technical_diagnostic=(
                                f"SHA-256 matches existing source "
                                f"{dup_of_id.value if dup_of_id else 'unknown'}."
                            ),
                            can_continue=False,
                        )
                    )
                    val_status = SourceValidationStatus.REJECTED
                    proc_status = SourceProcessingStatus.REJECTED
                else:
                    issues.append(
                        SourceValidationIssue(
                            category="FILE",
                            severity=ExceptionSeverity.WARNING,
                            error_code=ErrorCode.DUPLICATE_FILE,
                            message="Identical file content was already registered.",
                            technical_diagnostic=(
                                f"Duplicate SHA-256 of "
                                f"{dup_of_id.value if dup_of_id else 'unknown'}."
                            ),
                            can_continue=True,
                        )
                    )
                    val_status = SourceValidationStatus.DUPLICATE_SUBMISSION
                    proc_status = SourceProcessingStatus.REGISTERED

                rec = ReportingSourceRecord(
                    source_id=source_id,
                    file_id=file_id,
                    dataset_id=effective_ds_id,
                    source_name=effective_source_name,
                    original_filename=display_name,
                    storage_key=None,
                    quarantine_storage_key=None,
                    detected_format=detected_format,
                    file_size_bytes=size_bytes,
                    sha256=sha256,
                    ingested_at=utc_now(),
                    business_context=spec.business_context,
                    batch_id=batch_id,
                    job_id=job_id,
                    execution_id=execution_id,
                    validation_status=val_status,
                    processing_status=proc_status,
                    schema_discovery_status=SchemaDiscoveryStatus.NOT_STARTED,
                    source_version=source_ver,
                    submission_kind=sub_kind,
                    parent_source_id=parent_id,
                    replaces_source_id=replaces_id,
                    duplicate_of_source_id=dup_of_id,
                    worksheet_refs=ws_refs,
                    csv_metadata_summary=csv_summary,
                    json_metadata=json_meta,
                    validation_issues=tuple(issues),
                    retention_until=retention_until,
                    has_macros=has_macros,
                )
                self._registry.register_source(rec)
                if effective_ds_id is not None:
                    dataset_record = self._registry.get_dataset(effective_ds_id)
                return rec, dataset_record, 0, attempts_used

            if sub_kind is SourceSubmissionKind.UNRELATED_SAME_FILENAME:
                issues.append(
                    SourceValidationIssue(
                        category="VERSION",
                        severity=ExceptionSeverity.WARNING,
                        error_code=None,
                        message=(
                            "Another registered source shares this filename with different "
                            "content; treated as a separate source."
                        ),
                        technical_diagnostic="Matched original_filename with distinct SHA-256.",
                        can_continue=True,
                    )
                )

            has_warnings = any(i.severity is ExceptionSeverity.WARNING for i in issues)
            val_status = (
                SourceValidationStatus.ACCEPTED_WITH_WARNINGS
                if has_warnings
                else SourceValidationStatus.ACCEPTED
            )
            rec = ReportingSourceRecord(
                source_id=source_id,
                file_id=file_id,
                dataset_id=effective_ds_id,
                source_name=effective_source_name,
                original_filename=display_name,
                storage_key=storage_key,
                quarantine_storage_key=None,
                detected_format=detected_format,
                file_size_bytes=size_bytes,
                sha256=sha256,
                ingested_at=utc_now(),
                business_context=spec.business_context,
                batch_id=batch_id,
                job_id=job_id,
                execution_id=execution_id,
                validation_status=val_status,
                processing_status=SourceProcessingStatus.READY_FOR_PROFILING,
                schema_discovery_status=SchemaDiscoveryStatus.NOT_STARTED,
                source_version=source_ver,
                submission_kind=sub_kind,
                parent_source_id=parent_id,
                replaces_source_id=replaces_id,
                duplicate_of_source_id=None,
                worksheet_refs=ws_refs,
                csv_metadata_summary=csv_summary,
                json_metadata=json_meta,
                validation_issues=tuple(issues),
                retention_until=retention_until,
                has_macros=has_macros,
            )
            self._registry.register_source(rec)
            if effective_ds_id is not None:
                dataset_record = self._registry.get_dataset(effective_ds_id)
            _logger.info(
                "Reporting source ingested",
                extra=ctx.to_extra(
                    source_id=source_id.value,
                    format=detected_format.value,
                    submission_kind=sub_kind.value,
                    validation_status=val_status.value,
                    context=redact_sensitive_data(spec.business_context.to_log_dict()),
                ),
            )
            return rec, dataset_record, size_bytes, attempts_used

        except WorkoraError as exc:
            if storage_key is not None:
                self._storage.delete_object(storage_key)
                storage_key = None

            is_security = isinstance(exc, SecurityError) or exc.code in _SECURITY_CODES
            is_infra = isinstance(exc, InfrastructureError)
            if (
                is_security
                and self._config.quarantine_security_failures
                and exc.code is not ErrorCode.PATH_TRAVERSAL_DETECTED
            ):
                quarantine_key = _quarantine_file_stream(
                    self._storage,
                    job_id,
                    file_id,
                    raw_path,
                    max_bytes=self._config.limits.max_file_size_bytes,
                )

            if quarantine_key is not None or is_security:
                val_status = SourceValidationStatus.QUARANTINED
                proc_status = SourceProcessingStatus.QUARANTINED
                severity = ExceptionSeverity.CRITICAL
            elif is_infra:
                val_status = SourceValidationStatus.PROCESSING_FAILED
                proc_status = SourceProcessingStatus.FAILED
                severity = ExceptionSeverity.ERROR
            else:
                val_status = SourceValidationStatus.REJECTED
                proc_status = SourceProcessingStatus.REJECTED
                severity = ExceptionSeverity.ERROR

            cat = "SECURITY" if is_security else ("INFRASTRUCTURE" if is_infra else "FILE")
            issues.append(
                SourceValidationIssue(
                    category=cat,
                    severity=severity,
                    error_code=exc.code,
                    message=exc.customer_message,
                    technical_diagnostic=exc.message,
                    can_continue=False,
                )
            )
            rec = ReportingSourceRecord(
                source_id=source_id,
                file_id=file_id,
                dataset_id=effective_ds_id,
                source_name=effective_source_name,
                original_filename=display_name,
                storage_key=None,
                quarantine_storage_key=quarantine_key,
                detected_format=detected_format,
                file_size_bytes=max(size_bytes, 0),
                sha256=sha256,
                ingested_at=utc_now(),
                business_context=spec.business_context,
                batch_id=batch_id,
                job_id=job_id,
                execution_id=execution_id,
                validation_status=val_status,
                processing_status=proc_status,
                schema_discovery_status=SchemaDiscoveryStatus.NOT_STARTED,
                source_version=1,
                submission_kind=SourceSubmissionKind.INITIAL,
                worksheet_refs=ws_refs,
                csv_metadata_summary=csv_summary,
                json_metadata=json_meta,
                validation_issues=tuple(issues),
                retention_until=retention_until,
                has_macros=has_macros,
            )
            try:
                self._registry.register_source(rec)
                if effective_ds_id is not None:
                    dataset_record = self._registry.get_dataset(effective_ds_id)
            except InfrastructureError:
                pass
            _logger.warning(
                "Reporting source ingestion failed",
                extra=ctx.to_extra(
                    source_id=source_id.value,
                    error_code=exc.code.value,
                    validation_status=val_status.value,
                ),
            )
            return rec, dataset_record, 0, attempts_used

    def ingest_sources(
        self,
        specs: Sequence[SourceInputSpec],
        *,
        job_id: JobId | None = None,
        batch_id: BatchId | None = None,
        idempotency_key: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        snapshot_description: str | None = None,
    ) -> ReportingBatchResult:
        """Ingest one or more reporting sources with tracking, retries & immutable snapshots."""
        if idempotency_key is not None:
            prior = self._registry.find_execution_by_idempotency_key(idempotency_key)
            if prior is not None:
                prior_sources = tuple(self._registry.get_source(s) for s in prior.source_ids)
                prior_snap = (
                    self._registry.get_snapshot(prior.snapshot_id)
                    if prior.snapshot_id is not None
                    else None
                )
                ds_ids = {s.dataset_id for s in prior_sources if s.dataset_id is not None}
                prior_ds = tuple(self._registry.get_dataset(d) for d in ds_ids)
                reused_exec = replace(prior, reused_from_execution_id=prior.execution_id)
                return ReportingBatchResult(
                    execution=reused_exec,
                    sources=prior_sources,
                    snapshot=prior_snap,
                    datasets=prior_ds,
                )

        resolved_job = job_id if job_id is not None else JobId.generate()
        resolved_batch = batch_id if batch_id is not None else BatchId.generate()
        execution_id = ExecutionId.generate()
        started_at = utc_now()
        t0 = time.monotonic()
        deadline = t0 + self._config.limits.execution_timeout_seconds

        owns_trace = not tracemalloc.is_tracing()
        if owns_trace:
            tracemalloc.start()

        sources_out: list[ReportingSourceRecord] = []
        datasets_map: dict[str, LogicalDatasetRecord] = {}
        remaining_bytes = self._config.limits.max_total_input_bytes
        consumed_total = 0
        max_attempts = 1
        cancelled = False
        errors_out: list[dict[str, Any]] = []

        try:
            for idx, spec in enumerate(specs, start=1):
                if cancel_check is not None and cancel_check():
                    cancelled = True
                    break
                if idx > self._config.limits.max_file_count:
                    source_id = SourceId.generate()
                    issue = SourceValidationIssue(
                        category="RESOURCE_LIMIT",
                        severity=ExceptionSeverity.ERROR,
                        error_code=ErrorCode.FILE_LIMIT_EXCEEDED,
                        message=(
                            f"Batch exceeds max_file_count ({self._config.limits.max_file_count})."
                        ),
                        technical_diagnostic=f"File index {idx} rejected.",
                        can_continue=False,
                    )
                    rej = ReportingSourceRecord(
                        source_id=source_id,
                        file_id=FileId.generate(),
                        dataset_id=spec.dataset_id,
                        source_name=spec.source_name or "file_limit_exceeded",
                        original_filename="file_limit_exceeded",
                        storage_key=None,
                        quarantine_storage_key=None,
                        detected_format=SourceFormat.UNKNOWN,
                        file_size_bytes=0,
                        sha256=None,
                        ingested_at=utc_now(),
                        business_context=spec.business_context,
                        batch_id=resolved_batch,
                        job_id=resolved_job,
                        execution_id=execution_id,
                        validation_status=SourceValidationStatus.REJECTED,
                        processing_status=SourceProcessingStatus.REJECTED,
                        schema_discovery_status=SchemaDiscoveryStatus.NOT_STARTED,
                        source_version=1,
                        submission_kind=SourceSubmissionKind.INITIAL,
                        validation_issues=(issue,),
                    )
                    self._registry.register_source(rej)
                    sources_out.append(rej)
                    errors_out.append(
                        {
                            "source_id": rej.source_id.value,
                            "error_code": ErrorCode.FILE_LIMIT_EXCEEDED.value,
                        }
                    )
                    continue

                rec, ds_rec, consumed, used_attempts = self._ingest_one(
                    spec,
                    job_id=resolved_job,
                    execution_id=execution_id,
                    batch_id=resolved_batch,
                    remaining_bytes=remaining_bytes,
                    deadline_monotonic=deadline,
                    sleep_fn=sleep_fn,
                )
                sources_out.append(rec)
                if ds_rec is not None:
                    datasets_map[ds_rec.dataset_id.value] = ds_rec
                remaining_bytes = max(0, remaining_bytes - consumed)
                consumed_total += consumed
                max_attempts = max(max_attempts, used_attempts)

                for issue in rec.validation_issues:
                    if not issue.can_continue:
                        errors_out.append(
                            {
                                "source_id": rec.source_id.value,
                                "error_code": (
                                    issue.error_code.value if issue.error_code else None
                                ),
                                "message": issue.message,
                            }
                        )
                if (
                    not self._config.allow_partial_batch
                    and rec.validation_status
                    in {
                        SourceValidationStatus.REJECTED,
                        SourceValidationStatus.QUARANTINED,
                        SourceValidationStatus.PROCESSING_FAILED,
                    }
                ):
                    break
        finally:
            peak_bytes: int | None = None
            if owns_trace:
                _, peak_bytes = tracemalloc.get_traced_memory()
                tracemalloc.stop()

        accepted_count = sum(
            1 for s in sources_out if s.validation_status is SourceValidationStatus.ACCEPTED
        )
        warn_accept_count = sum(
            1
            for s in sources_out
            if s.validation_status is SourceValidationStatus.ACCEPTED_WITH_WARNINGS
        )
        dup_count = sum(
            1
            for s in sources_out
            if s.validation_status is SourceValidationStatus.DUPLICATE_SUBMISSION
        )
        rej_count = sum(
            1 for s in sources_out if s.validation_status is SourceValidationStatus.REJECTED
        )
        quar_count = sum(
            1 for s in sources_out if s.validation_status is SourceValidationStatus.QUARANTINED
        )
        fail_count = sum(
            1
            for s in sources_out
            if s.validation_status is SourceValidationStatus.PROCESSING_FAILED
        )
        total_warnings = sum(
            sum(1 for i in s.validation_issues if i.severity is ExceptionSeverity.WARNING)
            for s in sources_out
        )
        good_count = accepted_count + warn_accept_count
        bad_count = rej_count + quar_count + fail_count

        if cancelled:
            status = JobStatus.CANCELLED
        elif good_count == 0 and dup_count == 0:
            status = JobStatus.FAILED if fail_count > 0 else JobStatus.INPUT_REJECTED
        elif bad_count > 0:
            status = (
                JobStatus.PARTIALLY_COMPLETED
                if self._config.allow_partial_batch
                else JobStatus.FAILED
            )
        elif warn_accept_count > 0 or dup_count > 0:
            status = JobStatus.COMPLETED_WITH_WARNINGS
        else:
            status = JobStatus.COMPLETED

        snapshot: SourceSnapshot | None = None
        if (
            self._config.create_snapshot_on_success
            and not cancelled
            and good_count > 0
            and (self._config.allow_partial_batch or bad_count == 0)
        ):
            good_ids = tuple(
                s.source_id
                for s in sources_out
                if s.validation_status
                in {SourceValidationStatus.ACCEPTED, SourceValidationStatus.ACCEPTED_WITH_WARNINGS}
            )
            snapshot = self._registry.create_snapshot(
                job_id=resolved_job,
                execution_id=execution_id,
                source_ids=good_ids,
                description=snapshot_description,
            )

        completed_at = utc_now()
        duration_ms = int((time.monotonic() - t0) * 1000)
        execution = ReportingIngestionExecution(
            execution_id=execution_id,
            job_id=resolved_job,
            batch_id=resolved_batch,
            idempotency_key=idempotency_key,
            source_ids=tuple(s.source_id for s in sources_out),
            snapshot_id=snapshot.snapshot_id if snapshot is not None else None,
            started_at=started_at,
            completed_at=completed_at,
            status=status,
            attempt_number=max_attempts,
            accepted_count=accepted_count,
            accepted_with_warnings_count=warn_accept_count,
            duplicate_count=dup_count,
            rejected_count=rej_count,
            quarantined_count=quar_count,
            failed_count=fail_count,
            warning_count=total_warnings,
            errors=tuple(errors_out),
            duration_ms=duration_ms,
            peak_memory_bytes=peak_bytes,
            temp_disk_bytes=consumed_total,
            cancelled=cancelled,
        )
        self._registry.save_execution(execution)

        return ReportingBatchResult(
            execution=execution,
            sources=tuple(sources_out),
            snapshot=snapshot,
            datasets=tuple(datasets_map.values()),
        )

    # ── Downstream retrieval contracts (RBI-2..RBI-8; zero raw paths leaked) ──

    def get_source(self, source_id: SourceId) -> ReportingSourceRecord:
        return self._registry.get_source(source_id)

    def get_dataset(self, dataset_id: DatasetId) -> LogicalDatasetRecord:
        return self._registry.get_dataset(dataset_id)

    def get_snapshot(self, snapshot_id: SnapshotId) -> SourceSnapshot:
        return self._registry.get_snapshot(snapshot_id)

    def get_version_history(self, source_id: SourceId) -> tuple[ReportingSourceRecord, ...]:
        return self._registry.get_version_history(source_id)

    def verify_source_integrity(
        self, source_id: SourceId, *, raise_on_mismatch: bool = False
    ) -> SourceIntegrityCheck:
        return self._registry.verify_source_integrity(
            source_id, self._storage, raise_on_mismatch=raise_on_mismatch
        )

    def verify_snapshot_integrity(
        self, snapshot_id: SnapshotId
    ) -> tuple[SourceIntegrityCheck, ...]:
        return self._registry.verify_snapshot_integrity(snapshot_id, self._storage)

    def open_source_records(
        self,
        source_id: SourceId,
        *,
        sheet_name: str | None = None,
        chunk_size: int | None = None,
        verify_checksum: bool = True,
        skip_empty_rows: bool = True,
    ) -> Iterator[SourceRecordChunk]:
        """Stream records for a registered source (verifies SHA-256 integrity first)."""
        src = self._registry.get_source(source_id)
        if src.storage_key is None and src.duplicate_of_source_id is not None:
            src = self._registry.get_source(src.duplicate_of_source_id)
        if src.storage_key is None:
            raise DataError(
                f"Source '{src.source_id.value}' has no readable stored content "
                f"(status={src.validation_status.value}).",
                code=ErrorCode.SOURCE_NOT_FOUND,
                customer_message="The requested source is not eligible for reading.",
            )
        if verify_checksum:
            self._registry.verify_source_integrity(
                src.source_id, self._storage, raise_on_mismatch=True
            )
        resolved = self._storage.resolve_internal_path(src.storage_key)
        yield from iter_source_chunks(
            src,
            resolved,
            config=self._config,
            sheet_name=sheet_name,
            chunk_size=chunk_size,
            skip_empty_rows=skip_empty_rows,
        )

    def cleanup_expired_sources(self, *, as_of: datetime | None = None) -> tuple[SourceId, ...]:
        return self._registry.cleanup_expired_sources(self._storage, as_of=as_of)

    def compute_source_file_checksum(self, source_id: SourceId) -> tuple[str, int]:
        src = self._registry.get_source(source_id)
        if src.storage_key is None:
            raise DataError(
                "Source has no staged content.",
                code=ErrorCode.SOURCE_NOT_FOUND,
            )
        return compute_sha256_file(self._storage.resolve_internal_path(src.storage_key))
