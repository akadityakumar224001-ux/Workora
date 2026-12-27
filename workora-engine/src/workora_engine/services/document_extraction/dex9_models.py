"""Versioned schemas, policies, data dictionary, and package models for DEX-9 (`dex9.v1`).

Reuses `DeliveryReason` and `ArtifactRecord` from `workora_engine.delivery.models`.
Zero external runtime dependencies (`dependencies = []`); Parquet evaluated and deferred.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final, Literal

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import utc_now
from workora_engine.delivery.models import ArtifactRecord, DeliveryReason
from workora_engine.services.document_extraction.dex5_models import CanonicalInvoiceRecord
from workora_engine.services.document_extraction.dex6_models import DocumentValidationReport
from workora_engine.services.document_extraction.dex7_models import ReviewCase

DEX9_SCHEMA_VERSION: Final[str] = "dex9.v1"
DEX9_MANIFEST_VERSION: Final[str] = "dex9.manifest.v1"


class DeliveryPolicy(StrEnum):
    """Configurable package inclusion/release policy per DEX-9 §3."""

    APPROVED_ONLY = "APPROVED_ONLY"
    APPROVED_WITH_WARNINGS = "APPROVED_WITH_WARNINGS"
    REVIEW_EXPORT = "REVIEW_EXPORT"
    DIAGNOSTIC_EXPORT = "DIAGNOSTIC_EXPORT"


class ReleaseClassification(StrEnum):
    """Explicit lifecycle classification separating extraction, review & release."""

    EXTRACTED = "EXTRACTED"
    VALIDATED = "VALIDATED"
    VALIDATED_WITH_WARNINGS = "VALIDATED_WITH_WARNINGS"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    HUMAN_REVIEWED = "HUMAN_REVIEWED"
    CORRECTED = "CORRECTED"
    APPROVED_FOR_RELEASE = "APPROVED_FOR_RELEASE"
    REJECTED_OR_EXCLUDED = "REJECTED_OR_EXCLUDED"


class ExportFormat(StrEnum):
    """Supported DEX-9 output formats (Parquet deferred: pyarrow unavailable)."""

    CSV = "CSV"
    XLSX = "XLSX"
    JSON = "JSON"
    JSONL = "JSONL"


INVOICE_SUMMARY_COLUMNS: Final[tuple[str, ...]] = (
    "document_id",
    "batch_id",
    "invoice_number",
    "invoice_type",
    "vendor_name",
    "vendor_identifier",
    "buyer_name",
    "buyer_identifier",
    "invoice_date",
    "due_date",
    "purchase_order_reference",
    "currency",
    "subtotal",
    "discount",
    "tax_total",
    "total_amount",
    "amount_paid",
    "balance_due",
    "extraction_status",
    "validation_status",
    "review_status",
    "release_status",
    "source_document_reference",
)
INVOICE_NUMERIC_COLUMNS: Final[frozenset[str]] = frozenset(
    {"subtotal", "discount", "tax_total", "total_amount", "amount_paid", "balance_due"}
)

LINE_ITEM_COLUMNS: Final[tuple[str, ...]] = (
    "document_id",
    "invoice_number",
    "line_item_id",
    "description",
    "product_or_service_code",
    "quantity",
    "unit",
    "unit_price",
    "discount",
    "tax_rate",
    "tax_amount",
    "line_total",
    "currency",
    "source_page",
    "extraction_evidence_reference",
    "validation_status",
)
LINE_ITEM_NUMERIC_COLUMNS: Final[frozenset[str]] = frozenset(
    {"quantity", "unit_price", "discount", "tax_rate", "tax_amount", "line_total"}
)

TAX_DETAIL_COLUMNS: Final[tuple[str, ...]] = (
    "document_id",
    "invoice_number",
    "tax_type",
    "tax_rate",
    "taxable_amount",
    "tax_amount",
    "currency",
    "source_evidence_reference",
)
TAX_DETAIL_NUMERIC_COLUMNS: Final[frozenset[str]] = frozenset(
    {"tax_rate", "taxable_amount", "tax_amount"}
)

EXCEPTION_COLUMNS: Final[tuple[str, ...]] = (
    "exception_id",
    "document_id",
    "invoice_reference",
    "exception_category",
    "severity",
    "description",
    "affected_field",
    "evidence_reference",
    "review_status",
    "resolution_status",
    "audit_reference",
)

PROCESSING_SUMMARY_COLUMNS: Final[tuple[str, ...]] = (
    "batch_id",
    "document_id",
    "processing_status",
    "pages_processed",
    "extraction_method_summary",
    "extraction_status",
    "validation_result",
    "review_result",
    "release_eligibility",
    "release_reason",
    "processing_warnings",
    "failure_reason",
)

DATA_DICTIONARY_COLUMNS: Final[tuple[str, ...]] = (
    "dataset",
    "field_name",
    "business_meaning",
    "data_type",
    "required",
    "null_semantics",
    "date_currency_convention",
    "source_or_derivation",
    "validation_meaning",
    "known_limitations",
)


@dataclass(frozen=True, slots=True)
class DataDictionaryEntry:
    dataset: str
    field_name: str
    business_meaning: str
    data_type: str
    required: bool
    null_semantics: str
    date_currency_convention: str
    source_or_derivation: str
    validation_meaning: str
    known_limitations: str

    def to_row(self) -> tuple[str, ...]:
        return (
            self.dataset,
            self.field_name,
            self.business_meaning,
            self.data_type,
            "REQUIRED" if self.required else "OPTIONAL",
            self.null_semantics,
            self.date_currency_convention,
            self.source_or_derivation,
            self.validation_meaning,
            self.known_limitations,
        )


def build_default_data_dictionary() -> tuple[DataDictionaryEntry, ...]:
    """Generate complete business-friendly dictionary entries for all output datasets."""
    entries: list[DataDictionaryEntry] = []

    def _add_group(
        ds: str,
        cols: tuple[str, ...],
        num_cols: frozenset[str],
        req_cols: frozenset[str],
    ) -> None:
        for col in cols:
            if col in num_cols:
                dtype = "decimal_string"
                conv = "Exact Decimal (no silent rounding); currency in 'currency' column."
            elif "date" in col:
                dtype = "date_iso"
                conv = "ISO-8601 YYYY-MM-DD (ambiguous source dates left blank)."
            elif col in {"source_page", "pages_processed"}:
                dtype = "integer"
                conv = "1-indexed page count or page reference."
            else:
                dtype = "string"
                conv = "UTF-8 text; identifiers preserved as text (leading zeros kept)."
            entries.append(
                DataDictionaryEntry(
                    dataset=ds,
                    field_name=col,
                    business_meaning=col.replace("_", " ").capitalize() + ".",
                    data_type=dtype,
                    required=col in req_cols,
                    null_semantics="Empty string in CSV/XLSX or null in JSON means absent/missing.",
                    date_currency_convention=conv,
                    source_or_derivation=(
                        "Derived from DEX-5/6/7/8 processing lineage; original raw values retained."
                    ),
                    validation_meaning=(
                        "Reflects deterministic internal checks only (not legal tax certification)."
                    ),
                    known_limitations=(
                        "Masked where sensitive (bank/tax IDs hidden unless explicitly enabled)."
                    ),
                )
            )

    _add_group(
        "Invoice Summary",
        INVOICE_SUMMARY_COLUMNS,
        INVOICE_NUMERIC_COLUMNS,
        frozenset({"document_id", "batch_id", "invoice_type", "release_status"}),
    )
    _add_group(
        "Line Items",
        LINE_ITEM_COLUMNS,
        LINE_ITEM_NUMERIC_COLUMNS,
        frozenset({"document_id", "line_item_id"}),
    )
    _add_group(
        "Tax Details",
        TAX_DETAIL_COLUMNS,
        TAX_DETAIL_NUMERIC_COLUMNS,
        frozenset({"document_id"}),
    )
    _add_group(
        "Exceptions",
        EXCEPTION_COLUMNS,
        frozenset(),
        frozenset({"exception_id", "document_id", "severity", "resolution_status"}),
    )
    _add_group(
        "Processing Summary",
        PROCESSING_SUMMARY_COLUMNS,
        frozenset(),
        frozenset({"batch_id", "document_id", "processing_status", "release_eligibility"}),
    )
    return tuple(entries)


@dataclass(frozen=True, slots=True)
class Dex9ExportConfig:
    """Strictly validated DEX-9 output and delivery packaging configuration."""

    output_schema_version: str = DEX9_SCHEMA_VERSION
    manifest_version: str = DEX9_MANIFEST_VERSION
    delivery_policy: DeliveryPolicy = DeliveryPolicy.APPROVED_WITH_WARNINGS
    formats: tuple[ExportFormat, ...] = (
        ExportFormat.CSV,
        ExportFormat.XLSX,
        ExportFormat.JSON,
        ExportFormat.JSONL,
    )
    csv_delimiter: str = ","
    csv_include_bom: bool = False
    csv_quoting: Literal[0, 1, 2, 3, 4, 5] = csv.QUOTE_MINIMAL
    xlsx_max_rows_per_sheet: int = 1_048_576
    max_output_bytes: int = 512 * 1024 * 1024
    include_zip_package: bool = True
    include_sensitive_fields: bool = False
    sanitize_spreadsheet_formulas: bool = True
    require_review_approval_for_reviewed: bool = True
    delivery_reason: DeliveryReason = DeliveryReason.ORIGINAL_EXECUTION
    version_reason: str = "Initial DEX-9 delivery package."

    def __post_init__(self) -> None:
        if not self.formats:
            raise ProcessingError(
                "At least one ExportFormat must be configured.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if len(self.csv_delimiter) != 1:
            raise ProcessingError(
                "csv_delimiter must be a single character.", code=ErrorCode.CONFIGURATION_ERROR
            )
        if self.xlsx_max_rows_per_sheet < 2 or self.xlsx_max_rows_per_sheet > 1_048_576:
            raise ProcessingError(
                "xlsx_max_rows_per_sheet must be between 2 and 1,048,576.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_output_bytes <= 0:
            raise ProcessingError(
                "max_output_bytes must be > 0.", code=ErrorCode.CONFIGURATION_ERROR
            )


@dataclass(frozen=True, slots=True)
class Dex9DocumentInput:
    """One document's upstream outputs submitted for DEX-9 consolidation & packaging."""

    batch_id: str
    document_id: str
    source_sha256: str
    processing_status: str
    pages_processed: int
    extraction_method_summary: str
    canonical_record: CanonicalInvoiceRecord | None = None
    validation_report: DocumentValidationReport | None = None
    review_case: ReviewCase | None = None
    warnings: tuple[str, ...] = ()
    failure_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ReleaseDecisionRecord:
    """Traceable per-document inclusion, exclusion, or segregation decision."""

    batch_id: str
    document_id: str
    derived_document_id: str | None
    classification: ReleaseClassification
    included_in_primary: bool
    included_in_review_export: bool
    excluded_from_approved: bool
    reason: str


