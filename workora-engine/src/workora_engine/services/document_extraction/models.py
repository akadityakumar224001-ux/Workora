"""Type-safe domain models for DEX-1 document ingestion and security validation."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, BinaryIO, Final
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.models import ExecutionId, JobId, utc_now
from workora_engine.core.status import ExceptionSeverity

_DOC_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^doc_[0-9a-f]{32}$")
_BATCH_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^docbatch_[0-9a-f]{32}$")
_SHA256_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")


def generate_document_id() -> str:
    """Generate an opaque internal document identifier."""
    return f"doc_{uuid4().hex}"


def generate_batch_id() -> str:
    """Generate an opaque internal document batch identifier."""
    return f"docbatch_{uuid4().hex}"


def generate_doc_check_id() -> str:
    """Generate a unique identifier for a single document validation check."""
    return f"dchk_{uuid4().hex}"


def validate_document_id(value: str) -> str:
    """Ensure a document identifier cannot be abused as a filesystem path."""
    if not _DOC_ID_PATTERN.fullmatch(value):
        raise SecurityError(
            "Invalid document identifier format.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            details={"label": "document_id"},
        )
    return value


def validate_batch_id(value: str) -> str:
    """Ensure a batch identifier cannot be abused as a filesystem path."""
    if not _BATCH_ID_PATTERN.fullmatch(value):
        raise SecurityError(
            "Invalid batch identifier format.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            details={"label": "batch_id"},
        )
    return value


class DocumentFormat(StrEnum):
    """Supported DEX-1 business document formats identified by content signature."""

    PDF = "pdf"
    JPEG = "jpeg"
    PNG = "png"
    TIFF = "tiff"

    @property
    def mime_type(self) -> str:
        """Return canonical MIME type for the detected document format."""
        return _FORMAT_MIME_TYPES[self]

    @property
    def allowed_extensions(self) -> tuple[str, ...]:
        """Return accepted lowercase extensions for the detected format."""
        return _FORMAT_EXTENSIONS[self]


_FORMAT_MIME_TYPES: Final[dict[DocumentFormat, str]] = {
    DocumentFormat.PDF: "application/pdf",
    DocumentFormat.JPEG: "image/jpeg",
    DocumentFormat.PNG: "image/png",
    DocumentFormat.TIFF: "image/tiff",
}

_FORMAT_EXTENSIONS: Final[dict[DocumentFormat, tuple[str, ...]]] = {
    DocumentFormat.PDF: (".pdf",),
    DocumentFormat.JPEG: (".jpg", ".jpeg"),
    DocumentFormat.PNG: (".png",),
    DocumentFormat.TIFF: (".tif", ".tiff"),
}


class DocumentValidationStatus(StrEnum):
    """Auditable validation lifecycle states for an ingested document."""

    RECEIVED = "RECEIVED"
    VALIDATING = "VALIDATING"
    ACCEPTED = "ACCEPTED"
    ACCEPTED_WITH_WARNINGS = "ACCEPTED_WITH_WARNINGS"
    REJECTED = "REJECTED"
    DUPLICATE_CONTENT = "DUPLICATE_CONTENT"
    QUARANTINED = "QUARANTINED"
    FAILED = "FAILED"


TERMINAL_DOCUMENT_STATUSES: Final[frozenset[DocumentValidationStatus]] = frozenset(
    {
        DocumentValidationStatus.ACCEPTED,
        DocumentValidationStatus.ACCEPTED_WITH_WARNINGS,
        DocumentValidationStatus.REJECTED,
        DocumentValidationStatus.DUPLICATE_CONTENT,
        DocumentValidationStatus.QUARANTINED,
        DocumentValidationStatus.FAILED,
    }
)

ALLOWED_DOCUMENT_TRANSITIONS: Final[
    dict[DocumentValidationStatus, frozenset[DocumentValidationStatus]]
] = {
    DocumentValidationStatus.RECEIVED: frozenset(
        {
            DocumentValidationStatus.VALIDATING,
            DocumentValidationStatus.REJECTED,
            DocumentValidationStatus.QUARANTINED,
            DocumentValidationStatus.FAILED,
        }
    ),
    DocumentValidationStatus.VALIDATING: frozenset(
        {
            DocumentValidationStatus.ACCEPTED,
            DocumentValidationStatus.ACCEPTED_WITH_WARNINGS,
            DocumentValidationStatus.REJECTED,
            DocumentValidationStatus.DUPLICATE_CONTENT,
            DocumentValidationStatus.QUARANTINED,
            DocumentValidationStatus.FAILED,
        }
    ),
    DocumentValidationStatus.ACCEPTED: frozenset(),
    DocumentValidationStatus.ACCEPTED_WITH_WARNINGS: frozenset(),
    DocumentValidationStatus.REJECTED: frozenset(),
    DocumentValidationStatus.DUPLICATE_CONTENT: frozenset(),
    DocumentValidationStatus.QUARANTINED: frozenset(),
    DocumentValidationStatus.FAILED: frozenset(),
}


def can_document_transition(
    current: DocumentValidationStatus, target: DocumentValidationStatus
) -> bool:
    """Return True if a document validation status transition is legal."""
    return target in ALLOWED_DOCUMENT_TRANSITIONS[current]


def validate_document_transition(
    current: DocumentValidationStatus,
    target: DocumentValidationStatus,
    *,
    document_id: str | None = None,
) -> None:
    """Raise ProcessingError on illegal document validation status transitions."""
    if not can_document_transition(current, target):
        raise ProcessingError(
            f"Illegal document status transition: {current.value} -> {target.value}",
            code=ErrorCode.INVALID_STATE_TRANSITION,
            customer_message="The requested document status transition is not permitted.",
            details={
                "document_id": document_id,
                "current_status": current.value,
                "target_status": target.value,
            },
        )


class DuplicateRelation(StrEnum):
    """Document-level SHA-256 and filename duplication signals."""

    NEW_DOCUMENT = "NEW_DOCUMENT"
    IDENTICAL_CONTENT = "IDENTICAL_CONTENT"
    SAME_FILENAME_DIFFERENT_CONTENT = "SAME_FILENAME_DIFFERENT_CONTENT"
    DIFFERENT_FILENAME_SAME_CONTENT = "DIFFERENT_FILENAME_SAME_CONTENT"


class DuplicatePolicy(StrEnum):
    """Policy applied when a document matches a prior SHA-256 checksum."""

    ALLOW_WITH_WARNING = "ALLOW_WITH_WARNING"
    MARK_DUPLICATE = "MARK_DUPLICATE"
    REJECT = "REJECT"


class DocumentCheckCategory(StrEnum):
    """Validation check categories for DEX-1 document ingestion."""

    FILE = "FILE"
    FORMAT = "FORMAT"
    RESOURCE_LIMIT = "RESOURCE_LIMIT"
    PDF_STRUCTURE = "PDF_STRUCTURE"
    IMAGE_STRUCTURE = "IMAGE_STRUCTURE"
    SECURITY = "SECURITY"
    DUPLICATE = "DUPLICATE"
    STORAGE = "STORAGE"


DEFAULT_ALLOWED_COLOR_MODES: Final[frozenset[str]] = frozenset(
    {"1", "L", "LA", "P", "RGB", "RGBA", "YCbCr"}
)


def _require_positive_int(value: int, *, name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ProcessingError(
            f"{name} must be a positive integer.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": name},
        )


@dataclass(frozen=True, slots=True)
class DocumentIngestionConfig:
    """Centralised conservative limits and policies for DEX-1 ingestion."""

    allowed_formats: frozenset[DocumentFormat] = frozenset(DocumentFormat)
    max_document_size_bytes: int = 25 * 1024 * 1024
    max_batch_bytes: int = 100 * 1024 * 1024
    max_documents_per_batch: int = 50
    max_pdf_pages: int = 100
    max_image_width: int = 10_000
    max_image_height: int = 10_000
    max_image_pixels: int = 40_000_000
    max_total_tiff_pixels: int = 200_000_000
    max_tiff_frames: int = 100
    max_storage_bytes: int = 500 * 1024 * 1024
    max_filename_length: int = 200
    max_concurrency: int = 4
    allowed_color_modes: frozenset[str] = DEFAULT_ALLOWED_COLOR_MODES
    reject_extension_mismatch: bool = True
    reject_active_pdf_content: bool = True
    quarantine_rejected_documents: bool = True
    duplicate_policy: DuplicatePolicy = DuplicatePolicy.MARK_DUPLICATE
    chunk_size_bytes: int = 65_536
    allow_missing_filename: bool = True
    pdf_inspector_max_scan_bytes: int = 10 * 1024 * 1024

    def __post_init__(self) -> None:
        if not self.allowed_formats:
            raise ProcessingError(
                "allowed_formats must contain at least one document format.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not self.allowed_color_modes:
            raise ProcessingError(
                "allowed_color_modes must contain at least one color mode.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        for field_name, value in (
            ("max_document_size_bytes", self.max_document_size_bytes),
            ("max_batch_bytes", self.max_batch_bytes),
            ("max_documents_per_batch", self.max_documents_per_batch),
            ("max_pdf_pages", self.max_pdf_pages),
            ("max_image_width", self.max_image_width),
            ("max_image_height", self.max_image_height),
            ("max_image_pixels", self.max_image_pixels),
            ("max_total_tiff_pixels", self.max_total_tiff_pixels),
            ("max_tiff_frames", self.max_tiff_frames),
            ("max_storage_bytes", self.max_storage_bytes),
            ("max_filename_length", self.max_filename_length),
            ("max_concurrency", self.max_concurrency),
            ("chunk_size_bytes", self.chunk_size_bytes),
            ("pdf_inspector_max_scan_bytes", self.pdf_inspector_max_scan_bytes),
        ):
            _require_positive_int(value, name=field_name)
        if self.max_batch_bytes < self.max_document_size_bytes:
            raise ProcessingError(
                "max_batch_bytes cannot be smaller than max_document_size_bytes.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_storage_bytes < self.max_document_size_bytes:
            raise ProcessingError(
                "max_storage_bytes cannot be smaller than max_document_size_bytes.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_total_tiff_pixels < self.max_image_pixels:
            raise ProcessingError(
                "max_total_tiff_pixels cannot be smaller than max_image_pixels.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_concurrency > 16:
            raise ProcessingError(
                "max_concurrency must not exceed 16.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_filename_length > 255:
            raise ProcessingError(
                "max_filename_length must not exceed 255.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.chunk_size_bytes < 1024 or self.chunk_size_bytes > 16 * 1024 * 1024:
            raise ProcessingError(
                "chunk_size_bytes must be between 1024 and 16777216.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration for audit and documentation."""
        return {
            "allowed_formats": sorted(fmt.value for fmt in self.allowed_formats),
            "max_document_size_bytes": self.max_document_size_bytes,
            "max_batch_bytes": self.max_batch_bytes,
            "max_documents_per_batch": self.max_documents_per_batch,
            "max_pdf_pages": self.max_pdf_pages,
            "max_image_width": self.max_image_width,
            "max_image_height": self.max_image_height,
            "max_image_pixels": self.max_image_pixels,
            "max_total_tiff_pixels": self.max_total_tiff_pixels,
            "max_tiff_frames": self.max_tiff_frames,
            "max_storage_bytes": self.max_storage_bytes,
            "max_filename_length": self.max_filename_length,
            "max_concurrency": self.max_concurrency,
            "allowed_color_modes": sorted(self.allowed_color_modes),
            "reject_extension_mismatch": self.reject_extension_mismatch,
            "reject_active_pdf_content": self.reject_active_pdf_content,
            "quarantine_rejected_documents": self.quarantine_rejected_documents,
            "duplicate_policy": self.duplicate_policy.value,
            "chunk_size_bytes": self.chunk_size_bytes,
            "allow_missing_filename": self.allow_missing_filename,
            "pdf_inspector_max_scan_bytes": self.pdf_inspector_max_scan_bytes,
        }


