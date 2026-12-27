"""Type-safe data models for Milestone E3 file ingestion and validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode
from workora_engine.core.models import FileId, InputFileRef, JobId, utc_now
from workora_engine.core.status import ExceptionSeverity


class ValidationCategory(StrEnum):
    """Distinct ingestion validation categories per Milestone E3 §5."""

    FILE = "FILE"
    FORMAT = "FORMAT"
    STRUCTURE = "STRUCTURE"
    HEADER = "HEADER"
    WORKSHEET = "WORKSHEET"
    ENCODING = "ENCODING"
    RESOURCE_LIMIT = "RESOURCE_LIMIT"


class EligibilityStatus(StrEnum):
    """Processing eligibility outcome for a single ingested file."""

    ELIGIBLE = "ELIGIBLE"
    ELIGIBLE_WITH_WARNINGS = "ELIGIBLE_WITH_WARNINGS"
    REJECTED = "REJECTED"


def generate_ingestion_id() -> str:
    """Return a unique ingestion run identifier."""
    return f"ing_{uuid4().hex}"


def generate_validation_id() -> str:
    """Return a unique validation result identifier."""
    return f"val_{uuid4().hex}"


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Structured validation outcome (business message separated from diagnostics)."""

    validation_id: str
    file_id: FileId | None
    category: ValidationCategory
    severity: ExceptionSeverity
    error_code: ErrorCode | None
    message: str
    technical_diagnostic: str
    can_continue: bool

    def to_customer_dict(self) -> dict[str, Any]:
        """Return safe customer-facing validation fields (no technical diagnostics)."""
        return {
            "validation_id": self.validation_id,
            "file_id": self.file_id.value if self.file_id is not None else None,
            "category": self.category.value,
            "severity": self.severity.value,
            "error_code": self.error_code.value if self.error_code is not None else None,
            "message": self.message,
            "can_continue": self.can_continue,
        }

    def to_diagnostic_dict(self) -> dict[str, Any]:
        """Return full internal validation fields for controlled operational logs."""
        payload = self.to_customer_dict()
        payload["technical_diagnostic"] = self.technical_diagnostic
        return payload


@dataclass(frozen=True, slots=True)
class WorksheetMetadata:
    """Inspection metadata for one Excel worksheet (XLSX/XLSM)."""

    name: str
    index: int
    state: str
    is_empty: bool
    row_count: int
    column_count: int
    headers: tuple[str, ...]
    duplicate_headers: tuple[str, ...]
    missing_header_positions: tuple[int, ...]
    merged_cell_count: int
    merged_ranges_sample: tuple[str, ...]
    formula_cell_count: int
    formula_without_cached_value_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "index": self.index,
            "state": self.state,
            "is_empty": self.is_empty,
            "row_count": self.row_count,
            "column_count": self.column_count,
            "headers": list(self.headers),
            "duplicate_headers": list(self.duplicate_headers),
            "missing_header_positions": list(self.missing_header_positions),
            "merged_cell_count": self.merged_cell_count,
            "merged_ranges_sample": list(self.merged_ranges_sample),
            "formula_cell_count": self.formula_cell_count,
            "formula_without_cached_value_count": self.formula_without_cached_value_count,
        }


@dataclass(frozen=True, slots=True)
class CsvMetadata:
    """Inspection metadata for one CSV file."""

    encoding: str
    has_bom: bool
    delimiter: str
    has_header: bool
    headers: tuple[str, ...]
    duplicate_headers: tuple[str, ...]
    missing_header_positions: tuple[int, ...]
    row_count: int
    data_row_count: int
    empty_row_count: int
    inconsistent_row_count: int
    malformed_row_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "encoding": self.encoding,
            "has_bom": self.has_bom,
            "delimiter": self.delimiter,
            "has_header": self.has_header,
            "headers": list(self.headers),
            "duplicate_headers": list(self.duplicate_headers),
            "missing_header_positions": list(self.missing_header_positions),
            "row_count": self.row_count,
            "data_row_count": self.data_row_count,
            "empty_row_count": self.empty_row_count,
            "inconsistent_row_count": self.inconsistent_row_count,
            "malformed_row_count": self.malformed_row_count,
        }


@dataclass(frozen=True, slots=True)
class FileMetadata:
    """Metadata recorded for an inspected input file."""

    file_id: FileId
    original_filename: str
    storage_key: str | None
    detected_format: str
    declared_extension: str
    file_size_bytes: int
    sha256: str | None
    ingested_at: datetime
    eligibility: EligibilityStatus
    is_duplicate: bool = False
    duplicate_of_file_id: FileId | None = None
    worksheet_count: int | None = None
    worksheets: tuple[WorksheetMetadata, ...] = ()
    csv_metadata: CsvMetadata | None = None
    has_macros: bool = False
    warnings_count: int = 0
    errors_count: int = 0

    def to_input_file_ref(self) -> InputFileRef:
        """Convert an accepted file into a core InputFileRef for downstream stages."""
        if self.storage_key is None or self.sha256 is None:
            raise ValueError("Rejected file without storage_key/sha256 cannot become InputFileRef")
        return InputFileRef(
            file_id=self.file_id,
            storage_key=self.storage_key,
            display_name=self.original_filename,
            detected_format=self.detected_format,
            size_bytes=self.file_size_bytes,
            sha256=self.sha256,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_id": self.file_id.value,
            "original_filename": self.original_filename,
            "storage_key": self.storage_key,
            "detected_format": self.detected_format,
            "declared_extension": self.declared_extension,
            "file_size_bytes": self.file_size_bytes,
            "sha256": self.sha256,
            "ingested_at": self.ingested_at.isoformat(),
            "eligibility": self.eligibility.value,
            "is_duplicate": self.is_duplicate,
            "duplicate_of_file_id": (
                self.duplicate_of_file_id.value if self.duplicate_of_file_id is not None else None
            ),
            "worksheet_count": self.worksheet_count,
            "worksheets": [ws.to_dict() for ws in self.worksheets],
            "csv_metadata": self.csv_metadata.to_dict() if self.csv_metadata is not None else None,
            "has_macros": self.has_macros,
            "warnings_count": self.warnings_count,
            "errors_count": self.errors_count,
        }


