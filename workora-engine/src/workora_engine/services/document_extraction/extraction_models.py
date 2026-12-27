"""Immutable, versioned data contracts for DEX-2 native PDF text extraction."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import ExecutionId, JobId, utc_now

EXTRACTION_SCHEMA_VERSION: Final[str] = "dex2.v1"
EXTRACTION_CONFIG_VERSION: Final[str] = "dex2.cfg.v1"


class PageExtractionStatus(StrEnum):
    """Per-page extraction outcome status."""

    EXTRACTED = "EXTRACTED"
    EXTRACTED_WITH_WARNINGS = "EXTRACTED_WITH_WARNINGS"
    NO_NATIVE_TEXT = "NO_NATIVE_TEXT"
    PARTIAL_EXTRACTION = "PARTIAL_EXTRACTION"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class DocumentExtractionStatus(StrEnum):
    """Document-level extraction outcome status."""

    EXTRACTED = "EXTRACTED"
    EXTRACTED_WITH_WARNINGS = "EXTRACTED_WITH_WARNINGS"
    NO_NATIVE_TEXT = "NO_NATIVE_TEXT"
    PARTIAL_EXTRACTION = "PARTIAL_EXTRACTION"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class PageProcessingRecommendation(StrEnum):
    """Routing recommendation consumed by DEX-3 (no OCR executed in DEX-2)."""

    NATIVE_TEXT_SUFFICIENT = "NATIVE_TEXT_SUFFICIENT"
    OCR_CANDIDATE = "OCR_CANDIDATE"
    MIXED_CONTENT_REVIEW = "MIXED_CONTENT_REVIEW"
    BLANK_OR_EMPTY = "BLANK_OR_EMPTY"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"


class TableCandidateKind(StrEnum):
    """Honest structural classification for table candidates (no business field mapping)."""

    EXTRACTED_TABLE = "EXTRACTED_TABLE"
    POSSIBLE_TABLE = "POSSIBLE_TABLE"
    TABLE_LIKE_TEXT = "TABLE_LIKE_TEXT"
    UNSTRUCTURED = "UNSTRUCTURED"


class ExtractionMethod(StrEnum):
    """Method used to produce a page's text content."""

    NATIVE_PDF_TEXT = "NATIVE_PDF_TEXT"
    NONE = "NONE"


@dataclass(frozen=True, slots=True)
class BoundingBox:
    """Axis-aligned bounding box in page points (origin: top-left)."""

    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def width(self) -> float:
        return max(0.0, self.x1 - self.x0)

    @property
    def height(self) -> float:
        return max(0.0, self.y1 - self.y0)

    @property
    def area(self) -> float:
        return self.width * self.height

    def to_dict(self) -> dict[str, float]:
        return {
            "x0": round(self.x0, 2),
            "y0": round(self.y0, 2),
            "x1": round(self.x1, 2),
            "y1": round(self.y1, 2),
        }


@dataclass(frozen=True, slots=True)
class FontInfo:
    """Font and encoding metadata captured for extracted text."""

    font_name: str | None = None
    font_size: float | None = None
    is_bold: bool = False
    is_italic: bool = False
    encoding: str | None = None
    has_to_unicode: bool = False
    is_cid: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "font_name": self.font_name,
            "font_size": round(self.font_size, 2) if self.font_size is not None else None,
            "is_bold": self.is_bold,
            "is_italic": self.is_italic,
            "encoding": self.encoding,
            "has_to_unicode": self.has_to_unicode,
            "is_cid": self.is_cid,
        }


@dataclass(frozen=True, slots=True)
class WordToken:
    """Single word token with position, font metadata, and original stream order."""

    text: str
    bbox: BoundingBox
    font: FontInfo
    rotation_deg: float = 0.0
    source_order_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "font": self.font.to_dict(),
            "rotation_deg": round(self.rotation_deg, 2),
            "source_order_index": self.source_order_index,
        }


@dataclass(frozen=True, slots=True)
class TextBlock:
    """Grouped text line/block preserving both source order and reading order."""

    block_id: str
    text: str
    bbox: BoundingBox
    words: tuple[WordToken, ...]
    font: FontInfo
    rotation_deg: float = 0.0
    source_order_index: int = 0
    reading_order_index: int = 0
    region: str = "BODY"
    has_overlap: bool = False
    unusual_spacing: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_id": self.block_id,
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "font": self.font.to_dict(),
            "rotation_deg": round(self.rotation_deg, 2),
            "source_order_index": self.source_order_index,
            "reading_order_index": self.reading_order_index,
            "region": self.region,
            "has_overlap": self.has_overlap,
            "unusual_spacing": self.unusual_spacing,
            "word_count": len(self.words),
        }