@dataclass(frozen=True, slots=True)
class PdfInspectionInfo:
    """Structural PDF inspection summary (no text extraction performed)."""

    pdf_version: str | None
    page_count: int | None
    page_count_exact: bool
    declared_pages_count: int | None
    is_encrypted: bool
    requires_password: bool
    has_eof_marker: bool
    has_xref: bool
    has_objects: bool
    has_object_streams: bool
    active_content_flags: tuple[str, ...]
    unusual_metadata_flags: tuple[str, ...]
    trailing_bytes_after_eof: int
    inspector_name: str
    scan_truncated: bool = False
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "pdf_version": self.pdf_version,
            "page_count": self.page_count,
            "page_count_exact": self.page_count_exact,
            "declared_pages_count": self.declared_pages_count,
            "is_encrypted": self.is_encrypted,
            "requires_password": self.requires_password,
            "has_eof_marker": self.has_eof_marker,
            "has_xref": self.has_xref,
            "has_objects": self.has_objects,
            "has_object_streams": self.has_object_streams,
            "active_content_flags": list(self.active_content_flags),
            "unusual_metadata_flags": list(self.unusual_metadata_flags),
            "trailing_bytes_after_eof": self.trailing_bytes_after_eof,
            "inspector_name": self.inspector_name,
            "scan_truncated": self.scan_truncated,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class ImageFrameInfo:
    """Metadata for a single image frame (supports multi-frame TIFF)."""

    frame_index: int
    width: int
    height: int
    pixel_count: int
    color_mode: str
    bit_depth: int | None
    compression: str | None
    orientation: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_index": self.frame_index,
            "width": self.width,
            "height": self.height,
            "pixel_count": self.pixel_count,
            "color_mode": self.color_mode,
            "bit_depth": self.bit_depth,
            "compression": self.compression,
            "orientation": self.orientation,
        }


