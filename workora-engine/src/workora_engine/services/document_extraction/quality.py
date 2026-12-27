"""Deterministic page-level extraction quality assessment and DEX-3 routing (DEX-2)."""

from __future__ import annotations

from collections import Counter

from workora_engine.services.document_extraction.extraction_interfaces import RawPageData
from workora_engine.services.document_extraction.extraction_models import (
    PageExtractionStatus,
    PageProcessingRecommendation,
    PageQualityIndicators,
    PdfExtractionConfig,
    TableCandidate,
)
from workora_engine.services.document_extraction.layout import LayoutAnalysisResult


def assess_page_quality(
    raw: RawPageData,
    layout: LayoutAnalysisResult,
    tables: tuple[TableCandidate, ...],
    config: PdfExtractionConfig,
) -> tuple[
    PageQualityIndicators,
    PageExtractionStatus,
    PageProcessingRecommendation,
    tuple[str, ...],
]:
    """Compute evidence-based quality indicators and DEX-3 OCR recommendation."""
    text = layout.ordered_text
    non_ws_chars = [ch for ch in text if not ch.isspace()]
    char_count = len(non_ws_chars)
    word_count = len(raw.words)
    block_count = len(layout.blocks)
    image_count = len(raw.image_regions)
    image_area_ratio = min(1.0, sum(img.area_ratio for img in raw.image_regions))
    page_area_k = max(0.001, (raw.width_pt * raw.height_pt) / 1000.0)
    text_density = char_count / page_area_k

    repl_count = text.count("\ufffd")
    repl_ratio = (repl_count / char_count) if char_count > 0 else 0.0
    ctrl_count = sum(
        1 for ch in text if ord(ch) < 32 and ch not in {"\n", "\r", "\t"}
    )
    ctrl_ratio = (ctrl_count / char_count) if char_count > 0 else 0.0
    printable_count = sum(1 for ch in non_ws_chars if ch.isprintable() and ch != "\ufffd")
    printable_ratio = (printable_count / char_count) if char_count > 0 else 1.0

    repeated_ratio = 0.0
    if block_count >= 2:
        norm_texts = [b.text.strip().casefold() for b in layout.blocks if len(b.text.strip()) >= 3]
        if norm_texts:
            counts = Counter(norm_texts)
            repeated_instances = sum(cnt - 1 for cnt in counts.values() if cnt >= 2)
            repeated_ratio = repeated_instances / len(norm_texts)

    evidence: list[str] = []
    warnings: list[str] = [*raw.warnings, *layout.warnings]
    for tbl in tables:
        warnings.extend(tbl.warnings)

    indicators = PageQualityIndicators(
        char_count=char_count,
        word_count=word_count,
        text_block_count=block_count,
        image_count=image_count,
        image_area_ratio=image_area_ratio,
        text_density_per_1k_sq_pt=text_density,
        replacement_char_count=repl_count,
        replacement_char_ratio=repl_ratio,
        control_char_ratio=ctrl_ratio,
        printable_ratio=printable_ratio,
        repeated_block_ratio=repeated_ratio,
        overlap_count=layout.overlap_count,
        rotated_block_count=layout.rotated_block_count,
        unusual_font_encoding=raw.unusual_font_encoding,
        reading_order_ambiguous=layout.reading_order_ambiguous,
        evidence=(),
    )

    if raw.error is not None:
        evidence.append(f"Parser error on page {raw.page_number}: {raw.error.code.value}.")
        return (
            _with_evidence(indicators, evidence),
            PageExtractionStatus.EXTRACTION_FAILED,
            PageProcessingRecommendation.EXTRACTION_FAILED,
            tuple(dict.fromkeys(warnings)),
        )

    if char_count == 0:
        if image_count > 0:
            evidence.append(
                f"Page has {image_count} embedded image(s) (area_ratio={image_area_ratio:.2f}) "
                "and zero native text."
            )
            return (
                _with_evidence(indicators, evidence),
                PageExtractionStatus.NO_NATIVE_TEXT,
                PageProcessingRecommendation.OCR_CANDIDATE,
                tuple(dict.fromkeys(warnings)),
            )
        evidence.append("Page contains neither native text nor embedded images.")
        return (
            _with_evidence(indicators, evidence),
            PageExtractionStatus.NO_NATIVE_TEXT,
            PageProcessingRecommendation.BLANK_OR_EMPTY,
            tuple(dict.fromkeys(warnings)),
        )

    if repl_ratio >= config.max_replacement_char_ratio or (
        raw.unusual_font_encoding and printable_ratio < 0.85
    ):
        evidence.append(
            f"Replacement characters={repl_count} ({repl_ratio:.2%}), "
            f"printable_ratio={printable_ratio:.2%}, unusual_font_encoding="
            f"{raw.unusual_font_encoding}."
        )
        warnings.append("Unusual font encoding or replacement characters degraded native text.")
        return (
            _with_evidence(indicators, evidence),
            PageExtractionStatus.REVIEW_REQUIRED,
            PageProcessingRecommendation.OCR_CANDIDATE,
            tuple(dict.fromkeys(warnings)),
        )

    if image_count > 0 and (
        image_area_ratio >= config.mixed_image_area_ratio
        or char_count < config.low_text_density_chars
    ):
        evidence.append(
            f"Mixed content: {char_count} native chars alongside {image_count} image(s) "
            f"(area_ratio={image_area_ratio:.2f})."
        )
        warnings.append(
            "Page mixes native text with significant image content; flagged for mixed review."
        )
        return (
            _with_evidence(indicators, evidence),
            PageExtractionStatus.EXTRACTED_WITH_WARNINGS,
            PageProcessingRecommendation.MIXED_CONTENT_REVIEW,
            tuple(dict.fromkeys(warnings)),
        )

    if char_count < config.low_text_density_chars:
        evidence.append(
            f"Low native text density ({char_count} chars); not treated as extraction failure."
        )
        warnings.append("Low native text count on page.")

    if repeated_ratio >= config.repeated_block_threshold and block_count >= 4:
        evidence.append(f"Repeated block ratio={repeated_ratio:.2%} across {block_count} blocks.")
        warnings.append("High proportion of repeated text blocks detected on page.")

    if raw.unusual_font_encoding:
        evidence.append("One or more fonts lack a /ToUnicode mapping.")
        warnings.append("Page references font(s) with unusual encoding metadata.")

    if image_count > 0:
        evidence.append(
            f"Small embedded image(s) present ({image_count}, area_ratio={image_area_ratio:.2f}) "
            "alongside dense native text."
        )

    if layout.reading_order_ambiguous or ctrl_ratio > 0.05:
        evidence.append(
            f"reading_order_ambiguous={layout.reading_order_ambiguous}, "
            f"control_char_ratio={ctrl_ratio:.2%}."
        )
        return (
            _with_evidence(indicators, evidence),
            PageExtractionStatus.REVIEW_REQUIRED,
            PageProcessingRecommendation.NATIVE_TEXT_SUFFICIENT,
            tuple(dict.fromkeys(warnings)),
        )

    status = (
        PageExtractionStatus.EXTRACTED_WITH_WARNINGS
        if warnings
        else PageExtractionStatus.EXTRACTED
    )
    if not evidence:
        evidence.append(f"Extracted {char_count} readable native characters cleanly.")
    return (
        _with_evidence(indicators, evidence),
        status,
        PageProcessingRecommendation.NATIVE_TEXT_SUFFICIENT,
        tuple(dict.fromkeys(warnings)),
    )


def _with_evidence(
    indicators: PageQualityIndicators, evidence: list[str]
) -> PageQualityIndicators:
    return PageQualityIndicators(
        char_count=indicators.char_count,
        word_count=indicators.word_count,
        text_block_count=indicators.text_block_count,
        image_count=indicators.image_count,
        image_area_ratio=indicators.image_area_ratio,
        text_density_per_1k_sq_pt=indicators.text_density_per_1k_sq_pt,
        replacement_char_count=indicators.replacement_char_count,
        replacement_char_ratio=indicators.replacement_char_ratio,
        control_char_ratio=indicators.control_char_ratio,
        printable_ratio=indicators.printable_ratio,
        repeated_block_ratio=indicators.repeated_block_ratio,
        overlap_count=indicators.overlap_count,
        rotated_block_count=indicators.rotated_block_count,
        unusual_font_encoding=indicators.unusual_font_encoding,
        reading_order_ambiguous=indicators.reading_order_ambiguous,
        evidence=tuple(evidence),
    )
