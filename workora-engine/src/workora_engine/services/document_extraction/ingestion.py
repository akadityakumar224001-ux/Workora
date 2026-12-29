"""DEX-1 document ingestion and security validation service.

Handles single documents, binary streams, local paths (with symlink refusal), and
bounded concurrent bulk batches with quarantine isolation, streaming SHA-256 hashing,
duplicate classification, persistent metadata, and auditable status transitions.

Does NOT perform OCR, PDF text extraction, classification, or field extraction.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
import threading
import time
import tracemalloc
import unicodedata
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PureWindowsPath
from typing import BinaryIO, Final

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    SecurityError,
    WorkoraError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId, utc_now
from workora_engine.core.security import resolve_safe_path, validate_identifier
from workora_engine.core.status import ExceptionSeverity
from workora_engine.ingestion.detector import detect_document_format
from workora_engine.services.document_extraction.metadata_store import DocumentMetadataStore
from workora_engine.services.document_extraction.models import (
    DocumentBatchResult,
    DocumentCheckCategory,
    DocumentCheckResult,
    DocumentFormat,
    DocumentIngestionConfig,
    DocumentMetadata,
    DocumentResourceMeasurements,
    DocumentSubmission,
    DocumentValidationResult,
    DocumentValidationStatus,
    DuplicatePolicy,
    DuplicateRelation,
    ImageInspectionInfo,
    PdfInspectionInfo,
    generate_batch_id,
    generate_doc_check_id,
    generate_document_id,
    validate_document_transition,
)
from workora_engine.services.document_extraction.validators import (
    ImageInspector,
    PdfInspector,
    StdlibImageInspector,
    StdlibPdfInspector,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant_local import require_isolated_local_storage

_logger = get_logger("services.document_extraction.ingestion")

_BIDI_CONTROL_CHARS: Final[frozenset[str]] = frozenset(
    {
        "\u200e",
        "\u200f",
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
    }
)
_WINDOWS_RESERVED_STEMS: Final[frozenset[str]] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _make_check(
    category: DocumentCheckCategory,
    severity: ExceptionSeverity,
    message: str,
    *,
    passed: bool,
    error_code: ErrorCode | None = None,
    diagnostic: str = "",
) -> DocumentCheckResult:
    return DocumentCheckResult(
        check_id=generate_doc_check_id(),
        category=category,
        severity=severity,
        error_code=error_code,
        message=message,
        technical_diagnostic=diagnostic or message,
        passed=passed,
    )


def _safe_source_ref(raw_ref: str | None, fallback: str) -> str:
    if not raw_ref or not raw_ref.strip():
        return fallback
    cleaned = raw_ref.strip()
    if cleaned.startswith("/") or "\\" in cleaned or ".." in cleaned:
        return fallback
    win = PureWindowsPath(cleaned)
    if win.drive or win.is_absolute():
        return fallback
    return cleaned[:160]


def _inspect_filename(
    raw_name: str | None, config: DocumentIngestionConfig
) -> tuple[str, str]:
    """Validate an untrusted filename while preserving safe Unicode display names.

    Returns `(display_name, declared_name_for_ext)`. Never used as a filesystem path.
    """
    if raw_name is None or not raw_name.strip():
        if config.allow_missing_filename:
            return "unnamed_document", ""
        raise InputError(
            "Filename is required by ingestion policy.",
            code=ErrorCode.UNREADABLE_FILE,
            customer_message="A filename is required for document submission.",
        )

    if "\x00" in raw_name or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
        raise SecurityError(
            "Filename contains disallowed control characters.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="The submitted filename contains invalid characters.",
        )
    if any(ch in _BIDI_CONTROL_CHARS for ch in raw_name):
        raise SecurityError(
            "Filename contains disallowed bidirectional control characters.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="The submitted filename contains unsafe characters.",
        )
    if "/" in raw_name or "\\" in raw_name:
        raise SecurityError(
            "Filename must not contain path separators.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="The submitted filename is not permitted.",
        )

    normalized = unicodedata.normalize("NFC", raw_name.strip())
    if normalized in {".", ".."} or normalized.startswith(".") or normalized.endswith("."):
        raise SecurityError(
            "Filename uses disallowed dot placement or traversal token.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="The submitted filename is not permitted.",
        )
    if ".." in normalized.split("/") or ".." in normalized.split("\\"):
        raise SecurityError(
            "Filename contains traversal sequence.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="The submitted filename is not permitted.",
        )
    if len(normalized) > config.max_filename_length:
        raise InputError(
            f"Filename length ({len(normalized)}) exceeds max_filename_length "
            f"({config.max_filename_length}).",
            code=ErrorCode.FILE_LIMIT_EXCEEDED,
            customer_message="The submitted filename exceeds the maximum allowed length.",
        )

    stem = normalized.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_STEMS:
        raise SecurityError(
            "Filename uses a reserved operating-system device name.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="The submitted filename is not permitted.",
        )

    return normalized, normalized


def _workspace_storage_bytes(storage: LocalStorageBackend) -> int:
    total = 0
    root = require_isolated_local_storage(storage, label="document_ingestion")
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for fname in filenames:
            if fname.startswith(".tmp_") or fname.startswith(".docstage_"):
                continue
            full = Path(dirpath) / fname
            try:
                st = os.lstat(full)
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
            except OSError:
                continue
    return total


def _stage_stream_no_overwrite(
    storage: LocalStorageBackend,
    storage_key: str,
    stream: BinaryIO,
    *,
    max_bytes: int,
    chunk_size: int,
    remaining_batch_bytes: int | None = None,
    remaining_storage_bytes: int | None = None,
) -> tuple[str, int]:
    """Stream untrusted bytes into isolated 0o600 storage without overwriting existing objects."""
    root = require_isolated_local_storage(storage, label="document_ingestion")
    target = resolve_safe_path(root, storage_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    if target.exists():
        raise InfrastructureError(
            "Refusing to overwrite existing staged document object.",
            code=ErrorCode.STORAGE_UNAVAILABLE,
        )

    digest = hashlib.sha256()
    total_bytes = 0
    tmp_path: Path | None = None
    effective_cap = max_bytes
    if remaining_batch_bytes is not None:
        effective_cap = min(effective_cap, remaining_batch_bytes)
    if remaining_storage_bytes is not None:
        effective_cap = min(effective_cap, remaining_storage_bytes)

    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=".docstage_",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            while True:
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise InputError(
                        f"Document exceeded max_document_size_bytes ({max_bytes}).",
                        code=ErrorCode.FILE_TOO_LARGE,
                        customer_message="The document exceeds the maximum permitted size.",
                        details={"max_bytes": max_bytes},
                    )
                if remaining_batch_bytes is not None and total_bytes > remaining_batch_bytes:
                    raise InputError(
                        "Batch exceeded configured max_batch_bytes limit.",
                        code=ErrorCode.FILE_LIMIT_EXCEEDED,
                        customer_message="The batch exceeds the maximum permitted total size.",
                    )
                if remaining_storage_bytes is not None and total_bytes > remaining_storage_bytes:
                    raise InfrastructureError(
                        "Workspace storage limit (max_storage_bytes) exceeded.",
                        code=ErrorCode.DISK_FULL,
                        customer_message="Insufficient storage space to accept this document.",
                    )
                if total_bytes > effective_cap:
                    raise InputError(
                        "Document exceeded effective size limit.",
                        code=ErrorCode.FILE_TOO_LARGE,
                        customer_message="The document exceeds the maximum permitted size.",
                    )
                digest.update(chunk)
                tmp_file.write(chunk)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.chmod(tmp_path, 0o600)
        try:
            os.link(tmp_path, target)
            tmp_path.unlink(missing_ok=True)
            tmp_path = None
        except FileExistsError as exc:
            raise InfrastructureError(
                "Refusing to overwrite existing document object.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
            ) from exc
    except PermissionError as exc:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise InfrastructureError(
            f"Permission denied while staging document: {type(exc).__name__}",
            code=ErrorCode.PERMISSION_DENIED,
            customer_message="A storage permission error prevented saving the document.",
        ) from exc
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        if exc.errno == 28:
            raise InfrastructureError(
                "Insufficient disk space while staging document.",
                code=ErrorCode.DISK_FULL,
                customer_message="Insufficient disk space prevented saving the document.",
                details={"os_errno": exc.errno},
            ) from exc
        raise InfrastructureError(
            f"Storage error while staging document: {type(exc).__name__}",
            code=ErrorCode.STORAGE_UNAVAILABLE,
            customer_message="A storage error interrupted document ingestion.",
            details={"os_errno": exc.errno},
        ) from exc
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    return digest.hexdigest(), total_bytes


def _move_to_quarantine(
    storage: LocalStorageBackend,
    *,
    job_id: JobId,
    document_id: str,
    staged_key: str,
) -> str:
    """Atomically isolate a rejected/suspicious document under `quarantine/<job_id>/`."""
    root = require_isolated_local_storage(storage, label="document_ingestion")
    q_key = f"quarantine/{job_id.value}/{document_id}.bin"
    src = resolve_safe_path(root, staged_key)
    dst = resolve_safe_path(root, q_key)
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(dst.parent, 0o700)
    if dst.exists():
        raise InfrastructureError(
            "Refusing to overwrite existing quarantined object.",
            code=ErrorCode.STORAGE_UNAVAILABLE,
        )
    os.replace(src, dst)
    os.chmod(dst, 0o600)
    return q_key


def _check_free_disk(storage: LocalStorageBackend, required_bytes: int) -> None:
    root = require_isolated_local_storage(storage, label="document_ingestion")
    if required_bytes <= 0:
        return
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        return
    if usage.free < required_bytes:
        raise InfrastructureError(
            "Insufficient free disk space to stage document.",
            code=ErrorCode.DISK_FULL,
            customer_message="Insufficient disk space prevented accepting the document.",
        )


class _BatchTracker:
    """Thread-safe budget and duplicate coordination across a single batch."""

    def __init__(self, initial_storage_bytes: int, max_batch_bytes: int, max_storage_bytes: int):
        self._lock = threading.Lock()
        self._batch_bytes = 0
        self._storage_bytes = initial_storage_bytes
        self._max_batch_bytes = max_batch_bytes
        self._max_storage_bytes = max_storage_bytes

    def remaining_budgets(self) -> tuple[int, int]:
        with self._lock:
            return (
                max(0, self._max_batch_bytes - self._batch_bytes),
                max(0, self._max_storage_bytes - self._storage_bytes),
            )

    def commit_bytes(self, size_bytes: int) -> None:
        with self._lock:
            self._batch_bytes += size_bytes
            self._storage_bytes += size_bytes

    @property
    def total_batch_bytes(self) -> int:
        with self._lock:
            return self._batch_bytes


def _classify_duplicate(
    metadata_store: DocumentMetadataStore,
    *,
    sha256_hex: str,
    display_name: str,
    has_real_filename: bool,
) -> tuple[DuplicateRelation, str | None]:
    """Classify document-level SHA-256 and filename duplication against prior records."""
    hash_matches = metadata_store.find_by_sha256(sha256_hex)
    if hash_matches:
        casefolded = display_name.casefold()
        for existing in hash_matches:
            existing_name = existing.get("original_filename")
            if (
                has_real_filename
                and isinstance(existing_name, str)
                and existing_name.casefold() == casefolded
            ):
                return DuplicateRelation.IDENTICAL_CONTENT, str(existing["document_id"])
        return (
            DuplicateRelation.DIFFERENT_FILENAME_SAME_CONTENT,
            str(hash_matches[0]["document_id"]),
        )

    if has_real_filename:
        name_matches = metadata_store.find_by_filename(display_name)
        if name_matches:
            return (
                DuplicateRelation.SAME_FILENAME_DIFFERENT_CONTENT,
                str(name_matches[0]["document_id"]),
            )

    return DuplicateRelation.NEW_DOCUMENT, None


def _record_transition(
    history: list[dict[str, str]],
    metadata_store: DocumentMetadataStore,
    *,
    job_id: JobId,
    document_id: str,
    current: DocumentValidationStatus,
    target: DocumentValidationStatus,
    reason: str,
) -> DocumentValidationStatus:
    validate_document_transition(current, target, document_id=document_id)
    entry = {
        "from_status": current.value,
        "to_status": target.value,
        "reason": reason,
        "timestamp": utc_now().isoformat(),
    }
    history.append(entry)
    metadata_store.record_audit_event(
        job_id.value,
        document_id,
        "status_transition",
        from_status=current.value,
        to_status=target.value,
        details={"reason": reason},
    )
    return target


def _ingest_one(
    submission: DocumentSubmission,
    *,
    job_id: JobId,
    storage: LocalStorageBackend,
    metadata_store: DocumentMetadataStore,
    config: DocumentIngestionConfig,
    pdf_inspector: PdfInspector,
    image_inspector: ImageInspector,
    execution_id: ExecutionId | None = None,
    batch_id: str | None = None,
    fallback_source_ref: str = "single_submission",
    batch_tracker: _BatchTracker | None = None,
    dup_lock: threading.Lock | None = None,
) -> DocumentValidationResult:
    started = time.monotonic()
    doc_id = generate_document_id()
    internal_filename = f"{doc_id}.bin"
    staged_key: str | None = None
    quarantine_key: str | None = None
    quarantine_reason: str | None = None
    checks: list[DocumentCheckResult] = []
    warnings: list[str] = []
    error_codes: list[ErrorCode] = []
    history: list[dict[str, str]] = []
    display_name: str | None = None
    has_real_filename = False
    detected_format: DocumentFormat | None = None
    sha256_hex: str | None = None
    size_bytes = 0
    bytes_read = 0
    pdf_info: PdfInspectionInfo | None = None
    image_info: ImageInspectionInfo | None = None
    dup_relation = DuplicateRelation.NEW_DOCUMENT
    dup_of_id: str | None = None
    source_ref = _safe_source_ref(submission.source_reference, fallback_source_ref)

    status = DocumentValidationStatus.RECEIVED
    metadata_store.record_audit_event(
        job_id.value,
        doc_id,
        "document_received",
        to_status=status.value,
        details={"source_reference": source_ref, "batch_id": batch_id},
    )
    history.append(
        {
            "from_status": "",
            "to_status": status.value,
            "reason": "Submission received",
            "timestamp": utc_now().isoformat(),
        }
    )

    should_quarantine = False
    is_infra_failure = False

    try:
        status = _record_transition(
            history,
            metadata_store,
            job_id=job_id,
            document_id=doc_id,
            current=status,
            target=DocumentValidationStatus.VALIDATING,
            reason="Starting security and format validation",
        )

        # 1. Validate filename (never used as filesystem path).
        raw_name = submission.original_filename
        if raw_name is None and submission.source_path is not None:
            raw_name = submission.source_path.name
        display_name, declared_for_ext = _inspect_filename(raw_name, config)
        has_real_filename = bool(declared_for_ext)
        if not has_real_filename:
            warnings.append("Document submitted without a filename; format detected by content.")
            checks.append(
                _make_check(
                    DocumentCheckCategory.FILE,
                    ExceptionSeverity.WARNING,
                    "Document submitted without a filename; assigned safe internal identifier.",
                    passed=True,
                )
            )
        else:
            checks.append(
                _make_check(
                    DocumentCheckCategory.FILE,
                    ExceptionSeverity.INFO,
                    "Filename passed safety and length validation.",
                    passed=True,
                )
            )

        # 2. Check workspace storage and local-path safety (symlinks, non-regular files, size).
        if batch_tracker is not None:
            rem_batch, rem_storage = batch_tracker.remaining_budgets()
        else:
            rem_batch = None
            used_now = _workspace_storage_bytes(storage)
            rem_storage = max(0, config.max_storage_bytes - used_now)

        if submission.source_path is not None:
            src_path = submission.source_path
            try:
                lst = os.lstat(src_path)
            except FileNotFoundError as exc:
                raise InputError(
                    "Submitted document path does not exist.",
                    code=ErrorCode.FILE_NOT_FOUND,
                    customer_message="The submitted document could not be found.",
                ) from exc
            except PermissionError as exc:
                raise InfrastructureError(
                    "Permission denied accessing submitted document path.",
                    code=ErrorCode.PERMISSION_DENIED,
                    customer_message="Permission denied while reading the submitted document.",
                ) from exc

            if stat.S_ISLNK(lst.st_mode):
                raise SecurityError(
                    "Symbolic link document inputs are not permitted.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    customer_message="Symbolic links are not permitted for document ingestion.",
                )
            if not stat.S_ISREG(lst.st_mode):
                raise SecurityError(
                    "Submitted document path is not a regular file.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    customer_message="Only regular files are permitted for document ingestion.",
                )
            if lst.st_size == 0:
                raise InputError(
                    "Document contains zero bytes.",
                    code=ErrorCode.EMPTY_FILE,
                    customer_message="The submitted document is empty.",
                )
            if lst.st_size > config.max_document_size_bytes:
                raise InputError(
                    f"Document size ({lst.st_size}) exceeds max_document_size_bytes "
                    f"({config.max_document_size_bytes}).",
                    code=ErrorCode.FILE_TOO_LARGE,
                    customer_message="The document exceeds the maximum permitted size.",
                    details={"size_bytes": lst.st_size},
                )
            if rem_batch is not None and lst.st_size > rem_batch:
                raise InputError(
                    "Document would exceed configured max_batch_bytes limit.",
                    code=ErrorCode.FILE_LIMIT_EXCEEDED,
                    customer_message="The batch exceeds the maximum permitted total size.",
                )
            if lst.st_size > rem_storage:
                raise InfrastructureError(
                    "Document would exceed configured max_storage_bytes limit.",
                    code=ErrorCode.DISK_FULL,
                    customer_message="Insufficient storage space to accept this document.",
                )
            _check_free_disk(storage, lst.st_size)

        # 3. Atomic no-overwrite streaming stage + SHA-256 hashing.
        candidate_key = f"inputs/{job_id.value}/{internal_filename}"
        if submission.source_path is not None:
            try:
                with submission.source_path.open("rb") as handle:
                    sha256_hex, size_bytes = _stage_stream_no_overwrite(
                        storage,
                        candidate_key,
                        handle,
                        max_bytes=config.max_document_size_bytes,
                        chunk_size=config.chunk_size_bytes,
                        remaining_batch_bytes=rem_batch,
                        remaining_storage_bytes=rem_storage,
                    )
            except PermissionError as exc:
                raise InfrastructureError(
                    "Permission denied reading source document.",
                    code=ErrorCode.PERMISSION_DENIED,
                    customer_message="Permission denied while reading the submitted document.",
                ) from exc
        else:
            input_stream = submission.stream
            if input_stream is None:
                raise InputError(
                    "Submission stream is missing.",
                    code=ErrorCode.UNREADABLE_FILE,
                    customer_message="The submitted document stream could not be read.",
                )
            sha256_hex, size_bytes = _stage_stream_no_overwrite(
                storage,
                candidate_key,
                input_stream,
                max_bytes=config.max_document_size_bytes,
                chunk_size=config.chunk_size_bytes,
                remaining_batch_bytes=rem_batch,
                remaining_storage_bytes=rem_storage,
            )

        bytes_read = size_bytes
        staged_key = candidate_key
        if batch_tracker is not None:
            batch_tracker.commit_bytes(size_bytes)

        if size_bytes == 0:
            raise InputError(
                "Document contains zero bytes.",
                code=ErrorCode.EMPTY_FILE,
                customer_message="The submitted document is empty.",
            )

        metadata_store.record_audit_event(
            job_id.value,
            doc_id,
            "sha256_computed",
            details={"sha256": sha256_hex, "size_bytes": size_bytes},
        )

        # Verify caller-supplied checksum if present.
        if submission.expected_sha256 is not None:
            if sha256_hex != submission.expected_sha256.lower():
                raise SecurityError(
                    "Computed SHA-256 does not match expected checksum.",
                    code=ErrorCode.HASH_MISMATCH,
                    customer_message="Document integrity verification failed (checksum mismatch).",
                )

        staged_path = storage.resolve_internal_path(staged_key)

        # 4. Content-based format detection (never trusts extension alone).
        allowed_strs = frozenset(fmt.value for fmt in config.allowed_formats)
        detection = detect_document_format(
            staged_path,
            declared_filename=declared_for_ext,
            allowed_formats=allowed_strs,
            reject_extension_mismatch=config.reject_extension_mismatch,
        )
        detected_format = DocumentFormat(detection.detected_format)
        if detection.extension_mismatch:
            warnings.append(detection.diagnostic)
            checks.append(
                _make_check(
                    DocumentCheckCategory.FORMAT,
                    ExceptionSeverity.WARNING,
                    "Document extension does not match detected content format.",
                    passed=True,
                    diagnostic=detection.diagnostic,
                )
            )
        else:
            checks.append(
                _make_check(
                    DocumentCheckCategory.FORMAT,
                    ExceptionSeverity.INFO,
                    f"Detected supported format '{detected_format.value}' from content signature.",
                    passed=True,
                    diagnostic=detection.diagnostic,
                )
            )

        # 5. Format-specific structural validation (no text extraction or OCR).
        if detected_format is DocumentFormat.PDF:
            pdf_info = pdf_inspector.inspect(staged_path, config)
            warnings.extend(pdf_info.warnings)
            if not pdf_info.has_eof_marker:
                raise InputError(
                    "PDF is missing %%EOF marker (truncated or corrupted).",
                    code=ErrorCode.CORRUPTED_FILE,
                    customer_message="The PDF document is truncated or corrupted.",
                )
            if not pdf_info.has_xref or not pdf_info.has_objects:
                raise InputError(
                    "PDF is missing required xref table or object definitions.",
                    code=ErrorCode.CORRUPTED_FILE,
                    customer_message="The PDF structure is invalid or corrupted.",
                )
            if pdf_info.active_content_flags:
                flag_list = ", ".join(pdf_info.active_content_flags)
                if config.reject_active_pdf_content:
                    raise SecurityError(
                        f"Active PDF content detected: {flag_list}",
                        code=ErrorCode.ACTIVE_CONTENT_DETECTED,
                        customer_message=(
                            "The PDF contains active scripts or embedded actions and was rejected."
                        ),
                        details={"active_content_flags": list(pdf_info.active_content_flags)},
                    )
                warnings.append(f"Active PDF content tokens detected (not executed): {flag_list}")
            if pdf_info.is_encrypted or pdf_info.requires_password:
                raise InputError(
                    "PDF is encrypted or password-protected.",
                    code=ErrorCode.PDF_ENCRYPTED,
                    customer_message=(
                        "Encrypted or password-protected PDFs cannot be processed automatically."
                    ),
                )
            if pdf_info.page_count is not None:
                if pdf_info.page_count == 0 and pdf_info.page_count_exact:
                    raise InputError(
                        "PDF contains zero pages.",
                        code=ErrorCode.PDF_ZERO_PAGES,
                        customer_message="The PDF document contains zero pages.",
                    )
                if pdf_info.page_count > config.max_pdf_pages:
                    raise InputError(
                        f"PDF page count ({pdf_info.page_count}) exceeds max_pdf_pages "
                        f"({config.max_pdf_pages}).",
                        code=ErrorCode.PDF_PAGE_LIMIT_EXCEEDED,
                        customer_message="The PDF exceeds the maximum permitted page count.",
                        details={"page_count": pdf_info.page_count},
                    )
            if (
                pdf_info.declared_pages_count is not None
                and pdf_info.declared_pages_count > config.max_pdf_pages
            ):
                raise InputError(
                    f"PDF declared /Count ({pdf_info.declared_pages_count}) exceeds "
                    f"max_pdf_pages ({config.max_pdf_pages}).",
                    code=ErrorCode.PDF_PAGE_LIMIT_EXCEEDED,
                    customer_message="The PDF exceeds the maximum permitted page count.",
                    details={"declared_pages_count": pdf_info.declared_pages_count},
                )
            if pdf_info.unusual_metadata_flags:
                warnings.append(
                    "Unusual PDF metadata detected: "
                    + ", ".join(pdf_info.unusual_metadata_flags)
                )
            checks.append(
                _make_check(
                    DocumentCheckCategory.PDF_STRUCTURE,
                    ExceptionSeverity.INFO if not pdf_info.warnings else ExceptionSeverity.WARNING,
                    "PDF structural validation passed (no active content executed).",
                    passed=True,
                )
            )
        else:
            image_info = image_inspector.inspect(staged_path, detected_format, config)
            warnings.extend(image_info.warnings)
            checks.append(
                _make_check(
                    DocumentCheckCategory.IMAGE_STRUCTURE,
                    (
                        ExceptionSeverity.INFO
                        if not image_info.warnings
                        else ExceptionSeverity.WARNING
                    ),
                    f"Image structural validation passed ({image_info.frame_count} frame(s)).",
                    passed=True,
                )
            )

        # 6. Duplicate-content classification (atomic check + commit against store under lock).
        resolved_sha = sha256_hex
        resolved_name = display_name

        def _commit_with_duplicate_check() -> DocumentMetadata:
            nonlocal status, staged_key, quarantine_key, quarantine_reason
            nonlocal dup_relation, dup_of_id, should_quarantine
            dup_relation, dup_of_id = _classify_duplicate(
                metadata_store,
                sha256_hex=resolved_sha,
                display_name=resolved_name,
                has_real_filename=has_real_filename,
            )
            if dup_relation in {
                DuplicateRelation.IDENTICAL_CONTENT,
                DuplicateRelation.DIFFERENT_FILENAME_SAME_CONTENT,
            }:
                msg = (
                    f"Document content matches prior document '{dup_of_id}' "
                    f"({dup_relation.value})."
                )
                if config.duplicate_policy is DuplicatePolicy.ALLOW_WITH_WARNING:
                    warnings.append(msg)
                    checks.append(
                        _make_check(
                            DocumentCheckCategory.DUPLICATE,
                            ExceptionSeverity.WARNING,
                            "Duplicate content detected; retained and allowed with warning.",
                            passed=True,
                            diagnostic=msg,
                        )
                    )
                    target_status = DocumentValidationStatus.ACCEPTED_WITH_WARNINGS
                elif config.duplicate_policy is DuplicatePolicy.MARK_DUPLICATE:
                    warnings.append(msg)
                    checks.append(
                        _make_check(
                            DocumentCheckCategory.DUPLICATE,
                            ExceptionSeverity.WARNING,
                            "Duplicate content detected; marked ineligible for re-processing.",
                            passed=True,
                            error_code=ErrorCode.DUPLICATE_FILE,
                            diagnostic=msg,
                        )
                    )
                    error_codes.append(ErrorCode.DUPLICATE_FILE)
                    target_status = DocumentValidationStatus.DUPLICATE_CONTENT
                else:
                    error_codes.append(ErrorCode.DUPLICATE_FILE)
                    checks.append(
                        _make_check(
                            DocumentCheckCategory.DUPLICATE,
                            ExceptionSeverity.ERROR,
                            "Duplicate document rejected by configured policy.",
                            passed=False,
                            error_code=ErrorCode.DUPLICATE_FILE,
                            diagnostic=msg,
                        )
                    )
                    if config.quarantine_rejected_documents:
                        should_quarantine = True
                        quarantine_reason = "Duplicate content rejected by policy"
                        target_status = DocumentValidationStatus.QUARANTINED
                    else:
                        target_status = DocumentValidationStatus.REJECTED
            elif dup_relation is DuplicateRelation.SAME_FILENAME_DIFFERENT_CONTENT:
                msg = (
                    f"Filename matches prior document '{dup_of_id}' with different SHA-256 content."
                )
                warnings.append(msg)
                checks.append(
                    _make_check(
                        DocumentCheckCategory.DUPLICATE,
                        ExceptionSeverity.WARNING,
                        "Same filename submitted with different content; both preserved.",
                        passed=True,
                        diagnostic=msg,
                    )
                )
                target_status = DocumentValidationStatus.ACCEPTED_WITH_WARNINGS
            else:
                checks.append(
                    _make_check(
                        DocumentCheckCategory.DUPLICATE,
                        ExceptionSeverity.INFO,
                        "No prior content-hash match detected.",
                        passed=True,
                    )
                )
                target_status = (
                    DocumentValidationStatus.ACCEPTED_WITH_WARNINGS
                    if warnings
                    else DocumentValidationStatus.ACCEPTED
                )

            if should_quarantine and staged_key is not None:
                quarantine_key = _move_to_quarantine(
                    storage, job_id=job_id, document_id=doc_id, staged_key=staged_key
                )
                staged_key = None
            elif target_status is DocumentValidationStatus.REJECTED and staged_key is not None:
                storage.delete_object(staged_key)
                staged_key = None

            status = _record_transition(
                history,
                metadata_store,
                job_id=job_id,
                document_id=doc_id,
                current=status,
                target=target_status,
                reason=f"Validation completed ({target_status.value})",
            )
            eligible = target_status in {
                DocumentValidationStatus.ACCEPTED,
                DocumentValidationStatus.ACCEPTED_WITH_WARNINGS,
            }
            page_count = pdf_info.page_count if pdf_info is not None else None
            stored_internal_name = (
                internal_filename if staged_key or quarantine_key else None
            )
            meta = DocumentMetadata(
                document_id=doc_id,
                job_id=job_id,
                execution_id=execution_id,
                batch_id=batch_id,
                original_filename=resolved_name,
                internal_storage_filename=stored_internal_name,
                storage_key=staged_key,
                quarantine_key=quarantine_key,
                detected_format=detected_format,
                mime_type=detected_format.mime_type,
                file_size_bytes=size_bytes,
                sha256=resolved_sha,
                ingested_at=utc_now(),
                status=status,
                eligible_for_processing=eligible,
                page_count=page_count,
                source_reference=source_ref,
                duplicate_relation=dup_relation,
                duplicate_of_document_id=dup_of_id,
                warnings=tuple(warnings),
                error_codes=tuple(error_codes),
                status_history=tuple(history),
                quarantine_reason=quarantine_reason,
                pdf_info=pdf_info,
                image_info=image_info,
            )
            metadata_store.save_document(meta)
            return meta

        if dup_lock is not None:
            with dup_lock:
                metadata = _commit_with_duplicate_check()
        else:
            metadata = _commit_with_duplicate_check()

        if should_quarantine:
            metadata_store.record_quarantine(
                job_id=job_id.value,
                document_id=doc_id,
                reason=quarantine_reason or "Rejected by duplicate policy",
                error_codes=tuple(code.value for code in error_codes),
                quarantine_key=quarantine_key,
                sha256=sha256_hex,
                original_filename=display_name,
            )

    except WorkoraError as exc:
        error_codes.append(exc.code)
        cat = (
            DocumentCheckCategory.SECURITY
            if isinstance(exc, SecurityError)
            else (
                DocumentCheckCategory.STORAGE
                if isinstance(exc, InfrastructureError)
                else DocumentCheckCategory.FILE
            )
        )
        sev = (
            ExceptionSeverity.CRITICAL
            if isinstance(exc, SecurityError)
            else ExceptionSeverity.ERROR
        )
        checks.append(
            _make_check(
                cat,
                sev,
                exc.customer_message,
                passed=False,
                error_code=exc.code,
                diagnostic=exc.message,
            )
        )
        is_infra_failure = isinstance(exc, InfrastructureError)
        quarantine_reason = f"{exc.code.value}: {exc.customer_message}"
        if not is_infra_failure and config.quarantine_rejected_documents:
            if staged_key is not None:
                key_to_remove = staged_key
                try:
                    quarantine_key = _move_to_quarantine(
                        storage, job_id=job_id, document_id=doc_id, staged_key=key_to_remove
                    )
                    staged_key = None
                except InfrastructureError:
                    storage.delete_object(key_to_remove)
                    staged_key = None
            target_status = DocumentValidationStatus.QUARANTINED
            metadata_store.record_quarantine(
                job_id=job_id.value,
                document_id=doc_id,
                reason=quarantine_reason,
                error_codes=tuple(code.value for code in error_codes),
                quarantine_key=quarantine_key,
                sha256=sha256_hex,
                original_filename=display_name,
            )
        else:
            if staged_key is not None:
                storage.delete_object(staged_key)
                staged_key = None
            target_status = (
                DocumentValidationStatus.FAILED
                if is_infra_failure
                else DocumentValidationStatus.REJECTED
            )

        status = _record_transition(
            history,
            metadata_store,
            job_id=job_id,
            document_id=doc_id,
            current=status,
            target=target_status,
            reason=exc.code.value,
        )
        metadata = DocumentMetadata(
            document_id=doc_id,
            job_id=job_id,
            execution_id=execution_id,
            batch_id=batch_id,
            original_filename=display_name,
            internal_storage_filename=(
                internal_filename if staged_key or quarantine_key else None
            ),
            storage_key=staged_key,
            quarantine_key=quarantine_key,
            detected_format=detected_format,
            mime_type=detected_format.mime_type if detected_format is not None else None,
            file_size_bytes=size_bytes,
            sha256=sha256_hex,
            ingested_at=utc_now(),
            status=status,
            eligible_for_processing=False,
            page_count=pdf_info.page_count if pdf_info is not None else None,
            source_reference=source_ref,
            duplicate_relation=dup_relation,
            duplicate_of_document_id=dup_of_id,
            warnings=tuple(warnings),
            error_codes=tuple(error_codes),
            status_history=tuple(history),
            quarantine_reason=(
                quarantine_reason
                if target_status is DocumentValidationStatus.QUARANTINED
                else None
            ),
            pdf_info=pdf_info,
            image_info=image_info,
        )
        metadata_store.save_document(metadata)

    except Exception as exc:
        if staged_key is not None:
            storage.delete_object(staged_key)
            staged_key = None
        error_codes.append(ErrorCode.UNEXPECTED_ERROR)
        checks.append(
            _make_check(
                DocumentCheckCategory.STORAGE,
                ExceptionSeverity.CRITICAL,
                "An unexpected error occurred during document ingestion.",
                passed=False,
                error_code=ErrorCode.UNEXPECTED_ERROR,
                diagnostic=f"{type(exc).__name__}",
            )
        )
        status = _record_transition(
            history,
            metadata_store,
            job_id=job_id,
            document_id=doc_id,
            current=status,
            target=DocumentValidationStatus.FAILED,
            reason=ErrorCode.UNEXPECTED_ERROR.value,
        )
        metadata = DocumentMetadata(
            document_id=doc_id,
            job_id=job_id,
            execution_id=execution_id,
            batch_id=batch_id,
            original_filename=display_name,
            internal_storage_filename=None,
            storage_key=None,
            quarantine_key=None,
            detected_format=detected_format,
            mime_type=detected_format.mime_type if detected_format is not None else None,
            file_size_bytes=size_bytes,
            sha256=sha256_hex,
            ingested_at=utc_now(),
            status=status,
            eligible_for_processing=False,
            page_count=None,
            source_reference=source_ref,
            duplicate_relation=dup_relation,
            duplicate_of_document_id=dup_of_id,
            warnings=tuple(warnings),
            error_codes=tuple(error_codes),
            status_history=tuple(history),
            pdf_info=pdf_info,
            image_info=image_info,
        )
        metadata_store.save_document(metadata)

    duration_ms = int((time.monotonic() - started) * 1000)
    eligible_final = status in {
        DocumentValidationStatus.ACCEPTED,
        DocumentValidationStatus.ACCEPTED_WITH_WARNINGS,
    }

    _logger.info(
        "Document ingestion completed.",
        extra=LogContext(
            component="document_extraction.ingestion",
            job_id=job_id.value,
            execution_id=execution_id.value if execution_id is not None else None,
            event_name="document_ingested",
        ).to_extra(
            document_id=doc_id,
            status=status.value,
            detected_format=detected_format.value if detected_format is not None else None,
            file_size_bytes=size_bytes,
            duplicate_relation=dup_relation.value,
            error_code=error_codes[0].value if error_codes else None,
            duration_ms=duration_ms,
        ),
    )

    measurements = DocumentResourceMeasurements(
        file_size_bytes=size_bytes,
        sha256_bytes_read=bytes_read,
        inspection_duration_ms=duration_ms,
        page_count=pdf_info.page_count if pdf_info is not None else None,
        image_width=image_info.width if image_info is not None else None,
        image_height=image_info.height if image_info is not None else None,
        image_pixels=image_info.total_pixels if image_info is not None else None,
        frame_count=image_info.frame_count if image_info is not None else None,
    )
    return DocumentValidationResult(
        document_id=doc_id,
        status=status,
        detected_format=detected_format,
        checks=tuple(checks),
        error_codes=tuple(error_codes),
        warnings=tuple(warnings),
        measurements=measurements,
        sha256=sha256_hex,
        eligible_for_processing=eligible_final,
        duplicate_relation=dup_relation,
        duplicate_of_document_id=dup_of_id,
        metadata=metadata,
    )


def ingest_document(
    submission: DocumentSubmission,
    *,
    job_id: JobId,
    storage: LocalStorageBackend,
    metadata_store: DocumentMetadataStore,
    config: DocumentIngestionConfig | None = None,
    pdf_inspector: PdfInspector | None = None,
    image_inspector: ImageInspector | None = None,
    execution_id: ExecutionId | None = None,
    batch_id: str | None = None,
) -> DocumentValidationResult:
    """Ingest and security-validate one document (local path or binary stream)."""
    active_config = config if config is not None else DocumentIngestionConfig()
    validate_identifier(job_id.value, label="job_id")
    return _ingest_one(
        submission,
        job_id=job_id,
        storage=storage,
        metadata_store=metadata_store,
        config=active_config,
        pdf_inspector=pdf_inspector if pdf_inspector is not None else StdlibPdfInspector(),
        image_inspector=image_inspector if image_inspector is not None else StdlibImageInspector(),
        execution_id=execution_id,
        batch_id=batch_id,
    )


def ingest_document_stream(
    stream: BinaryIO,
    *,
    original_filename: str | None,
    job_id: JobId,
    storage: LocalStorageBackend,
    metadata_store: DocumentMetadataStore,
    config: DocumentIngestionConfig | None = None,
    pdf_inspector: PdfInspector | None = None,
    image_inspector: ImageInspector | None = None,
    execution_id: ExecutionId | None = None,
    source_reference: str | None = None,
    expected_sha256: str | None = None,
) -> DocumentValidationResult:
    """Convenience wrapper to ingest a single binary document stream."""
    submission = DocumentSubmission(
        stream=stream,
        original_filename=original_filename,
        source_reference=source_reference or "stream_submission",
        expected_sha256=expected_sha256,
    )
    return ingest_document(
        submission,
        job_id=job_id,
        storage=storage,
        metadata_store=metadata_store,
        config=config,
        pdf_inspector=pdf_inspector,
        image_inspector=image_inspector,
        execution_id=execution_id,
    )


def ingest_documents(
    submissions: Sequence[DocumentSubmission],
    *,
    job_id: JobId,
    storage: LocalStorageBackend,
    metadata_store: DocumentMetadataStore,
    config: DocumentIngestionConfig | None = None,
    pdf_inspector: PdfInspector | None = None,
    image_inspector: ImageInspector | None = None,
    execution_id: ExecutionId | None = None,
    batch_id: str | None = None,
    cancel_event: threading.Event | None = None,
    measure_memory: bool = False,
) -> DocumentBatchResult:
    """Ingest a batch of documents independently with bounded concurrency and partial acceptance."""
    active_config = config if config is not None else DocumentIngestionConfig()
    validate_identifier(job_id.value, label="job_id")
    active_batch_id = batch_id if batch_id is not None else generate_batch_id()
    if len(submissions) > active_config.max_documents_per_batch:
        raise InputError(
            f"Batch contains {len(submissions)} documents, exceeding "
            f"max_documents_per_batch ({active_config.max_documents_per_batch}).",
            code=ErrorCode.FILE_LIMIT_EXCEEDED,
            customer_message="The submission batch contains more documents than permitted.",
            details={"count": len(submissions), "limit": active_config.max_documents_per_batch},
        )

    started = time.monotonic()
    tracing_here = False
    if measure_memory and not tracemalloc.is_tracing():
        tracemalloc.start()
        tracing_here = True

    active_pdf = pdf_inspector if pdf_inspector is not None else StdlibPdfInspector()
    active_img = image_inspector if image_inspector is not None else StdlibImageInspector()
    initial_bytes = _workspace_storage_bytes(storage)
    tracker = _BatchTracker(
        initial_storage_bytes=initial_bytes,
        max_batch_bytes=active_config.max_batch_bytes,
        max_storage_bytes=active_config.max_storage_bytes,
    )
    dup_lock = threading.Lock()
    results_by_idx: dict[int, DocumentValidationResult] = {}
    interrupted = False

    def _run_item(idx: int, sub: DocumentSubmission) -> DocumentValidationResult:
        return _ingest_one(
            sub,
            job_id=job_id,
            storage=storage,
            metadata_store=metadata_store,
            config=active_config,
            pdf_inspector=active_pdf,
            image_inspector=active_img,
            execution_id=execution_id,
            batch_id=active_batch_id,
            fallback_source_ref=f"batch:{active_batch_id}:item:{idx}",
            batch_tracker=tracker,
            dup_lock=dup_lock,
        )

    def _build_interrupted(idx: int, sub: DocumentSubmission) -> DocumentValidationResult:
        doc_id = generate_document_id()
        ref = _safe_source_ref(sub.source_reference, f"batch:{active_batch_id}:item:{idx}")
        now = utc_now()
        history = (
            {
                "from_status": "",
                "to_status": DocumentValidationStatus.RECEIVED.value,
                "reason": "Submission queued",
                "timestamp": now.isoformat(),
            },
            {
                "from_status": DocumentValidationStatus.RECEIVED.value,
                "to_status": DocumentValidationStatus.FAILED.value,
                "reason": ErrorCode.PROCESS_INTERRUPTED.value,
                "timestamp": now.isoformat(),
            },
        )
        metadata_store.record_audit_event(
            job_id.value,
            doc_id,
            "ingestion_interrupted",
            from_status=DocumentValidationStatus.RECEIVED.value,
            to_status=DocumentValidationStatus.FAILED.value,
            details={"source_reference": ref, "batch_id": active_batch_id},
        )
        meta = DocumentMetadata(
            document_id=doc_id,
            job_id=job_id,
            execution_id=execution_id,
            batch_id=active_batch_id,
            original_filename=None,
            internal_storage_filename=None,
            storage_key=None,
            quarantine_key=None,
            detected_format=None,
            mime_type=None,
            file_size_bytes=0,
            sha256=None,
            ingested_at=now,
            status=DocumentValidationStatus.FAILED,
            eligible_for_processing=False,
            page_count=None,
            source_reference=ref,
            duplicate_relation=DuplicateRelation.NEW_DOCUMENT,
            duplicate_of_document_id=None,
            error_codes=(ErrorCode.PROCESS_INTERRUPTED,),
            status_history=history,
        )
        metadata_store.save_document(meta)
        return DocumentValidationResult(
            document_id=doc_id,
            status=DocumentValidationStatus.FAILED,
            detected_format=None,
            checks=(
                _make_check(
                    DocumentCheckCategory.STORAGE,
                    ExceptionSeverity.ERROR,
                    "Ingestion was interrupted before this document was processed.",
                    passed=False,
                    error_code=ErrorCode.PROCESS_INTERRUPTED,
                ),
            ),
            error_codes=(ErrorCode.PROCESS_INTERRUPTED,),
            warnings=(),
            measurements=DocumentResourceMeasurements(
                file_size_bytes=0, sha256_bytes_read=0, inspection_duration_ms=0
            ),
            sha256=None,
            eligible_for_processing=False,
            duplicate_relation=DuplicateRelation.NEW_DOCUMENT,
            duplicate_of_document_id=None,
            metadata=meta,
        )

    workers = min(active_config.max_concurrency, max(len(submissions), 1))
    if workers <= 1 or len(submissions) <= 1:
        for idx, sub in enumerate(submissions):
            if cancel_event is not None and cancel_event.is_set():
                interrupted = True
                results_by_idx[idx] = _build_interrupted(idx, sub)
                continue
            results_by_idx[idx] = _run_item(idx, sub)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = {}
            for idx, sub in enumerate(submissions):
                if cancel_event is not None and cancel_event.is_set():
                    interrupted = True
                    results_by_idx[idx] = _build_interrupted(idx, sub)
                    continue
                pending[pool.submit(_run_item, idx, sub)] = idx
            for future in as_completed(pending):
                idx = pending[future]
                results_by_idx[idx] = future.result()

    ordered_results = tuple(results_by_idx[i] for i in range(len(submissions)))
    peak_bytes: int | None = None
    if measure_memory and tracemalloc.is_tracing():
        _current, peak_bytes = tracemalloc.get_traced_memory()
        if tracing_here:
            tracemalloc.stop()

    duration_ms = int((time.monotonic() - started) * 1000)
    return DocumentBatchResult(
        batch_id=active_batch_id,
        job_id=job_id,
        execution_id=execution_id,
        results=ordered_results,
        accepted_count=sum(
            1 for r in ordered_results if r.status is DocumentValidationStatus.ACCEPTED
        ),
        accepted_with_warnings_count=sum(
            1
            for r in ordered_results
            if r.status is DocumentValidationStatus.ACCEPTED_WITH_WARNINGS
        ),
        duplicate_count=sum(
            1 for r in ordered_results if r.status is DocumentValidationStatus.DUPLICATE_CONTENT
        ),
        rejected_count=sum(
            1 for r in ordered_results if r.status is DocumentValidationStatus.REJECTED
        ),
        quarantined_count=sum(
            1 for r in ordered_results if r.status is DocumentValidationStatus.QUARANTINED
        ),
        failed_count=sum(
            1 for r in ordered_results if r.status is DocumentValidationStatus.FAILED
        ),
        total_bytes_staged=tracker.total_batch_bytes,
        duration_ms=duration_ms,
        peak_traced_memory_bytes=peak_bytes,
        interrupted=interrupted,
    )
