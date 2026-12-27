"""OCR result normalization, script detection, and quality assessment (DEX-3)."""

from __future__ import annotations

from collections import Counter

from workora_engine.services.document_extraction.extraction_models import BoundingBox
from workora_engine.services.document_extraction.ocr_models import (
    OcrBlock,
    OcrConfidenceSummary,
    OcrConfig,
    OcrLanguageConfig,
    OcrLine,
    OcrQualityIndicators,
    OcrStatus,
    OcrWord,
)

# Maps Tesseract 3-letter language tags to expected Unicode scripts (non-exhaustive honest map).
_LANG_EXPECTED_SCRIPTS: dict[str, str] = {
    "eng": "LATIN",
    "fra": "LATIN",
    "deu": "LATIN",
    "spa": "LATIN",
    "hin": "DEVANAGARI",
    "mar": "DEVANAGARI",
    "ben": "BENGALI",
    "tam": "TAMIL",
    "tel": "TELUGU",
    "ara": "ARABIC",
    "rus": "CYRILLIC",
    "chi_sim": "CJK",
    "chi_tra": "CJK",
    "jpn": "CJK",
}


def _char_script(ch: str) -> str | None:
    cp = ord(ch)
    if (0x0041 <= cp <= 0x007A) or (0x00C0 <= cp <= 0x024F):
        return "LATIN"
    if 0x0900 <= cp <= 0x097F:
        return "DEVANAGARI"
    if 0x0980 <= cp <= 0x09FF:
        return "BENGALI"
    if 0x0B80 <= cp <= 0x0BFF:
        return "TAMIL"
    if 0x0C00 <= cp <= 0x0C7F:
        return "TELUGU"
    if 0x0600 <= cp <= 0x06FF:
        return "ARABIC"
    if 0x0400 <= cp <= 0x04FF:
        return "CYRILLIC"
    if (0x4E00 <= cp <= 0x9FFF) or (0x3040 <= cp <= 0x30FF):
        return "CJK"
    return None


def detect_unicode_scripts(text: str) -> tuple[str, ...]:
    """Identify distinct Unicode writing scripts present in extracted OCR text."""
    counts: Counter[str] = Counter()
    for ch in text:
        sc = _char_script(ch)
        if sc is not None:
            counts[sc] += 1
    return tuple(script for script, _ in counts.most_common())


def _union_boxes(boxes: list[BoundingBox]) -> BoundingBox:
    if not boxes:
        return BoundingBox(0.0, 0.0, 0.0, 0.0)
    return BoundingBox(
        x0=min(b.x0 for b in boxes),
        y0=min(b.y0 for b in boxes),
        x1=max(b.x1 for b in boxes),
        y1=max(b.y1 for b in boxes),
    )


def group_ocr_words(
    words: tuple[OcrWord, ...], *, page_number: int
) -> tuple[tuple[OcrBlock, ...], tuple[OcrLine, ...]]:
    """Group word-level OCR tokens into deterministic lines and blocks."""
    if not words:
        return (), ()
    line_map: dict[tuple[int, int], list[OcrWord]] = {}
    for w in words:
        line_map.setdefault((w.block_num, w.line_num), []).append(w)

    lines: list[OcrLine] = []
    block_lines: dict[int, list[OcrLine]] = {}
    for (bnum, lnum) in sorted(line_map.keys()):
        w_list = sorted(line_map[(bnum, lnum)], key=lambda x: (x.word_num, x.bbox.x0))
        ln = OcrLine(
            line_id=f"p{page_number}_b{bnum}_l{lnum}",
            text=" ".join(w.text for w in w_list),
            bbox=_union_boxes([w.bbox for w in w_list]),
            words=tuple(w_list),
        )
        lines.append(ln)
        block_lines.setdefault(bnum, []).append(ln)

    blocks: list[OcrBlock] = []
    for bnum in sorted(block_lines.keys()):
        l_list = block_lines[bnum]
        blocks.append(
            OcrBlock(
                block_id=f"p{page_number}_b{bnum}",
                text="\n".join(ln.text for ln in l_list),
                bbox=_union_boxes([ln.bbox for ln in l_list]),
                lines=tuple(l_list),
            )
        )
    return tuple(blocks), tuple(lines)


def compute_confidence_summary(
    words: tuple[OcrWord, ...], *, low_word_threshold: float
) -> OcrConfidenceSummary:
    """Aggregate real provider-reported confidence (never invents missing scores)."""
    scores = [w.confidence for w in words if w.confidence is not None]
    if not scores:
        return OcrConfidenceSummary(
            confidence_available=False,
            mean_word_confidence=None,
            min_word_confidence=None,
            low_confidence_word_count=0,
            low_confidence_word_ratio=0.0,
        )
    low_count = sum(1 for s in scores if s < low_word_threshold)
    return OcrConfidenceSummary(
        confidence_available=True,
        mean_word_confidence=sum(scores) / len(scores),
        min_word_confidence=min(scores),
        low_confidence_word_count=low_count,
        low_confidence_word_ratio=low_count / len(scores),
    )