@dataclass(frozen=True, slots=True)
class IngestionOptions:
    """Configurable parsing and policy options for Milestone E3 ingestion."""

    allowed_formats: tuple[str, ...] = ("csv", "xlsx", "xlsm")
    csv_encodings: tuple[str, ...] = ("utf-8-sig", "utf-8", "cp1252", "latin-1")
    csv_delimiters: tuple[str, ...] = (",", ";", "\t", "|")
    csv_require_header: bool = True
    csv_allow_duplicate_headers: bool = True
    csv_allow_inconsistent_rows: bool = True
    csv_skip_empty_rows: bool = True
    csv_max_field_size_bytes: int = 1_048_576
    csv_sample_bytes: int = 65_536
    excel_allow_xlsm: bool = True
    excel_allow_hidden_sheets: bool = True
    excel_max_worksheets: int = 100
    excel_max_rows_per_sheet: int = 1_048_576
    excel_max_columns_per_sheet: int = 16_384
    excel_max_shared_string_bytes: int = 64 * 1024 * 1024
    fail_on_duplicate_file: bool = False
    allow_symlinks: bool = False
    cleanup_temp_on_error: bool = True
    max_validation_issues_per_file: int = 200

    def __post_init__(self) -> None:
        if not self.allowed_formats:
            raise ValueError("allowed_formats must not be empty.")
        if not self.csv_encodings:
            raise ValueError("csv_encodings must not be empty.")
        if not self.csv_delimiters:
            raise ValueError("csv_delimiters must not be empty.")
        if self.csv_max_field_size_bytes <= 0 or self.csv_sample_bytes <= 0:
            raise ValueError("CSV byte limits must be positive.")
        if (
            self.excel_max_worksheets <= 0
            or self.excel_max_rows_per_sheet <= 0
            or self.excel_max_columns_per_sheet <= 0
            or self.excel_max_shared_string_bytes <= 0
        ):
            raise ValueError("Excel resource limits must be positive.")
        if self.max_validation_issues_per_file <= 0:
            raise ValueError("max_validation_issues_per_file must be positive.")


@dataclass(frozen=True, slots=True)
class IngestionResult:
    """Structured result returned by file ingestion (independent of CLI)."""

    ingestion_id: str
    job_id: JobId | None
    accepted_files: tuple[FileMetadata, ...]
    rejected_files: tuple[FileMetadata, ...]
    validation_results: tuple[ValidationResult, ...]
    duration_ms: int
    peak_memory_bytes: int | None
    completed_at: datetime = field(default_factory=utc_now)

    @property
    def warnings(self) -> tuple[ValidationResult, ...]:
        return tuple(
            v for v in self.validation_results if v.severity is ExceptionSeverity.WARNING
        )

    @property
    def errors(self) -> tuple[ValidationResult, ...]:
        return tuple(
            v
            for v in self.validation_results
            if v.severity in {ExceptionSeverity.ERROR, ExceptionSeverity.CRITICAL}
        )

    @property
    def processing_eligible(self) -> bool:
        """Return True when at least one file is eligible for downstream processing."""
        return len(self.accepted_files) > 0

    @property
    def all_files_accepted(self) -> bool:
        """Return True when every submitted file was accepted without rejections."""
        return len(self.accepted_files) > 0 and len(self.rejected_files) == 0

    def to_summary_dict(self, *, include_diagnostics: bool = False) -> dict[str, Any]:
        """Serialize ingestion result cleanly for downstream APIs or CLI output."""
        validations = [
            v.to_diagnostic_dict() if include_diagnostics else v.to_customer_dict()
            for v in self.validation_results
        ]
        return {
            "ingestion_id": self.ingestion_id,
            "job_id": self.job_id.value if self.job_id is not None else None,
            "processing_eligible": self.processing_eligible,
            "all_files_accepted": self.all_files_accepted,
            "accepted_count": len(self.accepted_files),
            "rejected_count": len(self.rejected_files),
            "warnings_count": len(self.warnings),
            "errors_count": len(self.errors),
            "duration_ms": self.duration_ms,
            "peak_memory_bytes": self.peak_memory_bytes,
            "completed_at": self.completed_at.isoformat(),
            "accepted_files": [f.to_dict() for f in self.accepted_files],
            "rejected_files": [f.to_dict() for f in self.rejected_files],
            "validation_results": validations,
        }