@dataclass(frozen=True, slots=True)
class ConsolidatedDatasetBundle:
    """Decimal-safe consolidated business datasets ready for format writers."""

    schema_version: str
    policy: DeliveryPolicy
    invoice_summary_rows: tuple[dict[str, str], ...]
    line_item_rows: tuple[dict[str, str], ...]
    tax_detail_rows: tuple[dict[str, str], ...]
    exception_rows: tuple[dict[str, str], ...]
    processing_summary_rows: tuple[dict[str, str], ...]
    review_invoice_rows: tuple[dict[str, str], ...]
    excluded_document_rows: tuple[dict[str, str], ...]
    nested_invoices: tuple[dict[str, Any], ...]
    currency_totals: dict[str, dict[str, Decimal]]
    release_decisions: tuple[ReleaseDecisionRecord, ...]
    counts_by_classification: dict[str, int]
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Dex9VerificationCheck:
    check_name: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"check_name": self.check_name, "passed": self.passed, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class Dex9PackageManifest:
    """Versioned, independently verifiable DEX-9 delivery manifest (no secrets)."""

    package_id: str
    package_version: str
    version_number: int
    batch_ids: tuple[str, ...]
    job_id: str
    execution_id: str
    engine_version: str
    extraction_pipeline_version: str
    configuration_version: str
    output_schema_version: str
    manifest_version: str
    release_policy: str
    counts_by_classification: dict[str, int]
    record_counts: dict[str, int]
    currency_totals: dict[str, dict[str, str]]
    artifacts: tuple[dict[str, Any], ...]
    validation_summary: dict[str, int]
    review_summary: dict[str, int]
    warning_count: int
    provenance_refs: tuple[str, ...]
    content_tree_sha256: str
    generated_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_id": self.package_id,
            "package_version": self.package_version,
            "version_number": self.version_number,
            "batch_ids": list(self.batch_ids),
            "job_id": self.job_id,
            "execution_id": self.execution_id,
            "engine_version": self.engine_version,
            "extraction_pipeline_version": self.extraction_pipeline_version,
            "configuration_version": self.configuration_version,
            "output_schema_version": self.output_schema_version,
            "manifest_version": self.manifest_version,
            "release_policy": self.release_policy,
            "counts_by_classification": dict(sorted(self.counts_by_classification.items())),
            "record_counts": dict(sorted(self.record_counts.items())),
            "currency_totals": {
                k: {tk: tv for tk, tv in sorted(v.items())}
                for k, v in sorted(self.currency_totals.items())
            },
            "artifacts": list(self.artifacts),
            "validation_summary": dict(sorted(self.validation_summary.items())),
            "review_summary": dict(sorted(self.review_summary.items())),
            "warning_count": self.warning_count,
            "provenance_refs": list(self.provenance_refs),
            "content_tree_sha256": self.content_tree_sha256,
            "generated_at": self.generated_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class Dex9DeliveryResult:
    """Result returned after verified atomic publication into `ArtifactRegistry`."""

    package_id: str
    package_version: str
    version_number: int
    manifest: Dex9PackageManifest
    manifest_key: str
    readme_key: str
    directory_key: str
    zip_key: str | None
    zip_sha256: str | None
    artifact_records: tuple[ArtifactRecord, ...]
    verification_passed: bool
    verification_checks: tuple[Dex9VerificationCheck, ...]
    reused_existing: bool = False
    warnings: tuple[str, ...] = ()