@dataclass(frozen=True, slots=True)
class ImageInspectionInfo:
    """Structural image inspection summary (no OCR or image enhancement)."""

    format: DocumentFormat
    width: int
    height: int
    total_pixels: int
    frame_count: int
    color_mode: str
    orientation: int | None
    is_truncated: bool
    compression: str | None
    frames: tuple[ImageFrameInfo, ...]
    inspector_name: str
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format.value,
            "width": self.width,
            "height": self.height,
            "total_pixels": self.total_pixels,
            "frame_count": self.frame_count,
            "color_mode": self.color_mode,
            "orientation": self.orientation,
            "is_truncated": self.is_truncated,
            "compression": self.compression,
            "frames": [frame.to_dict() for frame in self.frames],
            "inspector_name": self.inspector_name,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class DocumentCheckResult:
    """Single validation check outcome."""

    check_id: str
    category: DocumentCheckCategory
    severity: ExceptionSeverity
    error_code: ErrorCode | None
    message: str
    technical_diagnostic: str
    passed: bool

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "category": self.category.value,
            "severity": self.severity.value,
            "error_code": self.error_code.value if self.error_code is not None else None,
            "message": self.message,
            "passed": self.passed,
        }

    def to_diagnostic_dict(self) -> dict[str, Any]:
        payload = self.to_public_dict()
        payload["technical_diagnostic"] = self.technical_diagnostic
        return payload


