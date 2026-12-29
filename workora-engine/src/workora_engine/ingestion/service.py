"""Reusable file ingestion and validation orchestration service (Milestone E3)."""

from __future__ import annotations

import tempfile
import time
import tracemalloc
from collections.abc import Iterable, Sequence
from pathlib import Path

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    SecurityError,
    WorkoraError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import FileId, JobId, utc_now
from workora_engine.core.security import (
    safe_rmtree_under_root,
    sanitize_filename,
)
from workora_engine.core.status import ExceptionSeverity
from workora_engine.ingestion.detector import detect_file_format
from workora_engine.ingestion.models import (
    EligibilityStatus,
    FileMetadata,
    IngestionOptions,
    IngestionResult,
    ValidationCategory,
    ValidationResult,
    WorksheetMetadata,
    generate_ingestion_id,
)
from workora_engine.ingestion.readers.csv_reader import inspect_csv
from workora_engine.ingestion.readers.excel_reader import inspect_excel
from workora_engine.ingestion.validators import make_validation
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    assert_registry_context_match,
    require_verified_tenant_context,
)
from workora_engine.storage.tenant_local import (
    TenantScopedStorageBackend,
    require_isolated_local_storage,
)

_logger = get_logger("ingestion.service")


def _build_rejected_metadata(
    *,
    file_id: FileId,
    display_name: str,
    declared_ext: str,
    detected_format: str,
    size_bytes: int,
    sha256: str | None,
    validations: list[ValidationResult],
    has_macros: bool = False,
) -> FileMetadata:
    warnings_count = sum(1 for v in validations if v.severity is ExceptionSeverity.WARNING)
    errors_count = sum(
        1
        for v in validations
        if v.severity in {ExceptionSeverity.ERROR, ExceptionSeverity.CRITICAL}
    )
    return FileMetadata(
        file_id=file_id,
        original_filename=display_name,
        storage_key=None,
        detected_format=detected_format,
        declared_extension=declared_ext,
        file_size_bytes=max(size_bytes, 0),
        sha256=sha256,
        ingested_at=utc_now(),
        eligibility=EligibilityStatus.REJECTED,
        has_macros=has_macros,
        warnings_count=warnings_count,
        errors_count=errors_count,
    )


def _safe_display_name(raw_path: Path) -> str:
    return sanitize_filename(raw_path.name)


def _cleanup_staged(storage: LocalStorageBackend, storage_key: str | None) -> None:
    if storage_key is not None:
        storage.delete_object(storage_key)