def assess_ocr_quality(
    *,
    extracted_text: str,
    words: tuple[OcrWord, ...],
    lines: tuple[OcrLine, ...],
    image_width_px: int,
    image_height_px: int,
    language: OcrLanguageConfig,
    confidence: OcrConfidenceSummary,
    config: OcrConfig,
) -> tuple[OcrQualityIndicators, OcrStatus, tuple[str, ...]]:
    """Compute measurable OCR quality evidence (distinct from business correctness)."""
    non_ws = [ch for ch in extracted_text if not ch.isspace()]
    char_count = len(non_ws)
    word_count = len(words) if words else len(extracted_text.split())
    area_k = max(0.001, (image_width_px * image_height_px) / 1000.0)
    density = char_count / area_k

    repl_count = extracted_text.count("\ufffd")
    repl_ratio = (repl_count / char_count) if char_count > 0 else 0.0
    unusual_count = sum(
        1 for ch in non_ws if not ch.isprintable() or ord(ch) < 32
    )
    unusual_ratio = (unusual_count / char_count) if char_count > 0 else 0.0

    # Simple garbled-token heuristic: tokens dominated by mixed punctuation/symbols.
    tokens = extracted_text.split()
    garbled_tokens = 0
    for tok in tokens:
        if len(tok) >= 3:
            sym = sum(1 for ch in tok if not ch.isalnum())
            if sym / len(tok) > 0.65:
                garbled_tokens += 1
    garbled_ratio = (garbled_tokens / len(tokens)) if tokens else 0.0

    repeated_ratio = 0.0
    if len(lines) >= 2:
        norm_lines = [ln.text.strip().casefold() for ln in lines if len(ln.text.strip()) >= 3]
        if norm_lines:
            cnts = Counter(norm_lines)
            rep = sum(c - 1 for c in cnts.values() if c >= 2)
            repeated_ratio = rep / len(norm_lines)

    oob_count = 0
    if image_width_px > 0 and image_height_px > 0:
        for w in words:
            if (
                w.bbox.x0 < -2.0
                or w.bbox.y0 < -2.0
                or w.bbox.x1 > image_width_px + 2.0
                or w.bbox.y1 > image_height_px + 2.0
            ):
                oob_count += 1

    detected_scripts = detect_unicode_scripts(extracted_text)
    expected_scripts = {
        _LANG_EXPECTED_SCRIPTS[lang]
        for lang in language.languages
        if lang in _LANG_EXPECTED_SCRIPTS
    }
    mixed_warning = False
    if language.mixed_language_check and detected_scripts:
        unexpected = [s for s in detected_scripts if expected_scripts and s not in expected_scripts]
        if unexpected or len(detected_scripts) > 1:
            mixed_warning = True

    evidence: list[str] = []
    warnings: list[str] = []

    if char_count == 0:
        evidence.append("OCR produced zero non-whitespace characters.")
        indicators = OcrQualityIndicators(
            0, 0, 0.0, 0, 0.0, 0.0, 0.0, 0.0, oob_count, (), False, tuple(evidence)
        )
        return indicators, OcrStatus.OCR_EMPTY, tuple(warnings)

    if mixed_warning:
        warnings.append(
            f"Detected script(s) {list(detected_scripts)} vs configured "
            f"{list(language.languages)}; verify language selection."
        )
        evidence.append(f"Script mismatch or mixed scripts: {list(detected_scripts)}.")
    if oob_count > 0:
        warnings.append(f"{oob_count} OCR word box(es) fall outside page image bounds.")
        evidence.append(f"Out-of-bounds words: {oob_count}.")
    if char_count < config.low_text_density_chars:
        warnings.append("Low OCR character count on page.")
        evidence.append(f"Low text density ({char_count} chars).")
    if repeated_ratio >= 0.50 and len(lines) >= 4:
        warnings.append("Excessive repeated OCR lines detected.")
        evidence.append(f"Repeated line ratio={repeated_ratio:.2%}.")

    low_quality = False
    if repl_ratio >= 0.05:
        low_quality = True
        evidence.append(f"High replacement character ratio={repl_ratio:.2%}.")
    if garbled_ratio >= 0.30 and len(tokens) >= 4:
        low_quality = True
        evidence.append(f"High garbled token ratio={garbled_ratio:.2%}.")
    if (
        confidence.confidence_available
        and confidence.mean_word_confidence is not None
        and confidence.mean_word_confidence < config.low_page_confidence_threshold
    ):
        low_quality = True
        evidence.append(
            f"Mean engine word confidence={confidence.mean_word_confidence:.1f} "
            f"below threshold {config.low_page_confidence_threshold:.1f}."
        )
    if unusual_ratio >= 0.05:
        low_quality = True
        evidence.append(f"Unusual/non-printable char ratio={unusual_ratio:.2%}.")

    indicators = OcrQualityIndicators(
        char_count=char_count,
        word_count=word_count,
        text_density_per_1k_sq_px=density,
        replacement_char_count=repl_count,
        replacement_char_ratio=repl_ratio,
        garbled_token_ratio=garbled_ratio,
        unusual_char_ratio=unusual_ratio,
        repeated_line_ratio=repeated_ratio,
        out_of_bounds_word_count=oob_count,
        detected_scripts=detected_scripts,
        mixed_language_warning=mixed_warning,
        evidence=tuple(evidence),
    )

    if low_quality:
        warnings.append(
            "OCR quality indicators fell below review threshold "
            "(note: OCR confidence does not prove business-data correctness)."
        )
        return indicators, OcrStatus.OCR_LOW_QUALITY, tuple(dict.fromkeys(warnings))
    if mixed_warning or oob_count > 0:
        return indicators, OcrStatus.REVIEW_REQUIRED, tuple(dict.fromkeys(warnings))
    if warnings:
        return indicators, OcrStatus.OCR_COMPLETED_WITH_WARNINGS, tuple(dict.fromkeys(warnings))
    return indicators, OcrStatus.OCR_COMPLETED, ()
