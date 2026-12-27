"""Immutable, type-safe domain models and downstream contracts for RBI-1 source management."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.logging import redact_sensitive_data
from workora_engine.core.models import ExecutionId, FileId, JobId, canonical_sha256, utc_now
from workora_engine.core.status import ExceptionSeverity, JobStatus

_SOURCE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rsrc_[0-9a-f]{32}$")
_DATASET_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rds_[0-9a-f]{32}$")
_BATCH_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rbatch_[0-9a-f]{32}$")
_SNAPSHOT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rsnap_[0-9a-f]{32}$")
_SHEET_REF_ID_RE: Final[re.Pattern[str]] = re.compile(r"^rws_[0-9a-f]{32}$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_CURRENCY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{3}$")
_MAX_META_TEXT_LEN: Final[int] = 1024
_MAX_TAG_COUNT: Final[int] = 32
_MAX_TAG_VALUE_LEN: Final[int] = 256


def _clean_text(value: str, *, field_name: str, max_len: int = _MAX_META_TEXT_LEN) -> str:
    if not isinstance(value, str):
        raise ProcessingError(
            f"{field_name} must be a string.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if "\x00" in value or any(ord(ch) < 32 and ch not in {"\n", "\t"} for ch in value):
        raise ProcessingError(
            f"{field_name} contains disallowed control characters.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    stripped = value.strip()
    if len(stripped) > max_len:
        raise ProcessingError(
            f"{field_name} exceeds maximum length of {max_len} characters.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return stripped


def _require_id(value: str, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ProcessingError(
            f"Invalid {label} format.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"label": label},
        )
    return value


@dataclass(frozen=True, slots=True)
class SourceId:
    """Stable opaque identifier for one registered reporting source file version."""

    value: str

    def __post_init__(self) -> None:
        _require_id(self.value, _SOURCE_ID_RE, "SourceId")

    @classmethod
    def generate(cls) -> SourceId:
        return cls(f"rsrc_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class DatasetId:
    """Stable opaque identifier for a logical reporting dataset."""

    value: str

    def __post_init__(self) -> None:
        _require_id(self.value, _DATASET_ID_RE, "DatasetId")

    @classmethod
    def generate(cls) -> DatasetId:
        return cls(f"rds_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class BatchId:
    """Stable opaque identifier for a multi-source reporting ingestion batch."""

    value: str

    def __post_init__(self) -> None:
        _require_id(self.value, _BATCH_ID_RE, "BatchId")

    @classmethod
    def generate(cls) -> BatchId:
        return cls(f"rbatch_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class SnapshotId:
    """Stable opaque identifier for an immutable reporting input snapshot."""

    value: str

    def __post_init__(self) -> None:
        _require_id(self.value, _SNAPSHOT_ID_RE, "SnapshotId")

    @classmethod
    def generate(cls) -> SnapshotId:
        return cls(f"rsnap_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class SheetRefId:
    """Stable identifier for one worksheet inside an ingested workbook source."""

    value: str

    def __post_init__(self) -> None:
        _require_id(self.value, _SHEET_REF_ID_RE, "SheetRefId")

    @classmethod
    def generate(cls) -> SheetRefId:
        return cls(f"rws_{uuid4().hex}")

    def __str__(self) -> str:
        return self.value


class SourceFormat(StrEnum):
    """Detected content format for reporting input sources."""

    CSV = "csv"
    XLSX = "xlsx"
    XLSM = "xlsm"
    JSON = "json"
    JSONL = "jsonl"
    PARQUET = "parquet"
    UNKNOWN = "unknown"


class SourceValidationStatus(StrEnum):
    """Validation outcome for a reporting source submission."""

    ACCEPTED = "ACCEPTED"
    ACCEPTED_WITH_WARNINGS = "ACCEPTED_WITH_WARNINGS"
    REJECTED = "REJECTED"
    QUARANTINED = "QUARANTINED"
    DUPLICATE_SUBMISSION = "DUPLICATE_SUBMISSION"
    PROCESSING_FAILED = "PROCESSING_FAILED"


class SourceProcessingStatus(StrEnum):
    """Lifecycle status of a registered reporting source."""

    REGISTERED = "REGISTERED"
    READY_FOR_PROFILING = "READY_FOR_PROFILING"
    QUARANTINED = "QUARANTINED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    SUPERSEDED = "SUPERSEDED"
    EXPIRED = "EXPIRED"


class SchemaDiscoveryStatus(StrEnum):
    """Status of downstream RBI-2 schema profiling (kept NOT_STARTED in RBI-1)."""

    NOT_STARTED = "NOT_STARTED"


class DatasetStatus(StrEnum):
    """Status of a logical reporting dataset."""

    ACTIVE = "ACTIVE"
    PARTIAL = "PARTIAL"
    EMPTY = "EMPTY"
    ARCHIVED = "ARCHIVED"


class SourceSubmissionKind(StrEnum):
    """Classification of a source submission relative to existing dataset history."""

    INITIAL = "INITIAL"
    DUPLICATE_SUBMISSION = "DUPLICATE_SUBMISSION"
    REPLACEMENT = "REPLACEMENT"
    NEW_PERIOD = "NEW_PERIOD"
    ADDITIONAL_FILE = "ADDITIONAL_FILE"
    CORRECTION = "CORRECTION"
    UNRELATED_SAME_FILENAME = "UNRELATED_SAME_FILENAME"


class VersionIntent(StrEnum):
    """Caller-supplied intent when submitting a file into a logical dataset."""

    AUTO = "AUTO"
    NEW_PERIOD = "NEW_PERIOD"
    ADDITIONAL = "ADDITIONAL"
    REPLACE = "REPLACE"
    CORRECT = "CORRECT"


@dataclass(frozen=True, slots=True)
class ReportingPeriod:
    """Explicit reporting period metadata (never inferred from filenames)."""

    label: str
    start_date: date | None = None
    end_date: date | None = None
    calendar_type: str = "CALENDAR"

    def __post_init__(self) -> None:
        cleaned_label = _clean_text(self.label, field_name="reporting_period.label", max_len=64)
        if not cleaned_label:
            raise ProcessingError(
                "reporting_period.label must not be empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        object.__setattr__(self, "label", cleaned_label)
        if self.start_date is not None and self.end_date is not None:
            if self.end_date < self.start_date:
                raise ProcessingError(
                    "reporting_period.end_date must be >= start_date.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
        object.__setattr__(
            self,
            "calendar_type",
            _clean_text(
                self.calendar_type, field_name="reporting_period.calendar_type", max_len=32
            ).upper(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "start_date": self.start_date.isoformat() if self.start_date else None,
            "end_date": self.end_date.isoformat() if self.end_date else None,
            "calendar_type": self.calendar_type,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ReportingPeriod:
        start_raw = raw.get("start_date")
        end_raw = raw.get("end_date")
        return cls(
            label=str(raw["label"]),
            start_date=date.fromisoformat(str(start_raw)) if start_raw else None,
            end_date=date.fromisoformat(str(end_raw)) if end_raw else None,
            calendar_type=str(raw.get("calendar_type", "CALENDAR")),
        )


@dataclass(frozen=True, slots=True)
class SourceBusinessContext:
    """Customer-supplied business context stored separately from technical metadata."""

    source_system: str | None = None
    business_description: str | None = None
    reporting_period: ReportingPeriod | None = None
    dataset_category: str | None = None
    declared_currency: str | None = None
    declared_date_field: str | None = None
    declared_identifier_fields: tuple[str, ...] = ()
    tags: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.source_system is not None:
            object.__setattr__(
                self,
                "source_system",
                _clean_text(self.source_system, field_name="source_system", max_len=128) or None,
            )
        if self.business_description is not None:
            object.__setattr__(
                self,
                "business_description",
                _clean_text(self.business_description, field_name="business_description") or None,
            )
        if self.dataset_category is not None:
            object.__setattr__(
                self,
                "dataset_category",
                _clean_text(self.dataset_category, field_name="dataset_category", max_len=64)
                or None,
            )
        if self.declared_currency is not None:
            curr = _clean_text(
                self.declared_currency, field_name="declared_currency", max_len=8
            ).upper()
            if not _CURRENCY_RE.fullmatch(curr):
                raise ProcessingError(
                    "declared_currency must be a 3-letter ISO-4217 code.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
            object.__setattr__(self, "declared_currency", curr)
        if self.declared_date_field is not None:
            object.__setattr__(
                self,
                "declared_date_field",
                _clean_text(
                    self.declared_date_field, field_name="declared_date_field", max_len=128
                )
                or None,
            )
        cleaned_ids = tuple(
            _clean_text(item, field_name="declared_identifier_field", max_len=128)
            for item in self.declared_identifier_fields
            if item.strip()
        )
        object.__setattr__(self, "declared_identifier_fields", cleaned_ids)
        if len(self.tags) > _MAX_TAG_COUNT:
            raise ProcessingError(
                f"tags count exceeds limit of {_MAX_TAG_COUNT}.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        cleaned_tags: list[tuple[str, str]] = []
        for k, v in self.tags:
            ck = _clean_text(k, field_name="tag_key", max_len=64)
            cv = _clean_text(v, field_name="tag_value", max_len=_MAX_TAG_VALUE_LEN)
            if ck:
                cleaned_tags.append((ck, cv))
        object.__setattr__(self, "tags", tuple(cleaned_tags))

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_system": self.source_system,
            "business_description": self.business_description,
            "reporting_period": (
                self.reporting_period.to_dict() if self.reporting_period is not None else None
            ),
            "dataset_category": self.dataset_category,
            "declared_currency": self.declared_currency,
            "declared_date_field": self.declared_date_field,
            "declared_identifier_fields": list(self.declared_identifier_fields),
            "tags": dict(self.tags),
        }

    def to_log_dict(self) -> dict[str, Any]:
        """Return redacted metadata safe for structured operational logs."""
        result: dict[str, Any] = redact_sensitive_data(self.to_dict())
        return result

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SourceBusinessContext:
        period_raw = raw.get("reporting_period")
        tags_raw = raw.get("tags", {})
        tags_tuple = (
            tuple((str(k), str(v)) for k, v in tags_raw.items())
            if isinstance(tags_raw, Mapping)
            else ()
        )
        return cls(
            source_system=str(raw["source_system"]) if raw.get("source_system") else None,
            business_description=(
                str(raw["business_description"]) if raw.get("business_description") else None
            ),
            reporting_period=(
                ReportingPeriod.from_dict(period_raw) if isinstance(period_raw, Mapping) else None
            ),
            dataset_category=str(raw["dataset_category"]) if raw.get("dataset_category") else None,
            declared_currency=(
                str(raw["declared_currency"]) if raw.get("declared_currency") else None
            ),
            declared_date_field=(
                str(raw["declared_date_field"]) if raw.get("declared_date_field") else None
            ),
            declared_identifier_fields=tuple(
                str(x) for x in raw.get("declared_identifier_fields", ())
            ),
            tags=tags_tuple,
        )


@dataclass(frozen=True, slots=True)
class SourceValidationIssue:
    """Structured reporting source validation diagnostic (customer vs technical split)."""

    category: str
    severity: ExceptionSeverity
    error_code: ErrorCode | None
    message: str
    technical_diagnostic: str
    can_continue: bool
    sheet_name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "severity": self.severity.value,
            "error_code": self.error_code.value if self.error_code is not None else None,
            "message": self.message,
            "technical_diagnostic": self.technical_diagnostic,
            "can_continue": self.can_continue,
            "sheet_name": self.sheet_name,
        }

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "severity": self.severity.value,
            "error_code": self.error_code.value if self.error_code is not None else None,
            "message": self.message,
            "can_continue": self.can_continue,
            "sheet_name": self.sheet_name,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SourceValidationIssue:
        code_raw = raw.get("error_code")
        return cls(
            category=str(raw["category"]),
            severity=ExceptionSeverity(str(raw["severity"])),
            error_code=ErrorCode(str(code_raw)) if code_raw else None,
            message=str(raw["message"]),
            technical_diagnostic=str(raw.get("technical_diagnostic", "")),
            can_continue=bool(raw["can_continue"]),
            sheet_name=str(raw["sheet_name"]) if raw.get("sheet_name") else None,
        )


@dataclass(frozen=True, slots=True)
class WorksheetSourceRef:
    """Independent source reference for a single Excel worksheet."""

    sheet_ref_id: SheetRefId
    workbook_source_id: SourceId
    sheet_name: str
    sheet_index: int
    state: str
    is_empty: bool
    row_count: int
    column_count: int
    headers: tuple[str, ...]
    duplicate_headers: tuple[str, ...]
    missing_header_positions: tuple[int, ...]
    merged_cell_count: int
    formula_cell_count: int
    formula_without_cached_value_count: int
    selected: bool
    selection_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sheet_ref_id": self.sheet_ref_id.value,
            "workbook_source_id": self.workbook_source_id.value,
            "sheet_name": self.sheet_name,
            "sheet_index": self.sheet_index,
            "state": self.state,
            "is_empty": self.is_empty,
            "row_count": self.row_count,
            "column_count": self.column_count,
            "headers": list(self.headers),
            "duplicate_headers": list(self.duplicate_headers),
            "missing_header_positions": list(self.missing_header_positions),
            "merged_cell_count": self.merged_cell_count,
            "formula_cell_count": self.formula_cell_count,
            "formula_without_cached_value_count": self.formula_without_cached_value_count,
            "selected": self.selected,
            "selection_reason": self.selection_reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WorksheetSourceRef:
        return cls(
            sheet_ref_id=SheetRefId(str(raw["sheet_ref_id"])),
            workbook_source_id=SourceId(str(raw["workbook_source_id"])),
            sheet_name=str(raw["sheet_name"]),
            sheet_index=int(raw["sheet_index"]),
            state=str(raw["state"]),
            is_empty=bool(raw["is_empty"]),
            row_count=int(raw["row_count"]),
            column_count=int(raw["column_count"]),
            headers=tuple(str(h) for h in raw.get("headers", ())),
            duplicate_headers=tuple(str(h) for h in raw.get("duplicate_headers", ())),
            missing_header_positions=tuple(int(i) for i in raw.get("missing_header_positions", ())),
            merged_cell_count=int(raw.get("merged_cell_count", 0)),
            formula_cell_count=int(raw.get("formula_cell_count", 0)),
            formula_without_cached_value_count=int(
                raw.get("formula_without_cached_value_count", 0)
            ),
            selected=bool(raw["selected"]),
            selection_reason=str(raw.get("selection_reason", "")),
        )


@dataclass(frozen=True, slots=True)
class JsonSourceMetadata:
    """Technical inspection metadata for JSON and JSONL sources."""

    structure_kind: str  # "array_of_objects", "object", "object_with_records", "jsonl_objects"
    encoding: str
    has_bom: bool
    record_count: int
    empty_line_count: int
    malformed_line_count: int
    top_level_keys: tuple[str, ...]
    observed_record_keys: tuple[str, ...]
    max_observed_depth: int
    records_key_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "structure_kind": self.structure_kind,
            "encoding": self.encoding,
            "has_bom": self.has_bom,
            "record_count": self.record_count,
            "empty_line_count": self.empty_line_count,
            "malformed_line_count": self.malformed_line_count,
            "top_level_keys": list(self.top_level_keys),
            "observed_record_keys": list(self.observed_record_keys),
            "max_observed_depth": self.max_observed_depth,
            "records_key_path": self.records_key_path,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> JsonSourceMetadata:
        return cls(
            structure_kind=str(raw["structure_kind"]),
            encoding=str(raw["encoding"]),
            has_bom=bool(raw["has_bom"]),
            record_count=int(raw["record_count"]),
            empty_line_count=int(raw.get("empty_line_count", 0)),
            malformed_line_count=int(raw.get("malformed_line_count", 0)),
            top_level_keys=tuple(str(k) for k in raw.get("top_level_keys", ())),
            observed_record_keys=tuple(str(k) for k in raw.get("observed_record_keys", ())),
            max_observed_depth=int(raw.get("max_observed_depth", 0)),
            records_key_path=(
                str(raw["records_key_path"]) if raw.get("records_key_path") else None
            ),
        )


@dataclass(frozen=True, slots=True)
class SourceInputSpec:
    """Caller request describing one source file to ingest."""

    path: str | Path
    source_name: str | None = None
    dataset_id: DatasetId | None = None
    dataset_name: str | None = None
    dataset_description: str | None = None
    business_context: SourceBusinessContext = field(default_factory=SourceBusinessContext)
    version_intent: VersionIntent = VersionIntent.AUTO
    parent_source_id: SourceId | None = None
    replaces_source_id: SourceId | None = None
    selected_sheets: tuple[str, ...] | None = None
    json_records_key: str | None = None

    def __post_init__(self) -> None:
        if self.source_name is not None:
            object.__setattr__(
                self,
                "source_name",
                _clean_text(self.source_name, field_name="source_name", max_len=160) or None,
            )
        if self.dataset_name is not None:
            object.__setattr__(
                self,
                "dataset_name",
                _clean_text(self.dataset_name, field_name="dataset_name", max_len=160) or None,
            )
        if self.dataset_description is not None:
            object.__setattr__(
                self,
                "dataset_description",
                _clean_text(self.dataset_description, field_name="dataset_description") or None,
            )
        if self.json_records_key is not None:
            object.__setattr__(
                self,
                "json_records_key",
                _clean_text(self.json_records_key, field_name="json_records_key", max_len=128)
                or None,
            )


@dataclass(frozen=True, slots=True)
class ReportingSourceRecord:
    """Immutable metadata record for a registered reporting source file version."""

    source_id: SourceId
    file_id: FileId
    dataset_id: DatasetId | None
    source_name: str
    original_filename: str
    storage_key: str | None
    quarantine_storage_key: str | None
    detected_format: SourceFormat
    file_size_bytes: int
    sha256: str | None
    ingested_at: datetime
    business_context: SourceBusinessContext
    batch_id: BatchId
    job_id: JobId
    execution_id: ExecutionId
    validation_status: SourceValidationStatus
    processing_status: SourceProcessingStatus
    schema_discovery_status: SchemaDiscoveryStatus
    source_version: int
    submission_kind: SourceSubmissionKind
    parent_source_id: SourceId | None = None
    replaces_source_id: SourceId | None = None
    duplicate_of_source_id: SourceId | None = None
    worksheet_refs: tuple[WorksheetSourceRef, ...] = ()
    csv_metadata_summary: dict[str, Any] | None = None
    json_metadata: JsonSourceMetadata | None = None
    validation_issues: tuple[SourceValidationIssue, ...] = ()
    retention_until: datetime | None = None
    has_macros: bool = False

    def __post_init__(self) -> None:
        if self.source_version < 1:
            raise ProcessingError(
                "source_version must be >= 1.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.sha256 is not None and not _SHA256_RE.fullmatch(self.sha256):
            raise ProcessingError(
                "Invalid SHA-256 hex digest in ReportingSourceRecord.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.ingested_at.tzinfo is None:
            object.__setattr__(self, "ingested_at", self.ingested_at.replace(tzinfo=UTC))

    def to_public_dict(self) -> dict[str, Any]:
        """Return safe metadata excluding internal storage paths/keys."""
        return {
            "source_id": self.source_id.value,
            "dataset_id": self.dataset_id.value if self.dataset_id else None,
            "source_name": self.source_name,
            "original_filename": self.original_filename,
            "detected_format": self.detected_format.value,
            "file_size_bytes": self.file_size_bytes,
            "sha256": self.sha256,
            "ingested_at": self.ingested_at.isoformat(),
            "business_context": self.business_context.to_dict(),
            "batch_id": self.batch_id.value,
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "validation_status": self.validation_status.value,
            "processing_status": self.processing_status.value,
            "schema_discovery_status": self.schema_discovery_status.value,
            "source_version": self.source_version,
            "submission_kind": self.submission_kind.value,
            "parent_source_id": self.parent_source_id.value if self.parent_source_id else None,
            "replaces_source_id": (
                self.replaces_source_id.value if self.replaces_source_id else None
            ),
            "duplicate_of_source_id": (
                self.duplicate_of_source_id.value if self.duplicate_of_source_id else None
            ),
            "worksheet_refs": [ws.to_dict() for ws in self.worksheet_refs],
            "csv_metadata_summary": self.csv_metadata_summary,
            "json_metadata": self.json_metadata.to_dict() if self.json_metadata else None,
            "validation_issues": [v.to_public_dict() for v in self.validation_issues],
            "retention_until": (
                self.retention_until.isoformat() if self.retention_until else None
            ),
            "has_macros": self.has_macros,
        }

    def to_storage_dict(self) -> dict[str, Any]:
        """Full registry persistence payload including opaque logical storage keys."""
        payload = self.to_public_dict()
        payload["file_id"] = self.file_id.value
        payload["storage_key"] = self.storage_key
        payload["quarantine_storage_key"] = self.quarantine_storage_key
        payload["validation_issues"] = [v.to_dict() for v in self.validation_issues]
        return payload

    @classmethod
    def from_storage_dict(cls, raw: Mapping[str, Any]) -> ReportingSourceRecord:
        ret_raw = raw.get("retention_until")
        return cls(
            source_id=SourceId(str(raw["source_id"])),
            file_id=FileId(str(raw["file_id"])),
            dataset_id=DatasetId(str(raw["dataset_id"])) if raw.get("dataset_id") else None,
            source_name=str(raw["source_name"]),
            original_filename=str(raw["original_filename"]),
            storage_key=str(raw["storage_key"]) if raw.get("storage_key") else None,
            quarantine_storage_key=(
                str(raw["quarantine_storage_key"]) if raw.get("quarantine_storage_key") else None
            ),
            detected_format=SourceFormat(str(raw["detected_format"])),
            file_size_bytes=int(raw["file_size_bytes"]),
            sha256=str(raw["sha256"]) if raw.get("sha256") else None,
            ingested_at=datetime.fromisoformat(str(raw["ingested_at"])),
            business_context=SourceBusinessContext.from_dict(raw.get("business_context", {})),
            batch_id=BatchId(str(raw["batch_id"])),
            job_id=JobId(str(raw["job_id"])),
            execution_id=ExecutionId(str(raw["execution_id"])),
            validation_status=SourceValidationStatus(str(raw["validation_status"])),
            processing_status=SourceProcessingStatus(str(raw["processing_status"])),
            schema_discovery_status=SchemaDiscoveryStatus(
                str(raw.get("schema_discovery_status", SchemaDiscoveryStatus.NOT_STARTED.value))
            ),
            source_version=int(raw["source_version"]),
            submission_kind=SourceSubmissionKind(str(raw["submission_kind"])),
            parent_source_id=(
                SourceId(str(raw["parent_source_id"])) if raw.get("parent_source_id") else None
            ),
            replaces_source_id=(
                SourceId(str(raw["replaces_source_id"])) if raw.get("replaces_source_id") else None
            ),
            duplicate_of_source_id=(
                SourceId(str(raw["duplicate_of_source_id"]))
                if raw.get("duplicate_of_source_id")
                else None
            ),
            worksheet_refs=tuple(
                WorksheetSourceRef.from_dict(w) for w in raw.get("worksheet_refs", ())
            ),
            csv_metadata_summary=(
                dict(raw["csv_metadata_summary"])
                if isinstance(raw.get("csv_metadata_summary"), Mapping)
                else None
            ),
            json_metadata=(
                JsonSourceMetadata.from_dict(raw["json_metadata"])
                if isinstance(raw.get("json_metadata"), Mapping)
                else None
            ),
            validation_issues=tuple(
                SourceValidationIssue.from_dict(v) for v in raw.get("validation_issues", ())
            ),
            retention_until=datetime.fromisoformat(str(ret_raw)) if ret_raw else None,
            has_macros=bool(raw.get("has_macros", False)),
        )


@dataclass(frozen=True, slots=True)
class LogicalDatasetRecord:
    """Logical reporting dataset grouping one or more physical source files and versions."""

    dataset_id: DatasetId
    dataset_name: str
    dataset_description: str | None
    dataset_category: str | None
    source_ids: tuple[SourceId, ...]
    latest_version: int
    reporting_periods: tuple[str, ...]
    status: DatasetStatus
    created_at: datetime
    updated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id.value,
            "dataset_name": self.dataset_name,
            "dataset_description": self.dataset_description,
            "dataset_category": self.dataset_category,
            "source_ids": [sid.value for sid in self.source_ids],
            "latest_version": self.latest_version,
            "reporting_periods": list(self.reporting_periods),
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> LogicalDatasetRecord:
        return cls(
            dataset_id=DatasetId(str(raw["dataset_id"])),
            dataset_name=str(raw["dataset_name"]),
            dataset_description=(
                str(raw["dataset_description"]) if raw.get("dataset_description") else None
            ),
            dataset_category=str(raw["dataset_category"]) if raw.get("dataset_category") else None,
            source_ids=tuple(SourceId(str(s)) for s in raw.get("source_ids", ())),
            latest_version=int(raw.get("latest_version", 0)),
            reporting_periods=tuple(str(p) for p in raw.get("reporting_periods", ())),
            status=DatasetStatus(str(raw["status"])),
            created_at=datetime.fromisoformat(str(raw["created_at"])),
            updated_at=datetime.fromisoformat(str(raw["updated_at"])),
        )


@dataclass(frozen=True, slots=True)
class SourceSnapshotMember:
    """One pinned source version captured inside an immutable SourceSnapshot."""

    source_id: SourceId
    dataset_id: DatasetId | None
    source_version: int
    detected_format: SourceFormat
    sha256: str
    storage_key: str
    reporting_period_label: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id.value,
            "dataset_id": self.dataset_id.value if self.dataset_id else None,
            "source_version": self.source_version,
            "detected_format": self.detected_format.value,
            "sha256": self.sha256,
            "storage_key": self.storage_key,
            "reporting_period_label": self.reporting_period_label,
        }

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id.value,
            "dataset_id": self.dataset_id.value if self.dataset_id else None,
            "source_version": self.source_version,
            "detected_format": self.detected_format.value,
            "sha256": self.sha256,
            "reporting_period_label": self.reporting_period_label,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SourceSnapshotMember:
        return cls(
            source_id=SourceId(str(raw["source_id"])),
            dataset_id=DatasetId(str(raw["dataset_id"])) if raw.get("dataset_id") else None,
            source_version=int(raw["source_version"]),
            detected_format=SourceFormat(str(raw["detected_format"])),
            sha256=str(raw["sha256"]),
            storage_key=str(raw["storage_key"]),
            reporting_period_label=(
                str(raw["reporting_period_label"]) if raw.get("reporting_period_label") else None
            ),
        )


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    """Immutable snapshot binding downstream RBI executions to exact source versions."""

    snapshot_id: SnapshotId
    job_id: JobId
    execution_id: ExecutionId
    created_at: datetime
    members: tuple[SourceSnapshotMember, ...]
    manifest_sha256: str
    description: str | None = None

    @classmethod
    def create(
        cls,
        *,
        job_id: JobId,
        execution_id: ExecutionId,
        members: tuple[SourceSnapshotMember, ...],
        description: str | None = None,
    ) -> SourceSnapshot:
        ordered = tuple(sorted(members, key=lambda m: (m.source_id.value, m.source_version)))
        digest = canonical_sha256([m.to_public_dict() for m in ordered])
        return cls(
            snapshot_id=SnapshotId.generate(),
            job_id=job_id,
            execution_id=execution_id,
            created_at=utc_now(),
            members=ordered,
            manifest_sha256=digest,
            description=description,
        )

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id.value,
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "created_at": self.created_at.isoformat(),
            "members": [m.to_dict() for m in self.members],
            "manifest_sha256": self.manifest_sha256,
            "description": self.description,
        }

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id.value,
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "created_at": self.created_at.isoformat(),
            "members": [m.to_public_dict() for m in self.members],
            "manifest_sha256": self.manifest_sha256,
            "description": self.description,
        }

    @classmethod
    def from_storage_dict(cls, raw: Mapping[str, Any]) -> SourceSnapshot:
        return cls(
            snapshot_id=SnapshotId(str(raw["snapshot_id"])),
            job_id=JobId(str(raw["job_id"])),
            execution_id=ExecutionId(str(raw["execution_id"])),
            created_at=datetime.fromisoformat(str(raw["created_at"])),
            members=tuple(SourceSnapshotMember.from_dict(m) for m in raw.get("members", ())),
            manifest_sha256=str(raw["manifest_sha256"]),
            description=str(raw["description"]) if raw.get("description") else None,
        )


@dataclass(frozen=True, slots=True)
class SourceIntegrityCheck:
    """Result of verifying stored source bytes against recorded SHA-256."""

    source_id: SourceId
    expected_sha256: str | None
    actual_sha256: str | None
    intact: bool
    reason: str


@dataclass(frozen=True, slots=True)
class SourceRecordChunk:
    """Streaming chunk contract delivered to RBI-2..RBI-8 (zero raw filesystem paths)."""

    source_id: SourceId
    source_version: int
    detected_format: SourceFormat
    sheet_name: str | None
    chunk_index: int
    columns: tuple[str, ...]
    row_numbers: tuple[int, ...]
    rows: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class ReportingIngestionExecution:
    """Execution summary for one RBI-1 single- or multi-source ingestion run."""

    execution_id: ExecutionId
    job_id: JobId
    batch_id: BatchId
    idempotency_key: str | None
    source_ids: tuple[SourceId, ...]
    snapshot_id: SnapshotId | None
    started_at: datetime
    completed_at: datetime
    status: JobStatus
    attempt_number: int
    accepted_count: int
    accepted_with_warnings_count: int
    duplicate_count: int
    rejected_count: int
    quarantined_count: int
    failed_count: int
    warning_count: int
    errors: tuple[dict[str, Any], ...]
    duration_ms: int
    peak_memory_bytes: int | None = None
    temp_disk_bytes: int = 0
    cancelled: bool = False
    reused_from_execution_id: ExecutionId | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "execution_id": self.execution_id.value,
            "job_id": self.job_id.value,
            "batch_id": self.batch_id.value,
            "idempotency_key": self.idempotency_key,
            "source_ids": [s.value for s in self.source_ids],
            "snapshot_id": self.snapshot_id.value if self.snapshot_id else None,
            "started_at": self.started_at.isoformat(),
            "completed_at": self.completed_at.isoformat(),
            "status": self.status.value,
            "attempt_number": self.attempt_number,
            "accepted_count": self.accepted_count,
            "accepted_with_warnings_count": self.accepted_with_warnings_count,
            "duplicate_count": self.duplicate_count,
            "rejected_count": self.rejected_count,
            "quarantined_count": self.quarantined_count,
            "failed_count": self.failed_count,
            "warning_count": self.warning_count,
            "errors": list(self.errors),
            "duration_ms": self.duration_ms,
            "peak_memory_bytes": self.peak_memory_bytes,
            "temp_disk_bytes": self.temp_disk_bytes,
            "cancelled": self.cancelled,
            "reused_from_execution_id": (
                self.reused_from_execution_id.value if self.reused_from_execution_id else None
            ),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ReportingIngestionExecution:
        return cls(
            execution_id=ExecutionId(str(raw["execution_id"])),
            job_id=JobId(str(raw["job_id"])),
            batch_id=BatchId(str(raw["batch_id"])),
            idempotency_key=str(raw["idempotency_key"]) if raw.get("idempotency_key") else None,
            source_ids=tuple(SourceId(str(s)) for s in raw.get("source_ids", ())),
            snapshot_id=SnapshotId(str(raw["snapshot_id"])) if raw.get("snapshot_id") else None,
            started_at=datetime.fromisoformat(str(raw["started_at"])),
            completed_at=datetime.fromisoformat(str(raw["completed_at"])),
            status=JobStatus(str(raw["status"])),
            attempt_number=int(raw.get("attempt_number", 1)),
            accepted_count=int(raw.get("accepted_count", 0)),
            accepted_with_warnings_count=int(raw.get("accepted_with_warnings_count", 0)),
            duplicate_count=int(raw.get("duplicate_count", 0)),
            rejected_count=int(raw.get("rejected_count", 0)),
            quarantined_count=int(raw.get("quarantined_count", 0)),
            failed_count=int(raw.get("failed_count", 0)),
            warning_count=int(raw.get("warning_count", 0)),
            errors=tuple(dict(e) for e in raw.get("errors", ()) if isinstance(e, Mapping)),
            duration_ms=int(raw.get("duration_ms", 0)),
            peak_memory_bytes=(
                int(raw["peak_memory_bytes"])
                if raw.get("peak_memory_bytes") is not None
                else None
            ),
            temp_disk_bytes=int(raw.get("temp_disk_bytes", 0)),
            cancelled=bool(raw.get("cancelled", False)),
            reused_from_execution_id=(
                ExecutionId(str(raw["reused_from_execution_id"]))
                if raw.get("reused_from_execution_id")
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class ReportingBatchResult:
    """Return contract for `ReportingIngestionService.ingest_sources()`."""

    execution: ReportingIngestionExecution
    sources: tuple[ReportingSourceRecord, ...]
    snapshot: SourceSnapshot | None
    datasets: tuple[LogicalDatasetRecord, ...]
