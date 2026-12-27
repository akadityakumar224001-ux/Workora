"""Stable, versioned DEX-4 data contracts and DEX-5 integration handoff models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import ExecutionId, JobId, utc_now
from workora_engine.services.document_extraction.extraction_models import (
    BoundingBox,
    PageExtractionError,
)

DEX4_SCHEMA_VERSION: Final[str] = "dex4.v1"
DEX4_RULES_VERSION: Final[str] = "dex4.rules.v1"
DEX4_LAYOUT_VERSION: Final[str] = "dex4.layout.v1"


class DocumentCategory(StrEnum):
    """Supported evidence-based business document categories."""

    INVOICE = "INVOICE"
    CREDIT_NOTE = "CREDIT_NOTE"
    DEBIT_NOTE = "DEBIT_NOTE"
    RECEIPT = "RECEIPT"
    PURCHASE_ORDER = "PURCHASE_ORDER"
    DELIVERY_NOTE = "DELIVERY_NOTE"
    VENDOR_STATEMENT = "VENDOR_STATEMENT"
    OTHER_BUSINESS_DOCUMENT = "OTHER_BUSINESS_DOCUMENT"
    UNKNOWN = "UNKNOWN"


class ClassificationStatus(StrEnum):
    """Outcome status for page- or document-level classification."""

    CLASSIFIED = "CLASSIFIED"
    CLASSIFIED_WITH_WARNINGS = "CLASSIFIED_WITH_WARNINGS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    UNKNOWN = "UNKNOWN"
    FAILED = "FAILED"


class LayoutStatus(StrEnum):
    """Outcome status for page- or document-level layout analysis."""

    ANALYSED = "ANALYSED"
    ANALYSED_WITH_WARNINGS = "ANALYSED_WITH_WARNINGS"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"


class RegionType(StrEnum):
    """Semantic layout region tags produced by DEX-4 (no business-field mapping)."""

    HEADER = "HEADER"
    VENDOR_INFORMATION = "VENDOR_INFORMATION"
    BUYER_INFORMATION = "BUYER_INFORMATION"
    DOCUMENT_METADATA = "DOCUMENT_METADATA"
    DOCUMENT_REFERENCE = "DOCUMENT_REFERENCE"
    BILLING_ADDRESS = "BILLING_ADDRESS"
    SHIPPING_ADDRESS = "SHIPPING_ADDRESS"
    LINE_ITEM_TABLE = "LINE_ITEM_TABLE"
    TAX_SUMMARY = "TAX_SUMMARY"
    SUBTOTAL_SECTION = "SUBTOTAL_SECTION"
    TOTALS_SECTION = "TOTALS_SECTION"
    PAYMENT_TERMS = "PAYMENT_TERMS"
    BANK_DETAILS = "BANK_DETAILS"
    FOOTER = "FOOTER"
    PAGE_HEADER = "PAGE_HEADER"
    PAGE_NUMBER = "PAGE_NUMBER"
    STAMP = "STAMP"
    SIGNATURE = "SIGNATURE"
    OTHER = "OTHER"
    UNKNOWN_REGION = "UNKNOWN_REGION"


class BoundaryDecisionKind(StrEnum):
    """Conservative boundary decision between consecutive pages."""

    SINGLE_DOCUMENT = "SINGLE_DOCUMENT"
    SPLIT_HIGH_EVIDENCE = "SPLIT_HIGH_EVIDENCE"
    CONTINUATION = "CONTINUATION"
    BLANK_SEPARATOR = "BLANK_SEPARATOR"
    AMBIGUOUS_REVIEW_REQUIRED = "AMBIGUOUS_REVIEW_REQUIRED"


@dataclass(frozen=True, slots=True)
class ClassificationRule:
    """Configurable, versioned deterministic classification rule."""

    rule_id: str
    category: DocumentCategory
    pattern: str
    signal_type: str  # "TITLE", "HEADING", "TERMINOLOGY", "LABEL", "STRUCTURAL"
    weight: float
    is_strong: bool = False
    requires_top_band: bool = False
    case_sensitive: bool = False

    def __post_init__(self) -> None:
        if not self.rule_id.strip():
            raise ProcessingError("rule_id must be non-empty.", code=ErrorCode.CONFIGURATION_ERROR)
        if not self.pattern.strip():
            raise ProcessingError("pattern must be non-empty.", code=ErrorCode.CONFIGURATION_ERROR)
        if self.weight <= 0.0:
            raise ProcessingError("weight must be positive.", code=ErrorCode.CONFIGURATION_ERROR)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category.value,
            "pattern": self.pattern,
            "signal_type": self.signal_type,
            "weight": self.weight,
            "is_strong": self.is_strong,
            "requires_top_band": self.requires_top_band,
            "case_sensitive": self.case_sensitive,
        }


@dataclass(frozen=True, slots=True)
class ClassificationEvidence:
    """Explainable evidence record supporting a classification decision."""

    rule_id: str
    category: DocumentCategory
    signal_type: str
    matched_term: str
    weight: float
    page_number: int
    bbox: BoundingBox | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category.value,
            "signal_type": self.signal_type,
            "matched_term": self.matched_term,
            "weight": round(self.weight, 2),
            "page_number": self.page_number,
            "bbox": self.bbox.to_dict() if self.bbox is not None else None,
        }


@dataclass(frozen=True, slots=True)
class ClassificationResult:
    """Document- or page-level classification result (`confidence=None` for rule signals)."""

    document_type: DocumentCategory
    status: ClassificationStatus
    classifier_name: str
    classifier_version: str
    rules_version: str
    evidence: tuple[ClassificationEvidence, ...]
    category_scores: dict[str, float]
    confidence: float | None = None
    conflicting_categories: tuple[str, ...] = ()
    ml_enabled: bool = False
    review_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_type": self.document_type.value,
            "status": self.status.value,
            "classifier_name": self.classifier_name,
            "classifier_version": self.classifier_version,
            "rules_version": self.rules_version,
            "evidence": [e.to_dict() for e in self.evidence],
            "category_scores": {k: round(v, 2) for k, v in sorted(self.category_scores.items())},
            "confidence": round(self.confidence, 4) if self.confidence is not None else None,
            "conflicting_categories": list(self.conflicting_categories),
            "ml_enabled": self.ml_enabled,
            "review_reasons": list(self.review_reasons),
        }


@dataclass(frozen=True, slots=True)
class LayoutElement:
    """Atomic text block/line preserved with original coordinates and provenance."""

    element_id: str
    page_number: int
    text: str
    bbox: BoundingBox
    provenance: str  # "NATIVE_PDF_TEXT", "LOCAL_OCR", "MIXED"
    source_block_id: str
    reading_order_index: int
    rotation_deg: float = 0.0
    has_overlap: bool = False
    font_size: float | None = None
    is_bold: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "element_id": self.element_id,
            "page_number": self.page_number,
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "provenance": self.provenance,
            "source_block_id": self.source_block_id,
            "reading_order_index": self.reading_order_index,
            "rotation_deg": round(self.rotation_deg, 2),
            "has_overlap": self.has_overlap,
            "font_size": round(self.font_size, 2) if self.font_size is not None else None,
            "is_bold": self.is_bold,
        }


@dataclass(frozen=True, slots=True)
class LayoutRegion:
    """Identified semantic region grouping layout elements on a page."""

    region_id: str
    page_number: int
    region_type: RegionType
    bbox: BoundingBox
    element_ids: tuple[str, ...]
    text: str
    provenance: str
    evidence: tuple[str, ...] = ()
    uncertain: bool = False
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "region_id": self.region_id,
            "page_number": self.page_number,
            "region_type": self.region_type.value,
            "bbox": self.bbox.to_dict(),
            "element_ids": list(self.element_ids),
            "text": self.text,
            "provenance": self.provenance,
            "evidence": list(self.evidence),
            "uncertain": self.uncertain,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class StructuredTableCell:
    """Table cell preserving source text, coordinates, spans, and provenance."""

    cell_id: str
    row_index: int
    col_index: int
    row_span: int
    col_span: int
    text: str
    bbox: BoundingBox
    page_number: int
    is_header: bool
    provenance: str
    merged: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "cell_id": self.cell_id,
            "row_index": self.row_index,
            "col_index": self.col_index,
            "row_span": self.row_span,
            "col_span": self.col_span,
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "page_number": self.page_number,
            "is_header": self.is_header,
            "provenance": self.provenance,
            "merged": self.merged,
        }


@dataclass(frozen=True, slots=True)
class StructuredTableRow:
    """Table row preserving malformed rows explicitly (never silently discarded)."""

    row_index: int
    page_number: int
    is_header: bool
    is_malformed: bool
    cells: tuple[StructuredTableCell, ...]
    bbox: BoundingBox
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_index": self.row_index,
            "page_number": self.page_number,
            "is_header": self.is_header,
            "is_malformed": self.is_malformed,
            "bbox": self.bbox.to_dict(),
            "warnings": list(self.warnings),
            "cells": [c.to_dict() for c in self.cells],
        }


@dataclass(frozen=True, slots=True)
class StructuredTable:
    """Enriched table structure model (no invoice column mapping or math in DEX-4)."""

    table_id: str
    page_number: int
    bbox: BoundingBox
    col_count: int
    header_rows: tuple[StructuredTableRow, ...]
    data_rows: tuple[StructuredTableRow, ...]
    malformed_row_count: int
    has_ruling_lines: bool
    is_continuation: bool
    continued_from_table_id: str | None
    continued_from_page: int | None
    repeated_header: bool
    provenance: str
    uncertain: bool
    column_alignment_ratio: float
    warnings: tuple[str, ...] = ()

    @property
    def row_count(self) -> int:
        return len(self.header_rows) + len(self.data_rows)

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_id": self.table_id,
            "page_number": self.page_number,
            "bbox": self.bbox.to_dict(),
            "col_count": self.col_count,
            "row_count": self.row_count,
            "header_rows": [r.to_dict() for r in self.header_rows],
            "data_rows": [r.to_dict() for r in self.data_rows],
            "malformed_row_count": self.malformed_row_count,
            "has_ruling_lines": self.has_ruling_lines,
            "is_continuation": self.is_continuation,
            "continued_from_table_id": self.continued_from_table_id,
            "continued_from_page": self.continued_from_page,
            "repeated_header": self.repeated_header,
            "provenance": self.provenance,
            "uncertain": self.uncertain,
            "column_alignment_ratio": round(self.column_alignment_ratio, 4),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class PageLayoutResult:
    """Complete per-page classification, layout, and table output for DEX-5."""

    source_document_id: str
    source_sha256: str
    page_number: int
    width_pt: float
    height_pt: float
    rotation_deg: int
    provenance: str
    elements: tuple[LayoutElement, ...]
    regions: tuple[LayoutRegion, ...]
    tables: tuple[StructuredTable, ...]
    repeated_headers: tuple[str, ...]
    repeated_footers: tuple[str, ...]
    detected_page_number_label: str | None
    classification: ClassificationResult
    layout_status: LayoutStatus
    reading_order_mode: str
    warnings: tuple[str, ...] = ()
    errors: tuple[PageExtractionError, ...] = ()

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "source_document_id": self.source_document_id,
            "source_sha256": self.source_sha256,
            "page_number": self.page_number,
            "width_pt": round(self.width_pt, 2),
            "height_pt": round(self.height_pt, 2),
            "rotation_deg": self.rotation_deg,
            "provenance": self.provenance,
            "elements": [e.to_dict() for e in self.elements],
            "regions": [r.to_dict() for r in self.regions],
            "tables": [t.to_dict() for t in self.tables],
            "repeated_headers": list(self.repeated_headers),
            "repeated_footers": list(self.repeated_footers),
            "detected_page_number_label": self.detected_page_number_label,
            "classification": self.classification.to_dict(),
            "layout_status": self.layout_status.value,
            "reading_order_mode": self.reading_order_mode,
            "warnings": list(self.warnings),
            "errors": [e.to_public_dict() for e in self.errors],
        }


@dataclass(frozen=True, slots=True)
class DocumentBoundary:
    """Boundary assessment between consecutive pages in a source submission."""

    boundary_id: str
    before_page: int
    after_page: int
    decision: BoundaryDecisionKind
    evidence: tuple[str, ...]
    alternative_candidates: tuple[str, ...] = ()
    review_required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "boundary_id": self.boundary_id,
            "before_page": self.before_page,
            "after_page": self.after_page,
            "decision": self.decision.value,
            "evidence": list(self.evidence),
            "alternative_candidates": list(self.alternative_candidates),
            "review_required": self.review_required,
        }


@dataclass(frozen=True, slots=True)
class DerivedDocument:
    """Logical business document segmented from a source file with full lineage."""

    derived_document_id: str
    source_file_id: str
    source_document_id: str
    source_sha256: str
    page_numbers: tuple[int, ...]
    classification: ClassificationResult
    layout_status: LayoutStatus
    tables: tuple[StructuredTable, ...]
    table_continuations: tuple[tuple[str, str], ...]
    is_attachment_candidate: bool
    review_required: bool
    lineage_reason: str
    warnings: tuple[str, ...] = ()
    errors: tuple[PageExtractionError, ...] = ()

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "derived_document_id": self.derived_document_id,
            "source_file_id": self.source_file_id,
            "source_document_id": self.source_document_id,
            "source_sha256": self.source_sha256,
            "page_numbers": list(self.page_numbers),
            "classification": self.classification.to_dict(),
            "layout_status": self.layout_status.value,
            "tables": [t.to_dict() for t in self.tables],
            "table_continuations": [list(pair) for pair in self.table_continuations],
            "is_attachment_candidate": self.is_attachment_candidate,
            "review_required": self.review_required,
            "lineage_reason": self.lineage_reason,
            "warnings": list(self.warnings),
            "errors": [e.to_public_dict() for e in self.errors],
        }


@dataclass(frozen=True, slots=True)
class Dex4Config:
    """Centralised configuration for DEX-4 classification, layout, tables, and segmentation."""

    rules_version: str = DEX4_RULES_VERSION
    layout_version: str = DEX4_LAYOUT_VERSION
    min_classification_score: float = 3.0
    min_strong_signals: int = 1
    conflict_margin: float = 1.5
    enable_ml_classifier: bool = False
    max_pages: int = 200
    max_elements_per_page: int = 5_000
    max_tables_per_page: int = 20
    max_concurrency: int = 4
    header_band_ratio: float = 0.14
    footer_band_ratio: float = 0.12
    row_y_tolerance_pt: float = 5.0
    col_gap_min_pt: float = 12.0
    custom_rules: tuple[ClassificationRule, ...] = ()

    def __post_init__(self) -> None:
        if self.min_classification_score <= 0.0:
            raise ProcessingError(
                "min_classification_score must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.min_strong_signals < 1:
            raise ProcessingError(
                "min_strong_signals must be >= 1.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.conflict_margin < 0.0:
            raise ProcessingError(
                "conflict_margin must be non-negative.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_pages <= 0 or self.max_elements_per_page <= 0 or self.max_tables_per_page <= 0:
            raise ProcessingError(
                "Page, element, and table caps must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_concurrency <= 0 or self.max_concurrency > 16:
            raise ProcessingError(
                "max_concurrency must be between 1 and 16.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "rules_version": self.rules_version,
            "layout_version": self.layout_version,
            "min_classification_score": self.min_classification_score,
            "min_strong_signals": self.min_strong_signals,
            "conflict_margin": self.conflict_margin,
            "enable_ml_classifier": self.enable_ml_classifier,
            "max_pages": self.max_pages,
            "max_elements_per_page": self.max_elements_per_page,
            "max_tables_per_page": self.max_tables_per_page,
            "max_concurrency": self.max_concurrency,
            "header_band_ratio": self.header_band_ratio,
            "footer_band_ratio": self.footer_band_ratio,
            "row_y_tolerance_pt": self.row_y_tolerance_pt,
            "col_gap_min_pt": self.col_gap_min_pt,
            "custom_rules": [r.to_dict() for r in self.custom_rules],
        }


@dataclass(frozen=True, slots=True)
class SourceDocumentAnalysis:
    """Stable, versioned top-level DEX-4 output consumed directly by DEX-5."""

    schema_version: str
    rules_version: str
    layout_version: str
    source_file_id: str
    source_document_id: str
    source_sha256: str
    source_filename: str | None
    job_id: JobId
    execution_id: ExecutionId
    total_pages: int
    pages: tuple[PageLayoutResult, ...]
    boundaries: tuple[DocumentBoundary, ...]
    derived_documents: tuple[DerivedDocument, ...]
    is_mixed_bundle: bool
    overall_classification_status: ClassificationStatus
    overall_layout_status: LayoutStatus
    warnings: tuple[str, ...] = ()
    errors: tuple[PageExtractionError, ...] = ()
    duration_ms: int = 0
    peak_traced_memory_bytes: int | None = None
    analysed_at: datetime = field(default_factory=utc_now)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "rules_version": self.rules_version,
            "layout_version": self.layout_version,
            "source_file_id": self.source_file_id,
            "source_document_id": self.source_document_id,
            "source_sha256": self.source_sha256,
            "source_filename": self.source_filename,
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "total_pages": self.total_pages,
            "is_mixed_bundle": self.is_mixed_bundle,
            "overall_classification_status": self.overall_classification_status.value,
            "overall_layout_status": self.overall_layout_status.value,
            "pages": [p.to_public_dict() for p in self.pages],
            "boundaries": [b.to_dict() for b in self.boundaries],
            "derived_documents": [d.to_public_dict() for d in self.derived_documents],
            "warnings": list(self.warnings),
            "errors": [e.to_public_dict() for e in self.errors],
            "duration_ms": self.duration_ms,
            "peak_traced_memory_bytes": self.peak_traced_memory_bytes,
            "analysed_at": self.analysed_at.isoformat(),
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.to_public_dict()
        payload["errors"] = [e.to_dict() for e in self.errors]
        return payload