def _ingest_single_file(
    raw_path: Path,
    *,
    job_id: JobId,
    limits: LimitsConfig,
    options: IngestionOptions,
    storage: LocalStorageBackend,
    seen_hashes: dict[str, FileId],
    remaining_total_bytes: int,
    deadline_monotonic: float,
) -> tuple[FileMetadata, list[ValidationResult], int]:
    """Validate, stage, detect, inspect, and classify one untrusted file."""
    file_id = FileId.generate()
    validations: list[ValidationResult] = []
    raw_name = raw_path.name
    declared_ext = raw_path.suffix.lower()
    storage_key: str | None = None
    sha256: str | None = None
    size_bytes = 0
    detected_format = "unknown"
    has_macros = False
    display_name = "invalid_filename"
    ctx = LogContext(component="ingestion", job_id=job_id.value, stage="file_ingestion")

    try:
        # 1. Validate filename safety first (reject path traversal/control chars/reserved names).
        if ".." in raw_path.parts or "\x00" in str(raw_path):
            raise SecurityError(
                "Input path contains traversal segments or NUL bytes.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="The file path was rejected by security validation.",
            )
        display_name = _safe_display_name(raw_path)

        # 2. Check symlink, existence, file type, read permissions, and pre-flight size.
        if raw_path.is_symlink() and not options.allow_symlinks:
            raise SecurityError(
                "Symbolic link inputs are rejected by ingestion policy.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Symbolic link files are not accepted for ingestion.",
            )
        if not raw_path.exists():
            raise InputError(
                "Input file does not exist.",
                code=ErrorCode.FILE_NOT_FOUND,
                customer_message="The specified input file could not be found.",
            )
        if not raw_path.is_file():
            raise InputError(
                "Input path is not a regular file.",
                code=ErrorCode.UNREADABLE_FILE,
                customer_message="Only regular files can be ingested.",
            )
        try:
            stat_info = raw_path.stat()
        except PermissionError as exc:
            raise InfrastructureError(
                "Permission denied while accessing input file metadata.",
                code=ErrorCode.PERMISSION_DENIED,
                customer_message="The input file could not be accessed due to permissions.",
            ) from exc

        size_bytes = stat_info.st_size
        if size_bytes == 0:
            raise InputError(
                "Input file is empty (0 bytes).",
                code=ErrorCode.EMPTY_FILE,
                customer_message="The submitted file is empty.",
            )
        if size_bytes > limits.max_file_size_bytes:
            raise InputError(
                f"Input file size {size_bytes} exceeds limit {limits.max_file_size_bytes}.",
                code=ErrorCode.FILE_TOO_LARGE,
                customer_message="The file exceeds the maximum permitted file size.",
                details={"size_bytes": size_bytes, "max_bytes": limits.max_file_size_bytes},
            )
        if size_bytes > remaining_total_bytes:
            raise InputError(
                f"Input file size {size_bytes} exceeds remaining batch byte limit "
                f"{remaining_total_bytes}.",
                code=ErrorCode.FILE_LIMIT_EXCEEDED,
                customer_message="Adding this file exceeds the total batch size limit.",
                details={
                    "size_bytes": size_bytes,
                    "remaining_total_bytes": remaining_total_bytes,
                },
            )

        # 3. Stream-copy into isolated internal storage with SHA-256 and live size cap.
        allowed_cap = min(limits.max_file_size_bytes, remaining_total_bytes)
        storage_key, sha256, size_bytes = storage.stage_input_stream(
            job_id,
            file_id,
            raw_path,
            max_bytes=allowed_cap,
        )
        if size_bytes == 0:
            raise InputError(
                "Input file became empty during ingestion.",
                code=ErrorCode.EMPTY_FILE,
                customer_message="The submitted file is empty.",
            )

        staged_path = storage.resolve_internal_path(storage_key)

        # 4. Content-based format detection & extension-mismatch enforcement.
        detection = detect_file_format(
            staged_path,
            declared_filename=display_name,
            limits=limits,
        )
        detected_format = detection.detected_format
        has_macros = detection.has_macros

        if detection.extension_mismatch:
            raise SecurityError(
                f"Declared extension '{detection.declared_extension}' does not match detected "
                f"format '{detection.detected_format}': {detection.diagnostic}",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The file contents do not match its file extension.",
                details={
                    "declared_extension": detection.declared_extension,
                    "detected_format": detection.detected_format,
                },
            )

        allowed = {fmt.lower() for fmt in options.allowed_formats}
        if detected_format not in allowed:
            raise InputError(
                f"Detected format '{detected_format}' is not in allowed formats {sorted(allowed)}.",
                code=ErrorCode.UNSUPPORTED_FORMAT,
                customer_message=f"File format '{detected_format}' is not allowed.",
            )
        if detected_format == "xlsm" and not options.excel_allow_xlsm:
            raise InputError(
                "Macro-enabled workbooks (.xlsm) are disabled by ingestion policy.",
                code=ErrorCode.UNSUPPORTED_FORMAT,
                customer_message="Macro-enabled Excel workbooks (.xlsm) are not permitted.",
            )

        validations.append(
            make_validation(
                file_id=file_id,
                category=ValidationCategory.FORMAT,
                severity=ExceptionSeverity.INFO,
                message=f"File format verified as '{detected_format}'.",
                technical_diagnostic=detection.diagnostic,
                can_continue=True,
            )
        )

        # 5. Duplicate-upload check by SHA-256 hash.
        is_duplicate = False
        duplicate_of: FileId | None = None
        if sha256 in seen_hashes:
            is_duplicate = True
            duplicate_of = seen_hashes[sha256]
            if options.fail_on_duplicate_file:
                raise InputError(
                    f"Duplicate file content matches earlier file {duplicate_of.value}.",
                    code=ErrorCode.DUPLICATE_FILE,
                    customer_message="This file is a duplicate of another submitted file.",
                )
            validations.append(
                make_validation(
                    file_id=file_id,
                    category=ValidationCategory.FILE,
                    severity=ExceptionSeverity.WARNING,
                    message="Duplicate file content detected (identical SHA-256 hash).",
                    technical_diagnostic=f"Duplicate SHA-256 of {duplicate_of.value}.",
                    can_continue=True,
                )
            )

        # 6. Format-specific streaming inspection.
        csv_meta = None
        worksheets: tuple[WorksheetMetadata, ...] = ()
        if detected_format == "csv":
            csv_meta, reader_validations = inspect_csv(
                staged_path,
                file_id=file_id,
                limits=limits,
                options=options,
                deadline_monotonic=deadline_monotonic,
            )
            validations.extend(reader_validations)
        else:
            worksheets, reader_validations = inspect_excel(
                staged_path,
                file_id=file_id,
                limits=limits,
                options=options,
                has_macros=has_macros,
                deadline_monotonic=deadline_monotonic,
            )
            validations.extend(reader_validations)

        has_blocking_error = any(not v.can_continue for v in validations)
        if has_blocking_error:
            _cleanup_staged(storage, storage_key)
            meta = _build_rejected_metadata(
                file_id=file_id,
                display_name=display_name,
                declared_ext=declared_ext,
                detected_format=detected_format,
                size_bytes=size_bytes,
                sha256=sha256,
                validations=validations,
                has_macros=has_macros,
            )
            _logger.warning(
                "File rejected during structural validation",
                extra=ctx.to_extra(file_id=file_id.value, detected_format=detected_format),
            )
            return meta, validations, size_bytes

        # Register accepted hash only after validation passes so rejected files don't poison dedup.
        if sha256 not in seen_hashes:
            seen_hashes[sha256] = file_id

        warnings_count = sum(1 for v in validations if v.severity is ExceptionSeverity.WARNING)
        eligibility = (
            EligibilityStatus.ELIGIBLE_WITH_WARNINGS
            if warnings_count > 0
            else EligibilityStatus.ELIGIBLE
        )
        accepted = FileMetadata(
            file_id=file_id,
            original_filename=display_name,
            storage_key=storage_key,
            detected_format=detected_format,
            declared_extension=declared_ext,
            file_size_bytes=size_bytes,
            sha256=sha256,
            ingested_at=utc_now(),
            eligibility=eligibility,
            is_duplicate=is_duplicate,
            duplicate_of_file_id=duplicate_of,
            worksheet_count=len(worksheets) if detected_format in {"xlsx", "xlsm"} else None,
            worksheets=worksheets,
            csv_metadata=csv_meta,
            has_macros=has_macros,
            warnings_count=warnings_count,
            errors_count=0,
        )
        _logger.info(
            "File ingested and validated",
            extra=ctx.to_extra(
                file_id=file_id.value,
                detected_format=detected_format,
                eligibility=eligibility.value,
                size_bytes=size_bytes,
            ),
        )
        return accepted, validations, size_bytes

    except WorkoraError as exc:
        _cleanup_staged(storage, storage_key)
        category = (
            ValidationCategory.RESOURCE_LIMIT
            if exc.code
            in {
                ErrorCode.FILE_TOO_LARGE,
                ErrorCode.FILE_LIMIT_EXCEEDED,
                ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                ErrorCode.TIMEOUT_ERROR,
            }
            else ValidationCategory.FORMAT
            if exc.code
            in {
                ErrorCode.UNSUPPORTED_FORMAT,
                ErrorCode.INVALID_FILE_SIGNATURE,
                ErrorCode.ARCHIVE_BOMB_DETECTED,
                ErrorCode.MALICIOUS_FILE_DETECTED,
            }
            else ValidationCategory.FILE
        )
        severity = (
            ExceptionSeverity.CRITICAL
            if exc.code
            in {
                ErrorCode.MALICIOUS_FILE_DETECTED,
                ErrorCode.ARCHIVE_BOMB_DETECTED,
                ErrorCode.PATH_TRAVERSAL_DETECTED,
            }
            else ExceptionSeverity.ERROR
        )
        validations.append(
            make_validation(
                file_id=file_id,
                category=category,
                severity=severity,
                error_code=exc.code,
                message=exc.customer_message,
                technical_diagnostic=f"{exc.message} (raw_name_len={len(raw_name)})",
                can_continue=False,
            )
        )
        _logger.warning(
            "File ingestion rejected",
            extra=ctx.to_extra(file_id=file_id.value, error_code=exc.code.value),
        )
        return (
            _build_rejected_metadata(
                file_id=file_id,
                display_name=display_name,
                declared_ext=declared_ext,
                detected_format=detected_format,
                size_bytes=size_bytes,
                sha256=sha256,
                validations=validations,
                has_macros=has_macros,
            ),
            validations,
            0,
        )


