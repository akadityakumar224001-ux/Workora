"""Reusable file ingestion and validation subsystem (Milestone E3)."""

from workora_engine.ingestion.detector import (
    DetectionResult,
    detect_document_format,
    detect_file_format,
)
from workora_engine.ingestion.hashing import compute_sha256_bytes, compute_sha256_file
from workora_engine.ingestion.models import (
    CsvMetadata,
    EligibilityStatus,
    FileMetadata,
    IngestionOptions,
    IngestionResult,
    ValidationCategory,
    ValidationResult,
    WorksheetMetadata,
)
from workora_engine.ingestion.readers.csv_reader import iter_csv_chunks
from workora_engine.ingestion.readers.excel_reader import iter_excel_sheet_rows
from workora_engine.ingestion.service import ingest_files

__all__ = [
    "CsvMetadata",
    "DetectionResult",
    "EligibilityStatus",
    "FileMetadata",
    "IngestionOptions",
    "IngestionResult",
    "ValidationCategory",
    "ValidationResult",
    "WorksheetMetadata",
    "compute_sha256_bytes",
    "compute_sha256_file",
    "detect_document_format",
    "detect_file_format",
    "ingest_files",
    "iter_csv_chunks",
    "iter_excel_sheet_rows",
]
