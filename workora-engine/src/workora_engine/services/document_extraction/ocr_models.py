"""Immutable, versioned data contracts for DEX-3 OCR and hybrid extraction."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import ExecutionId, JobId, utc_now
from workora_engine.services.document_extraction.extraction_models import (
    BoundingBox,
    DocumentExtractionStatus,
    PageExtractionError,
    PageExtractionResult,
)

OCR_SCHEMA_VERSION: Final[str] = "dex3.v1"
OCR_CONFIG_VERSION: Final[str] = "dex3.cfg.v1"
_LANG_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z]{2,3}(?:_[a-zA-Z0-9]{2,12})?$")


class OcrStatus(StrEnum):
    """Per-page OCR execution outcome status."""

    OCR_COMPLETED = "OCR_COMPLETED"
    OCR_COMPLETED_WITH_WARNINGS = "OCR_COMPLETED_WITH_WARNINGS"
    OCR_LOW_QUALITY = "OCR_LOW_QUALITY"
    OCR_EMPTY = "OCR_EMPTY"
    OCR_FAILED = "OCR_FAILED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class HybridRouteDecision(StrEnum):
    """Traceable per-page routing decision combining DEX-2 and DEX-3."""

    NATIVE_TEXT_SUFFICIENT = "NATIVE_TEXT_SUFFICIENT"
    OCR_REQUIRED = "OCR_REQUIRED"
    OCR_FALLBACK = "OCR_FALLBACK"
    MIXED_CONTENT_REVIEW = "MIXED_CONTENT_REVIEW"
    BLANK_OR_EMPTY = "BLANK_OR_EMPTY"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"


@dataclass(frozen=True, slots=True)
class OcrLanguageConfig:
    """Explicit OCR language selection (never auto-downloads models)."""

    languages: tuple[str, ...]
    allow_model_download: bool = False
    mixed_language_check: bool = True

    def __post_init__(self) -> None:
        if not self.languages:
            raise ProcessingError(
                "At least one explicit OCR language code must be configured.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        for code in self.languages:
            if not _LANG_CODE_RE.fullmatch(code):
                raise ProcessingError(
                    f"Invalid OCR language code format: {code!r}",
                    code=ErrorCode.CONFIGURATION_ERROR,
                    details={"language": code},
                )
        if self.allow_model_download:
            raise ProcessingError(
                "Automatic runtime language-model download is disabled by security policy.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    @property
    def tesseract_spec(self) -> str:
        return "+".join(self.languages)

    def to_dict(self) -> dict[str, Any]:
        return {
            "languages": list(self.languages),
            "allow_model_download": self.allow_model_download,
            "mixed_language_check": self.mixed_language_check,
        }


@dataclass(frozen=True, slots=True)
class PreprocessingConfig:
    """Selective, non-destructive image preprocessing settings."""

    apply_exif_orientation: bool = True
    detect_90_orientation: bool = False
    deskew: bool = True
    deskew_max_angle_deg: float = 15.0
    deskew_min_apply_deg: float = 0.5
    grayscale: bool = True
    shadow_reduction: bool = False
    contrast_enhance: bool = False
    noise_reduction: bool = False
    binarize_mode: str = "NONE"  # "NONE", "OTSU", "ADAPTIVE"
    trim_borders: bool = False
    target_min_width_px: int = 0
    max_output_width: int = 10_000
    max_output_height: int = 10_000
    max_output_pixels: int = 40_000_000

    def __post_init__(self) -> None:
        if self.binarize_mode not in {"NONE", "OTSU", "ADAPTIVE"}:
            raise ProcessingError(
                f"Unsupported binarize_mode: {self.binarize_mode!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not 0.0 < self.deskew_max_angle_deg <= 45.0:
            raise ProcessingError(
                "deskew_max_angle_deg must be in (0, 45].",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if (
            self.target_min_width_px < 0
            or self.max_output_width <= 0
            or self.max_output_height <= 0
        ):
            raise ProcessingError(
                "Image dimension bounds must be valid non-negative/positive integers.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "apply_exif_orientation": self.apply_exif_orientation,
            "detect_90_orientation": self.detect_90_orientation,
            "deskew": self.deskew,
            "deskew_max_angle_deg": self.deskew_max_angle_deg,
            "deskew_min_apply_deg": self.deskew_min_apply_deg,
            "grayscale": self.grayscale,
            "shadow_reduction": self.shadow_reduction,
            "contrast_enhance": self.contrast_enhance,
            "noise_reduction": self.noise_reduction,
            "binarize_mode": self.binarize_mode,
            "trim_borders": self.trim_borders,
            "target_min_width_px": self.target_min_width_px,
            "max_output_width": self.max_output_width,
            "max_output_height": self.max_output_height,
            "max_output_pixels": self.max_output_pixels,
        }


@dataclass(frozen=True, slots=True)
class ImageDiagnostics:
    """Objective raster statistics for original-vs-processed comparison."""

    width: int
    height: int
    mean_brightness: float
    contrast_stddev: float
    ink_ratio: float
    sharpness_variance: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "mean_brightness": round(self.mean_brightness, 2),
            "contrast_stddev": round(self.contrast_stddev, 2),
            "ink_ratio": round(self.ink_ratio, 4),
            "sharpness_variance": round(self.sharpness_variance, 2),
        }


@dataclass(frozen=True, slots=True)
class PreprocessingMetadata:
    """Complete trace of preprocessing applied to a page image (original preserved)."""

    operations_applied: tuple[str, ...]
    original_orientation: int | None
    applied_rotation_deg: int
    detected_skew_deg: float
    applied_skew_correction_deg: float
    orientation_uncertain: bool
    original_stats: ImageDiagnostics
    processed_stats: ImageDiagnostics
    duration_ms: int
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "operations_applied": list(self.operations_applied),
            "original_orientation": self.original_orientation,
            "applied_rotation_deg": self.applied_rotation_deg,
            "detected_skew_deg": round(self.detected_skew_deg, 2),
            "applied_skew_correction_deg": round(self.applied_skew_correction_deg, 2),
            "orientation_uncertain": self.orientation_uncertain,
            "original_stats": self.original_stats.to_dict(),
            "processed_stats": self.processed_stats.to_dict(),
            "duration_ms": self.duration_ms,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class OcrChar:
    """Optional character-level OCR token when supplied by the provider."""

    text: str
    bbox: BoundingBox
    confidence: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "confidence": round(self.confidence, 2) if self.confidence is not None else None,
        }


@dataclass(frozen=True, slots=True)
class OcrWord:
    """Word-level OCR token preserving provider-reported confidence (or None)."""

    text: str
    bbox: BoundingBox
    confidence: float | None = None
    block_num: int = 0
    line_num: int = 0
    word_num: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "confidence": round(self.confidence, 2) if self.confidence is not None else None,
            "block_num": self.block_num,
            "line_num": self.line_num,
            "word_num": self.word_num,
        }


@dataclass(frozen=True, slots=True)
class OcrLine:
    """Line-level grouping of OCR words."""

    line_id: str
    text: str
    bbox: BoundingBox
    words: tuple[OcrWord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "word_count": len(self.words),
        }


@dataclass(frozen=True, slots=True)
class OcrBlock:
    """Block-level grouping of OCR lines."""

    block_id: str
    text: str
    bbox: BoundingBox
    lines: tuple[OcrLine, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_id": self.block_id,
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "line_count": len(self.lines),
        }


@dataclass(frozen=True, slots=True)
class OcrConfidenceSummary:
    """Provider-reported OCR confidence summary (never invented when unavailable)."""

    confidence_available: bool
    mean_word_confidence: float | None
    min_word_confidence: float | None
    low_confidence_word_count: int
    low_confidence_word_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "confidence_available": self.confidence_available,
            "mean_word_confidence": (
                round(self.mean_word_confidence, 2)
                if self.mean_word_confidence is not None
                else None
            ),
            "min_word_confidence": (
                round(self.min_word_confidence, 2)
                if self.min_word_confidence is not None
                else None
            ),
            "low_confidence_word_count": self.low_confidence_word_count,
            "low_confidence_word_ratio": round(self.low_confidence_word_ratio, 4),
        }


@dataclass(frozen=True, slots=True)
class OcrQualityIndicators:
    """Measurable OCR quality evidence (distinct from business correctness)."""

    char_count: int
    word_count: int
    text_density_per_1k_sq_px: float
    replacement_char_count: int
    replacement_char_ratio: float
    garbled_token_ratio: float
    unusual_char_ratio: float
    repeated_line_ratio: float
    out_of_bounds_word_count: int
    detected_scripts: tuple[str, ...]
    mixed_language_warning: bool
    evidence: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "char_count": self.char_count,
            "word_count": self.word_count,
            "text_density_per_1k_sq_px": round(self.text_density_per_1k_sq_px, 4),
            "replacement_char_count": self.replacement_char_count,
            "replacement_char_ratio": round(self.replacement_char_ratio, 4),
            "garbled_token_ratio": round(self.garbled_token_ratio, 4),
            "unusual_char_ratio": round(self.unusual_char_ratio, 4),
            "repeated_line_ratio": round(self.repeated_line_ratio, 4),
            "out_of_bounds_word_count": self.out_of_bounds_word_count,
            "detected_scripts": list(self.detected_scripts),
            "mixed_language_warning": self.mixed_language_warning,
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class OcrPageResult:
    """Complete OCR output for one page with traceability to source document."""

    document_id: str
    source_sha256: str
    page_number: int
    provider: str
    engine_version: str
    language_config: OcrLanguageConfig
    image_width_px: int
    image_height_px: int
    dpi: int | None
    extracted_text: str
    blocks: tuple[OcrBlock, ...]
    lines: tuple[OcrLine, ...]
    words: tuple[OcrWord, ...]
    chars: tuple[OcrChar, ...]
    confidence: OcrConfidenceSummary
    preprocessing: PreprocessingMetadata | None
    quality: OcrQualityIndicators
    status: OcrStatus
    duration_ms: int
    warnings: tuple[str, ...] = ()
    errors: tuple[PageExtractionError, ...] = ()
    extracted_at: datetime = field(default_factory=utc_now)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "source_sha256": self.source_sha256,
            "page_number": self.page_number,
            "provider": self.provider,
            "engine_version": self.engine_version,
            "language_config": self.language_config.to_dict(),
            "image_width_px": self.image_width_px,
            "image_height_px": self.image_height_px,
            "dpi": self.dpi,
            "extracted_text": self.extracted_text,
            "blocks": [b.to_dict() for b in self.blocks],
            "lines": [ln.to_dict() for ln in self.lines],
            "words": [w.to_dict() for w in self.words],
            "char_count_tokens": len(self.chars),
            "confidence": self.confidence.to_dict(),
            "preprocessing": self.preprocessing.to_dict() if self.preprocessing else None,
            "quality": self.quality.to_dict(),
            "status": self.status.value,
            "duration_ms": self.duration_ms,
            "warnings": list(self.warnings),
            "errors": [e.to_public_dict() for e in self.errors],
            "extracted_at": self.extracted_at.isoformat(),
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.to_public_dict()
        payload["errors"] = [e.to_dict() for e in self.errors]
        return payload


@dataclass(frozen=True, slots=True)
class OcrConfig:
    """Centralised conservative configuration for DEX-3 OCR & rendering."""

    config_version: str = OCR_CONFIG_VERSION
    language: OcrLanguageConfig = field(
        default_factory=lambda: OcrLanguageConfig(languages=("eng",))
    )
    preprocessing: PreprocessingConfig = field(default_factory=PreprocessingConfig)
    dpi: int = 300
    max_dpi: int = 400
    max_image_width: int = 10_000
    max_image_height: int = 10_000
    max_image_pixels: int = 40_000_000
    max_temp_disk_bytes: int = 200 * 1024 * 1024
    page_timeout_seconds: float = 30.0
    document_timeout_seconds: float = 180.0
    max_concurrency: int = 2
    max_retries: int = 1
    low_word_confidence_threshold: float = 60.0
    low_page_confidence_threshold: float = 70.0
    low_text_density_chars: int = 20
    enable_checkpoints: bool = True
    run_ocr_on_mixed_pages: bool = True
    preserve_temp_images: bool = False

    def __post_init__(self) -> None:
        if self.dpi <= 0 or self.dpi > self.max_dpi or self.max_dpi > 600:
            raise ProcessingError(
                "dpi must be in (0, max_dpi] and max_dpi <= 600.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_concurrency <= 0 or self.max_concurrency > 8:
            raise ProcessingError(
                "max_concurrency must be between 1 and 8 for CPU OCR.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_retries < 0 or self.max_retries > 3:
            raise ProcessingError(
                "max_retries must be between 0 and 3.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.page_timeout_seconds <= 0.0 or self.document_timeout_seconds <= 0.0:
            raise ProcessingError(
                "Timeouts must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_image_pixels <= 0 or self.max_temp_disk_bytes <= 0:
            raise ProcessingError(
                "Pixel and temp disk limits must be positive.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "config_version": self.config_version,
            "language": self.language.to_dict(),
            "preprocessing": self.preprocessing.to_dict(),
            "dpi": self.dpi,
            "max_dpi": self.max_dpi,
            "max_image_width": self.max_image_width,
            "max_image_height": self.max_image_height,
            "max_image_pixels": self.max_image_pixels,
            "max_temp_disk_bytes": self.max_temp_disk_bytes,
            "page_timeout_seconds": self.page_timeout_seconds,
            "document_timeout_seconds": self.document_timeout_seconds,
            "max_concurrency": self.max_concurrency,
            "max_retries": self.max_retries,
            "low_word_confidence_threshold": self.low_word_confidence_threshold,
            "low_page_confidence_threshold": self.low_page_confidence_threshold,
            "low_text_density_chars": self.low_text_density_chars,
            "enable_checkpoints": self.enable_checkpoints,
            "run_ocr_on_mixed_pages": self.run_ocr_on_mixed_pages,
            "preserve_temp_images": self.preserve_temp_images,
        }


@dataclass(frozen=True, slots=True)
class UnifiedPageExtractionResult:
    """Combined page contract preserving DEX-2 native & DEX-3 OCR results without duplication."""

    document_id: str
    source_sha256: str
    page_number: int
    route_decision: HybridRouteDecision
    route_reason: str
    extraction_methods_used: tuple[str, ...]
    native_result: PageExtractionResult | None
    ocr_result: OcrPageResult | None
    page_quality_status: str
    warnings: tuple[str, ...] = ()
    errors: tuple[PageExtractionError, ...] = ()

    @property
    def primary_text(self) -> str:
        """Select non-duplicated primary text (never silently discards native or OCR data)."""
        if self.route_decision is HybridRouteDecision.NATIVE_TEXT_SUFFICIENT:
            return self.native_result.extracted_text if self.native_result else ""
        if self.route_decision in {
            HybridRouteDecision.OCR_REQUIRED,
            HybridRouteDecision.OCR_FALLBACK,
        }:
            if self.ocr_result is not None and self.ocr_result.extracted_text:
                return self.ocr_result.extracted_text
            return self.native_result.extracted_text if self.native_result else ""
        if self.route_decision is HybridRouteDecision.MIXED_CONTENT_REVIEW:
            # Prefer native text as primary; OCR stays attached separately in ocr_result.
            if self.native_result is not None and self.native_result.extracted_text:
                return self.native_result.extracted_text
            return self.ocr_result.extracted_text if self.ocr_result else ""
        return ""

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "source_sha256": self.source_sha256,
            "page_number": self.page_number,
            "route_decision": self.route_decision.value,
            "route_reason": self.route_reason,
            "extraction_methods_used": list(self.extraction_methods_used),
            "page_quality_status": self.page_quality_status,
            "primary_text": self.primary_text,
            "native_result": self.native_result.to_public_dict() if self.native_result else None,
            "ocr_result": self.ocr_result.to_public_dict() if self.ocr_result else None,
            "warnings": list(self.warnings),
            "errors": [e.to_public_dict() for e in self.errors],
        }


@dataclass(frozen=True, slots=True)
class UnifiedDocumentExtractionResult:
    """Unified DEX-2 + DEX-3 extraction output (no invoice business-field mapping)."""

    schema_version: str
    document_id: str
    source_sha256: str
    source_filename: str | None
    job_id: JobId
    execution_id: ExecutionId
    config_version: str
    status: DocumentExtractionStatus
    total_pages: int
    native_only_pages: tuple[int, ...]
    ocr_processed_pages: tuple[int, ...]
    mixed_review_pages: tuple[int, ...]
    blank_pages: tuple[int, ...]
    failed_pages: tuple[int, ...]
    resumed_from_checkpoint_pages: tuple[int, ...]
    page_results: tuple[UnifiedPageExtractionResult, ...]
    warnings: tuple[str, ...]
    errors: tuple[PageExtractionError, ...]
    duration_ms: int = 0
    peak_traced_memory_bytes: int | None = None
    temp_disk_peak_bytes: int = 0
    extracted_at: datetime = field(default_factory=utc_now)

    @property
    def summary(self) -> dict[str, Any]:
        return {
            "total_pages": self.total_pages,
            "native_only_count": len(self.native_only_pages),
            "ocr_processed_count": len(self.ocr_processed_pages),
            "mixed_review_count": len(self.mixed_review_pages),
            "blank_count": len(self.blank_pages),
            "failed_count": len(self.failed_pages),
            "resumed_checkpoint_count": len(self.resumed_from_checkpoint_pages),
            "temp_disk_peak_bytes": self.temp_disk_peak_bytes,
        }

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "document_id": self.document_id,
            "source_sha256": self.source_sha256,
            "source_filename": self.source_filename,
            "job_id": self.job_id.value,
            "execution_id": self.execution_id.value,
            "config_version": self.config_version,
            "status": self.status.value,
            "total_pages": self.total_pages,
            "native_only_pages": list(self.native_only_pages),
            "ocr_processed_pages": list(self.ocr_processed_pages),
            "mixed_review_pages": list(self.mixed_review_pages),
            "blank_pages": list(self.blank_pages),
            "failed_pages": list(self.failed_pages),
            "resumed_from_checkpoint_pages": list(self.resumed_from_checkpoint_pages),
            "page_results": [p.to_public_dict() for p in self.page_results],
            "warnings": list(self.warnings),
            "errors": [e.to_public_dict() for e in self.errors],
            "summary": self.summary,
            "duration_ms": self.duration_ms,
            "peak_traced_memory_bytes": self.peak_traced_memory_bytes,
            "extracted_at": self.extracted_at.isoformat(),
        }