def ingest_files(
    paths: Sequence[str | Path],
    *,
    limits: LimitsConfig,
    job_id: JobId | None = None,
    options: IngestionOptions | None = None,
    storage: LocalStorageBackend | None = None,
    workspace_dir: Path | None = None,
    existing_hashes: Iterable[str] = (),
    tenant_context: TenantExecutionContext | None = None,
) -> IngestionResult:
    """Ingest and validate one or more untrusted files independently of the CLI.

    When `storage` is omitted, a verified `TenantExecutionContext` is mandatory (no
    silent fallback to unscoped `LocalStorageBackend` or default tenant).
    """
    resolved_job_id = job_id if job_id is not None else JobId.generate()
    resolved_options = options if options is not None else IngestionOptions()
    ingestion_id = generate_ingestion_id()
    start_time = time.monotonic()
    deadline = start_time + limits.execution_timeout_seconds

    owns_tracemalloc = not tracemalloc.is_tracing()
    if owns_tracemalloc:
        tracemalloc.start()

    temp_root: Path | None = None
    active_storage = storage
    if active_storage is None:
        # P1.6: No silent fallback to unscoped LocalStorageBackend.
        verified_ctx = require_verified_tenant_context(tenant_context)
        if workspace_dir is not None:
            active_storage = TenantScopedStorageBackend(
                workspace_dir, verified_ctx
            ).as_isolated_backend()
        else:
            temp_root = Path(tempfile.mkdtemp(prefix="workora_ingest_"))
            active_storage = TenantScopedStorageBackend(
                temp_root, verified_ctx
            ).as_isolated_backend()
    elif isinstance(active_storage, TenantScopedStorageBackend):
        if tenant_context is not None:
            verified_ctx = require_verified_tenant_context(tenant_context)
            assert_registry_context_match(
                active_storage.context, verified_ctx, label="ingest_files"
            )
    else:
        require_isolated_local_storage(active_storage, label="ingest_files")

    accepted: list[FileMetadata] = []
    rejected: list[FileMetadata] = []
    all_validations: list[ValidationResult] = []
    seen_hashes: dict[str, FileId] = {h: FileId.generate() for h in existing_hashes}
    remaining_bytes = limits.max_total_input_bytes
    had_unexpected_error = False

    try:
        for index, item in enumerate(paths, start=1):
            raw_path = Path(item)
            if index > limits.max_file_count:
                file_id = FileId.generate()
                try:
                    display = _safe_display_name(raw_path)
                except SecurityError:
                    display = "invalid_filename"
                issue = make_validation(
                    file_id=file_id,
                    category=ValidationCategory.RESOURCE_LIMIT,
                    severity=ExceptionSeverity.ERROR,
                    error_code=ErrorCode.FILE_LIMIT_EXCEEDED,
                    message=(
                        f"File count exceeds the maximum permitted limit of "
                        f"{limits.max_file_count} files."
                    ),
                    technical_diagnostic=(
                        f"File index {index} > max_file_count={limits.max_file_count}."
                    ),
                    can_continue=False,
                )
                all_validations.append(issue)
                rejected.append(
                    _build_rejected_metadata(
                        file_id=file_id,
                        display_name=display,
                        declared_ext=raw_path.suffix.lower(),
                        detected_format="unknown",
                        size_bytes=0,
                        sha256=None,
                        validations=[issue],
                    )
                )
                continue

            meta, file_validations, consumed = _ingest_single_file(
                raw_path,
                job_id=resolved_job_id,
                limits=limits,
                options=resolved_options,
                storage=active_storage,
                seen_hashes=seen_hashes,
                remaining_total_bytes=remaining_bytes,
                deadline_monotonic=deadline,
            )
            all_validations.extend(file_validations)
            if meta.eligibility is EligibilityStatus.REJECTED:
                rejected.append(meta)
            else:
                accepted.append(meta)
                remaining_bytes = max(0, remaining_bytes - consumed)
    except Exception:
        had_unexpected_error = True
        raise
    finally:
        if temp_root is not None and temp_root.exists():
            safe_rmtree_under_root(temp_root.parent, temp_root)
        elif (
            had_unexpected_error
            and resolved_options.cleanup_temp_on_error
            and storage is not None
        ):
            eff_root = (
                storage.tenant_root_dir
                if isinstance(storage, TenantScopedStorageBackend)
                else require_isolated_local_storage(storage, label="ingest_files_cleanup")
            )
            safe_rmtree_under_root(
                eff_root, eff_root / "inputs" / resolved_job_id.value
            )

        peak_bytes: int | None = None
        if owns_tracemalloc:
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()

    duration_ms = int((time.monotonic() - start_time) * 1000)
    return IngestionResult(
        ingestion_id=ingestion_id,
        job_id=resolved_job_id,
        accepted_files=tuple(accepted),
        rejected_files=tuple(rejected),
        validation_results=tuple(all_validations),
        duration_ms=duration_ms,
        peak_memory_bytes=peak_bytes,
    )