@dataclass(frozen=True, slots=True)
class DocumentResourceMeasurements:
    """Measured resource usage for validating one document."""

    file_size_bytes: int
    sha256_bytes_read: int
    inspection_duration_ms: int
    peak_traced_memory_bytes: int | None = None
    page_count: int | None = None
    image_width: int | None = None
    image_height: int | None = None
    image_pixels: int | None = None
    frame_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_size_bytes": self.file_size_bytes,
            "sha256_bytes_read": self.sha256_bytes_read,
            "inspection_duration_ms": self.inspection_duration_ms,
            "peak_traced_memory_bytes": self.peak_traced_memory_bytes,
            "page_count": self.page_count,
            "image_width": self.image_width,
            "image_height": self.image_height,
            "image_pixels": self.image_pixels,
            "frame_count": self.frame_count,
        }


@dataclass(frozen=True, slots=True)
class DocumentMetadata:
    """Document metadata separating public fields from internal storage keys."""

    document_id: str
    job_id: JobId
    execution_id: ExecutionId | None
    batch_id: str | None
    original_filename: str | None
    internal_storage_filename: str | None
    storage_key: str | None
    quarantine_key: str | None
    detected_format: DocumentFormat | None
    mime_type: str | None
    file_size_bytes: int
    sha256: str | None
    ingested_at: datetime
    status: DocumentValidationStatus
    eligible_for_processing: bool
    page_count: int | None
    source_reference: str
    duplicate_relation: DuplicateRelation
    duplicate_of_document_id: str | None
    warnings: tuple[str, ...] = ()
    error_codes: tuple[ErrorCode, ...] = ()
    status_history: tuple[dict[str, str], ...] = ()
    quarantine_reason: str | None = None
    pdf_info: PdfInspectionInfo | None = None
    image_info: ImageInspectionInfo | None = None

    def __post_init__(self) -> None:
        validate_document_id(self.document_id)
        if self.sha256 is not None and not _SHA256_PATTERN.fullmatch(self.sha256):
            raise ProcessingError(
                "Document sha256 must be a 64-character lowercase hex digest.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize customer-safe metadata (no internal paths or storage keys)."""
        return {
            "document_id": self.document_id,
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value if self.execution_id is not None else None,
            "batch_id": self.batch_id,
            "original_filename": self.original_filename,
            "detected_format": (
                self.detected_format.value if self.detected_format is not None else None
            ),
            "mime_type": self.mime_type,
            "file_size_bytes": self.file_size_bytes,
            "sha256": self.sha256,
            "ingested_at": self.ingested_at.isoformat(),
            "status": self.status.value,
            "eligible_for_processing": self.eligible_for_processing,
            "page_count": self.page_count,
            "source_reference": self.source_reference,
            "duplicate_relation": self.duplicate_relation.value,
            "duplicate_of_document_id": self.duplicate_of_document_id,
            "warnings": list(self.warnings),
            "error_codes": [code.value for code in self.error_codes],
            "status_history": [dict(item) for item in self.status_history],
            "quarantine_reason": self.quarantine_reason,
            "pdf_info": self.pdf_info.to_dict() if self.pdf_info is not None else None,
            "image_info": self.image_info.to_dict() if self.image_info is not None else None,
        }

    def to_internal_dict(self) -> dict[str, Any]:
        """Serialize internal persistence record (includes opaque storage keys, no content)."""
        payload = self.to_public_dict()
        payload["internal_storage_filename"] = self.internal_storage_filename
        payload["storage_key"] = self.storage_key
        payload["quarantine_key"] = self.quarantine_key
        return payload


@dataclass(frozen=True, slots=True)
class DocumentSubmission:
    """Input submission wrapper for a local path or binary stream."""

    source_path: Path | None = None
    stream: BinaryIO | None = None
    original_filename: str | None = None
    source_reference: str | None = None
    expected_sha256: str | None = None

    def __post_init__(self) -> None:
        if (self.source_path is None) == (self.stream is None):
            raise ProcessingError(
                "DocumentSubmission requires exactly one of source_path or stream.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )


@dataclass(frozen=True, slots=True)
class DocumentValidationResult:
    """Complete result returned for a single ingested document."""

    document_id: str
    status: DocumentValidationStatus
    detected_format: DocumentFormat | None
    checks: tuple[DocumentCheckResult, ...]
    error_codes: tuple[ErrorCode, ...]
    warnings: tuple[str, ...]
    measurements: DocumentResourceMeasurements
    sha256: str | None
    eligible_for_processing: bool
    duplicate_relation: DuplicateRelation
    duplicate_of_document_id: str | None
    metadata: DocumentMetadata

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "status": self.status.value,
            "detected_format": (
                self.detected_format.value if self.detected_format is not None else None
            ),
            "checks": [chk.to_public_dict() for chk in self.checks],
            "error_codes": [code.value for code in self.error_codes],
            "warnings": list(self.warnings),
            "measurements": self.measurements.to_dict(),
            "sha256": self.sha256,
            "eligible_for_processing": self.eligible_for_processing,
            "duplicate_relation": self.duplicate_relation.value,
            "duplicate_of_document_id": self.duplicate_of_document_id,
            "metadata": self.metadata.to_public_dict(),
        }

    def to_diagnostic_dict(self) -> dict[str, Any]:
        payload = self.to_public_dict()
        payload["checks"] = [chk.to_diagnostic_dict() for chk in self.checks]
        payload["metadata"] = self.metadata.to_internal_dict()
        return payload


@dataclass(frozen=True, slots=True)
class DocumentBatchResult:
    """Aggregated outcome for a bulk document ingestion batch."""

    batch_id: str
    job_id: JobId
    execution_id: ExecutionId | None
    results: tuple[DocumentValidationResult, ...]
    accepted_count: int
    accepted_with_warnings_count: int
    duplicate_count: int
    rejected_count: int
    quarantined_count: int
    failed_count: int
    total_bytes_staged: int
    duration_ms: int
    peak_traced_memory_bytes: int | None
    interrupted: bool = False
    completed_at: datetime = field(default_factory=utc_now)

    @property
    def total_documents(self) -> int:
        return len(self.results)

    @property
    def eligible_document_ids(self) -> tuple[str, ...]:
        return tuple(res.document_id for res in self.results if res.eligible_for_processing)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value if self.execution_id is not None else None,
            "total_documents": self.total_documents,
            "accepted_count": self.accepted_count,
            "accepted_with_warnings_count": self.accepted_with_warnings_count,
            "duplicate_count": self.duplicate_count,
            "rejected_count": self.rejected_count,
            "quarantined_count": self.quarantined_count,
            "failed_count": self.failed_count,
            "eligible_count": len(self.eligible_document_ids),
            "total_bytes_staged": self.total_bytes_staged,
            "duration_ms": self.duration_ms,
            "peak_traced_memory_bytes": self.peak_traced_memory_bytes,
            "interrupted": self.interrupted,
            "completed_at": self.completed_at.isoformat(),
        }
