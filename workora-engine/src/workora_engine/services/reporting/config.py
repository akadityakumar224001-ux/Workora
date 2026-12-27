"""Strict validated configuration for RBI-1 reporting data ingestion & source management."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

from workora_engine.core.config import LimitsConfig, RetryConfig
from workora_engine.core.exceptions import ErrorCode, InputError, ProcessingError, SecurityError
from workora_engine.ingestion.models import IngestionOptions

_DEFAULT_ALLOWED_FORMATS: Final[tuple[str, ...]] = ("csv", "xlsx", "xlsm", "json", "jsonl")
_SUPPORTED_CONFIG_FORMATS: Final[frozenset[str]] = frozenset(
    {"csv", "xlsx", "xlsm", "json", "jsonl"}
)


def _default_retry_config() -> RetryConfig:
    return RetryConfig(
        max_retries=2,
        base_delay_seconds=0.05,
        max_delay_seconds=1.0,
        jitter_ratio=0.1,
        retry_window_seconds=10.0,
    )


def _default_limits_config() -> LimitsConfig:
    return LimitsConfig(
        max_file_size_bytes=256 * 1024 * 1024,
        max_total_input_bytes=1024 * 1024 * 1024,
        max_file_count=100,
        max_archive_entries=500,
        max_archive_decompressed_bytes=512 * 1024 * 1024,
        max_archive_compression_ratio=100.0,
        max_archive_nesting_depth=2,
        max_temp_storage_bytes=1024 * 1024 * 1024,
        execution_timeout_seconds=300,
        max_error_rate_percent=100.0,
        csv_chunk_size_rows=10_000,
    )


@dataclass(frozen=True, slots=True)
class WorksheetSelectionPolicy:
    """Rules controlling which Excel worksheets are selected for downstream use."""

    include_hidden_sheets: bool = False
    skip_empty_sheets: bool = True
    include_name_pattern: str | None = None
    exclude_name_pattern: str | None = None
    fail_on_missing_requested_sheet: bool = True
    fail_on_empty_requested_sheet: bool = False

    def __post_init__(self) -> None:
        for attr, val in (
            ("include_name_pattern", self.include_name_pattern),
            ("exclude_name_pattern", self.exclude_name_pattern),
        ):
            if val is not None:
                if len(val) > 128:
                    raise ProcessingError(
                        f"{attr} regex pattern exceeds 128 characters.",
                        code=ErrorCode.CONFIGURATION_ERROR,
                    )
                try:
                    re.compile(val)
                except re.error as exc:
                    raise ProcessingError(
                        f"Invalid regex in {attr}: {exc}",
                        code=ErrorCode.CONFIGURATION_ERROR,
                    ) from exc


@dataclass(frozen=True, slots=True)
class RbiIngestionConfig:
    """Validated operational, format, resource, and security settings for RBI-1."""

    allowed_formats: tuple[str, ...] = _DEFAULT_ALLOWED_FORMATS
    limits: LimitsConfig = field(default_factory=_default_limits_config)
    retry: RetryConfig = field(default_factory=_default_retry_config)
    worksheet_policy: WorksheetSelectionPolicy = field(default_factory=WorksheetSelectionPolicy)
    csv_encodings: tuple[str, ...] = ("utf-8-sig", "utf-8", "cp1252", "latin-1")
    csv_delimiters: tuple[str, ...] = (",", ";", "\t", "|")
    csv_require_header: bool = True
    csv_max_field_size_bytes: int = 1_048_576
    csv_max_rows: int = 2_000_000
    csv_max_columns: int = 1_024
    excel_allow_xlsm: bool = True
    excel_max_worksheets: int = 100
    excel_max_rows_per_sheet: int = 1_048_576
    excel_max_columns_per_sheet: int = 16_384
    json_encodings: tuple[str, ...] = ("utf-8-sig", "utf-8")
    json_max_file_bytes: int = 64 * 1024 * 1024
    json_max_depth: int = 16
    json_max_records: int = 1_000_000
    json_max_columns: int = 1_024
    jsonl_max_rows: int = 2_000_000
    jsonl_max_line_bytes: int = 4 * 1024 * 1024
    jsonl_allow_malformed_lines: bool = False
    allow_partial_batch: bool = True
    allow_symlinks: bool = False
    quarantine_security_failures: bool = True
    fail_on_duplicate_in_dataset: bool = False
    require_header_in_excel: bool = False
    retention_days: int | None = None
    chunk_size_rows: int = 10_000
    create_snapshot_on_success: bool = True
    persist_registry: bool = True

    def __post_init__(self) -> None:
        if not self.allowed_formats:
            raise ProcessingError(
                "allowed_formats must not be empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        normalised = tuple(fmt.lower().strip() for fmt in self.allowed_formats)
        unsupported = sorted(set(normalised) - _SUPPORTED_CONFIG_FORMATS)
        if unsupported:
            raise InputError(
                f"Unsupported RBI-1 configured format(s): {', '.join(unsupported)}. "
                "Parquet is deferred pending pyarrow/DuckDB approval (ADR-RBI-001/003).",
                code=ErrorCode.UNSUPPORTED_FORMAT,
            )
        object.__setattr__(self, "allowed_formats", normalised)
        for name, val in (
            ("csv_max_field_size_bytes", self.csv_max_field_size_bytes),
            ("csv_max_rows", self.csv_max_rows),
            ("csv_max_columns", self.csv_max_columns),
            ("excel_max_worksheets", self.excel_max_worksheets),
            ("excel_max_rows_per_sheet", self.excel_max_rows_per_sheet),
            ("excel_max_columns_per_sheet", self.excel_max_columns_per_sheet),
            ("json_max_file_bytes", self.json_max_file_bytes),
            ("json_max_depth", self.json_max_depth),
            ("json_max_records", self.json_max_records),
            ("json_max_columns", self.json_max_columns),
            ("jsonl_max_rows", self.jsonl_max_rows),
            ("jsonl_max_line_bytes", self.jsonl_max_line_bytes),
            ("chunk_size_rows", self.chunk_size_rows),
        ):
            if val <= 0:
                raise ProcessingError(
                    f"{name} must be positive.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
        if self.retention_days is not None and self.retention_days <= 0:
            raise ProcessingError(
                "retention_days must be positive when configured.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.json_max_depth > 64:
            raise SecurityError(
                "json_max_depth must not exceed 64 to prevent recursion/DoS.",
                code=ErrorCode.UNSAFE_CONFIGURATION,
            )

    def to_e3_ingestion_options(self) -> IngestionOptions:
        """Build compatible shared E3 `IngestionOptions` for CSV/XLSX/XLSM."""
        e3_formats = tuple(fmt for fmt in self.allowed_formats if fmt in {"csv", "xlsx", "xlsm"})
        if not e3_formats:
            e3_formats = ("csv", "xlsx", "xlsm")
        return IngestionOptions(
            allowed_formats=e3_formats,
            csv_encodings=self.csv_encodings,
            csv_delimiters=self.csv_delimiters,
            csv_require_header=self.csv_require_header,
            csv_max_field_size_bytes=self.csv_max_field_size_bytes,
            excel_allow_xlsm=self.excel_allow_xlsm,
            excel_allow_hidden_sheets=True,  # Inspect hidden sheets; filter by worksheet_policy.
            excel_max_worksheets=self.excel_max_worksheets,
            excel_max_rows_per_sheet=self.excel_max_rows_per_sheet,
            excel_max_columns_per_sheet=self.excel_max_columns_per_sheet,
            fail_on_duplicate_file=False,  # RBI registry handles dataset-scoped duplicate policy.
            allow_symlinks=self.allow_symlinks,
            cleanup_temp_on_error=True,
        )