@dataclass(frozen=True, slots=True)
class ImageRegion:
    """Embedded image XObject footprint observed on a PDF page."""

    bbox: BoundingBox
    width_pt: float
    height_pt: float
    area_ratio: float
    object_name: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "bbox": self.bbox.to_dict(),
            "width_pt": round(self.width_pt, 2),
            "height_pt": round(self.height_pt, 2),
            "area_ratio": round(self.area_ratio, 4),
            "object_name": self.object_name,
        }


@dataclass(frozen=True, slots=True)
class RulingLine:
    """Horizontal or vertical ruling line segment drawn on a PDF page."""

    x0: float
    y0: float
    x1: float
    y1: float
    orientation: str  # "H" or "V"


@dataclass(frozen=True, slots=True)
class TableCell:
    """Single cell inside a detected table candidate."""

    row_index: int
    col_index: int
    text: str
    bbox: BoundingBox
    word_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_index": self.row_index,
            "col_index": self.col_index,
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "word_count": self.word_count,
        }


@dataclass(frozen=True, slots=True)
class TableCandidate:
    """Structural table candidate (never mapped to invoice business fields in DEX-2)."""

    table_id: str
    page_number: int
    kind: TableCandidateKind
    bbox: BoundingBox
    row_count: int
    col_count: int
    rows: tuple[tuple[TableCell, ...], ...]
    column_alignment_ratio: float
    has_ruling_lines: bool
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_id": self.table_id,
            "page_number": self.page_number,
            "kind": self.kind.value,
            "bbox": self.bbox.to_dict(),
            "row_count": self.row_count,
            "col_count": self.col_count,
            "column_alignment_ratio": round(self.column_alignment_ratio, 4),
            "has_ruling_lines": self.has_ruling_lines,
            "warnings": list(self.warnings),
            "rows": [[cell.to_dict() for cell in row] for row in self.rows],
        }


@dataclass(frozen=True, slots=True)
class PageQualityIndicators:
    """Deterministic page-level extraction evidence (no invented confidence percentages)."""

    char_count: int
    word_count: int
    text_block_count: int
    image_count: int
    image_area_ratio: float
    text_density_per_1k_sq_pt: float
    replacement_char_count: int
    replacement_char_ratio: float
    control_char_ratio: float
    printable_ratio: float
    repeated_block_ratio: float
    overlap_count: int
    rotated_block_count: int
    unusual_font_encoding: bool
    reading_order_ambiguous: bool
    evidence: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "char_count": self.char_count,
            "word_count": self.word_count,
            "text_block_count": self.text_block_count,
            "image_count": self.image_count,
            "image_area_ratio": round(self.image_area_ratio, 4),
            "text_density_per_1k_sq_pt": round(self.text_density_per_1k_sq_pt, 4),
            "replacement_char_count": self.replacement_char_count,
            "replacement_char_ratio": round(self.replacement_char_ratio, 4),
            "control_char_ratio": round(self.control_char_ratio, 4),
            "printable_ratio": round(self.printable_ratio, 4),
            "repeated_block_ratio": round(self.repeated_block_ratio, 4),
            "overlap_count": self.overlap_count,
            "rotated_block_count": self.rotated_block_count,
            "unusual_font_encoding": self.unusual_font_encoding,
            "reading_order_ambiguous": self.reading_order_ambiguous,
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class PageExtractionError:
    """Structured error recorded on a single page without destroying sibling pages."""

    code: ErrorCode
    message: str
    diagnostic: str
    retryable: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "retryable": self.retryable,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.to_public_dict()
        payload["diagnostic"] = self.diagnostic
        return payload


@dataclass(frozen=True, slots=True)
class PageExtractionResult:
    """Independent extraction result for one PDF page (1-indexed)."""

    document_id: str
    source_sha256: str
    source_filename: str | None
    page_number: int
    width_pt: float
    height_pt: float
    rotation_deg: int
    coord_origin: str
    extracted_text: str
    text_blocks: tuple[TextBlock, ...]
    words: tuple[WordToken, ...]
    image_regions: tuple[ImageRegion, ...]
    table_candidates: tuple[TableCandidate, ...]
    quality: PageQualityIndicators
    status: PageExtractionStatus
    recommendation: PageProcessingRecommendation
    extraction_method: ExtractionMethod
    reading_order_mode: str
    warnings: tuple[str, ...] = ()
    errors: tuple[PageExtractionError, ...] = ()
    extracted_at: datetime = field(default_factory=utc_now)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "source_sha256": self.source_sha256,
            "source_filename": self.source_filename,
            "page_number": self.page_number,
            "width_pt": round(self.width_pt, 2),
            "height_pt": round(self.height_pt, 2),
            "rotation_deg": self.rotation_deg,
            "coord_origin": self.coord_origin,
            "extracted_text": self.extracted_text,
            "text_blocks": [block.to_dict() for block in self.text_blocks],
            "words": [word.to_dict() for word in self.words],
            "image_regions": [img.to_dict() for img in self.image_regions],
            "table_candidates": [tbl.to_dict() for tbl in self.table_candidates],
            "quality": self.quality.to_dict(),
            "status": self.status.value,
            "recommendation": self.recommendation.value,
            "extraction_method": self.extraction_method.value,
            "reading_order_mode": self.reading_order_mode,
            "warnings": list(self.warnings),
            "errors": [err.to_public_dict() for err in self.errors],
            "extracted_at": self.extracted_at.isoformat(),
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.to_public_dict()
        payload["errors"] = [err.to_dict() for err in self.errors]
        return payload


def _require_pos_int(value: int, name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ProcessingError(
            f"{name} must be a positive integer.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": name},
        )


def _require_pos_float(value: float, name: str) -> None:
    if isinstance(value, bool) or value <= 0.0:
        raise ProcessingError(
            f"{name} must be a positive number.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": name},
        )


@dataclass(frozen=True, slots=True)
class PdfExtractionConfig:
    """Centralised resource limits and thresholds for DEX-2 native PDF extraction."""

    config_version: str = EXTRACTION_CONFIG_VERSION
    max_file_size_bytes: int = 25 * 1024 * 1024
    max_pdf_pages: int = 100
    max_decompressed_stream_bytes: int = 16 * 1024 * 1024
    max_total_decompressed_bytes: int = 64 * 1024 * 1024
    max_form_recursion_depth: int = 4
    max_blocks_per_page: int = 5_000
    max_total_chars: int = 5_000_000
    page_timeout_seconds: float = 10.0
    document_timeout_seconds: float = 60.0
    low_text_density_chars: int = 25
    mixed_image_area_ratio: float = 0.15
    max_replacement_char_ratio: float = 0.05
    repeated_block_threshold: float = 0.50
    header_band_ratio: float = 0.10
    footer_band_ratio: float = 0.10
    row_y_tolerance_pt: float = 4.0
    col_gap_min_pt: float = 12.0
    table_min_rows: int = 2
    table_min_cols: int = 2
    max_table_candidates_per_page: int = 20
    enable_page_checkpoints: bool = True

    def __post_init__(self) -> None:
        for fname, val in (
            ("max_file_size_bytes", self.max_file_size_bytes),
            ("max_pdf_pages", self.max_pdf_pages),
            ("max_decompressed_stream_bytes", self.max_decompressed_stream_bytes),
            ("max_total_decompressed_bytes", self.max_total_decompressed_bytes),
            ("max_form_recursion_depth", self.max_form_recursion_depth),
            ("max_blocks_per_page", self.max_blocks_per_page),
            ("max_total_chars", self.max_total_chars),
            ("low_text_density_chars", self.low_text_density_chars),
            ("table_min_rows", self.table_min_rows),
            ("table_min_cols", self.table_min_cols),
            ("max_table_candidates_per_page", self.max_table_candidates_per_page),
        ):
            _require_pos_int(val, fname)
        for fname, fval in (
            ("page_timeout_seconds", self.page_timeout_seconds),
            ("document_timeout_seconds", self.document_timeout_seconds),
            ("row_y_tolerance_pt", self.row_y_tolerance_pt),
            ("col_gap_min_pt", self.col_gap_min_pt),
        ):
            _require_pos_float(fval, fname)
        if not 0.0 < self.mixed_image_area_ratio <= 1.0:
            raise ProcessingError(
                "mixed_image_area_ratio must be in (0, 1].",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not 0.0 < self.max_replacement_char_ratio <= 1.0:
            raise ProcessingError(
                "max_replacement_char_ratio must be in (0, 1].",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not 0.0 < self.repeated_block_threshold <= 1.0:
            raise ProcessingError(
                "repeated_block_threshold must be in (0, 1].",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_total_decompressed_bytes < self.max_decompressed_stream_bytes:
            raise ProcessingError(
                "max_total_decompressed_bytes must be >= max_decompressed_stream_bytes.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "config_version": self.config_version,
            "max_file_size_bytes": self.max_file_size_bytes,
            "max_pdf_pages": self.max_pdf_pages,
            "max_decompressed_stream_bytes": self.max_decompressed_stream_bytes,
            "max_total_decompressed_bytes": self.max_total_decompressed_bytes,
            "max_form_recursion_depth": self.max_form_recursion_depth,
            "max_blocks_per_page": self.max_blocks_per_page,
            "max_total_chars": self.max_total_chars,
            "page_timeout_seconds": self.page_timeout_seconds,
            "document_timeout_seconds": self.document_timeout_seconds,
            "low_text_density_chars": self.low_text_density_chars,
            "mixed_image_area_ratio": self.mixed_image_area_ratio,
            "max_replacement_char_ratio": self.max_replacement_char_ratio,
            "repeated_block_threshold": self.repeated_block_threshold,
            "header_band_ratio": self.header_band_ratio,
            "footer_band_ratio": self.footer_band_ratio,
            "row_y_tolerance_pt": self.row_y_tolerance_pt,
            "col_gap_min_pt": self.col_gap_min_pt,
            "table_min_rows": self.table_min_rows,
            "table_min_cols": self.table_min_cols,
            "max_table_candidates_per_page": self.max_table_candidates_per_page,
            "enable_page_checkpoints": self.enable_page_checkpoints,
        }


@dataclass(frozen=True, slots=True)
class OcrPageHandoff:
    """Clean DEX-3 handoff record for pages requiring OCR or mixed-content review."""

    document_id: str
    source_sha256: str
    page_number: int
    recommendation: PageProcessingRecommendation
    width_pt: float
    height_pt: float
    rotation_deg: int
    existing_native_text_char_count: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "source_sha256": self.source_sha256,
            "page_number": self.page_number,
            "recommendation": self.recommendation.value,
            "width_pt": round(self.width_pt, 2),
            "height_pt": round(self.height_pt, 2),
            "rotation_deg": self.rotation_deg,
            "existing_native_text_char_count": self.existing_native_text_char_count,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class PdfDocumentExtractionResult:
    """Deterministic, versioned DEX-2 extraction result for one digital/mixed PDF."""

    schema_version: str
    document_id: str
    source_sha256: str
    source_filename: str | None
    job_id: JobId
    execution_id: ExecutionId | None
    extraction_library: str
    extraction_library_version: str
    config_version: str
    status: DocumentExtractionStatus
    total_pages: int
    extracted_pages_count: int
    ocr_candidate_pages: tuple[int, ...]
    mixed_review_pages: tuple[int, ...]
    blank_pages: tuple[int, ...]
    failed_pages: tuple[int, ...]
    review_required_pages: tuple[int, ...]
    page_results: tuple[PageExtractionResult, ...]
    warnings: tuple[str, ...]
    errors: tuple[PageExtractionError, ...]
    resumed_from_checkpoint_pages: tuple[int, ...] = ()
    duration_ms: int = 0
    peak_traced_memory_bytes: int | None = None
    extracted_at: datetime = field(default_factory=utc_now)

    @property
    def summary(self) -> dict[str, Any]:
        total_chars = sum(p.quality.char_count for p in self.page_results)
        total_words = sum(p.quality.word_count for p in self.page_results)
        total_tables = sum(len(p.table_candidates) for p in self.page_results)
        return {
            "total_pages": self.total_pages,
            "extracted_pages_count": self.extracted_pages_count,
            "ocr_candidate_count": len(self.ocr_candidate_pages),
            "mixed_review_count": len(self.mixed_review_pages),
            "blank_pages_count": len(self.blank_pages),
            "failed_pages_count": len(self.failed_pages),
            "review_required_count": len(self.review_required_pages),
            "resumed_checkpoint_pages_count": len(self.resumed_from_checkpoint_pages),
            "total_chars": total_chars,
            "total_words": total_words,
            "total_table_candidates": total_tables,
        }

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "document_id": self.document_id,
            "source_sha256": self.source_sha256,
            "source_filename": self.source_filename,
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value if self.execution_id is not None else None,
            "extraction_library": self.extraction_library,
            "extraction_library_version": self.extraction_library_version,
            "config_version": self.config_version,
            "status": self.status.value,
            "total_pages": self.total_pages,
            "extracted_pages_count": self.extracted_pages_count,
            "ocr_candidate_pages": list(self.ocr_candidate_pages),
            "mixed_review_pages": list(self.mixed_review_pages),
            "blank_pages": list(self.blank_pages),
            "failed_pages": list(self.failed_pages),
            "review_required_pages": list(self.review_required_pages),
            "resumed_from_checkpoint_pages": list(self.resumed_from_checkpoint_pages),
            "page_results": [p.to_public_dict() for p in self.page_results],
            "warnings": list(self.warnings),
            "errors": [e.to_public_dict() for e in self.errors],
            "summary": self.summary,
            "duration_ms": self.duration_ms,
            "peak_traced_memory_bytes": self.peak_traced_memory_bytes,
            "extracted_at": self.extracted_at.isoformat(),
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.to_public_dict()
        payload["page_results"] = [p.to_dict() for p in self.page_results]
        payload["errors"] = [e.to_dict() for e in self.errors]
        return payload
