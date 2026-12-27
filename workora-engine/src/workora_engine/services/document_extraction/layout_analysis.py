"""Semantic region identification and layout analysis across DEX-2 and DEX-3 outputs (DEX-4)."""

from __future__ import annotations

import re
from collections import Counter
from typing import Final

from workora_engine.services.document_extraction.dex4_models import (
    Dex4Config,
    LayoutElement,
    LayoutRegion,
    LayoutStatus,
    RegionType,
)
from workora_engine.services.document_extraction.extraction_models import (
    BoundingBox,
    PageExtractionResult,
)
from workora_engine.services.document_extraction.ocr_models import OcrPageResult

_PAGE_NUM_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:page|pg\.?)\s*(\d+)\s*(?:of|/)\s*(\d+)\b|\b(?:page|pg\.?)\s*(\d+)\b",
    re.IGNORECASE,
)

# Pattern table ordered most-specific first (zero business-field extraction or math!).
_REGION_PATTERNS: Final[tuple[tuple[RegionType, re.Pattern[str], str], ...]] = (
    (RegionType.BANK_DETAILS, re.compile(r"\b(?:iban|swift|bic|routing\s+no|account\s+no|bank\s+details|ifsc|sort\s+code)\b", re.I), "bank_details_label"),  # noqa: E501
    (RegionType.PAYMENT_TERMS, re.compile(r"\b(?:payment\s+terms|net\s+\d+|due\s+upon\s+receipt|remit\s+to|payable\s+within)\b", re.I), "payment_terms_label"),  # noqa: E501
    (RegionType.TAX_SUMMARY, re.compile(r"\b(?:tax\s+summary|vat\s+breakdown|gst\s+summary|sales\s+tax|cgst|sgst|igst|vat\s+@)\b", re.I), "tax_summary_label"),  # noqa: E501
    (RegionType.SUBTOTAL_SECTION, re.compile(r"\b(?:sub[\s-]?total|net\s+amount)\b", re.I), "subtotal_label"),  # noqa: E501
    (RegionType.TOTALS_SECTION, re.compile(r"\b(?:grand\s+total|total\s+due|amount\s+due|balance\s+due|total\s+amount|total)\b", re.I), "totals_label"),  # noqa: E501
    (RegionType.BILLING_ADDRESS, re.compile(r"\b(?:bill\s+to|billing\s+address|invoice\s+to)\b", re.I), "billing_address_label"),  # noqa: E501
    (RegionType.SHIPPING_ADDRESS, re.compile(r"\b(?:ship\s+to|shipping\s+address|deliver\s+to|delivery\s+address)\b", re.I), "shipping_address_label"),  # noqa: E501
    (RegionType.BUYER_INFORMATION, re.compile(r"\b(?:customer|buyer|client)\s*(?:name|id|ref|code|info|details)?\b", re.I), "buyer_info_label"),  # noqa: E501
    (RegionType.VENDOR_INFORMATION, re.compile(r"\b(?:vendor|supplier|seller|from|tax\s+id|vat\s+no|gstin|ein|abn)\b", re.I), "vendor_info_label"),  # noqa: E501
    (RegionType.DOCUMENT_REFERENCE, re.compile(r"\b(?:invoice\s*(?:no|#|number)|po\s*(?:no|#|number)|ref(?:erence)?\s*(?:no|#)|credit\s+note\s*(?:no|#)|debit\s+note\s*(?:no|#))\b", re.I), "doc_reference_label"),  # noqa: E501
    (RegionType.DOCUMENT_METADATA, re.compile(r"\b(?:invoice\s+date|due\s+date|issue\s+date|order\s+date|currency|statement\s+period)\b", re.I), "doc_metadata_label"),  # noqa: E501
    (RegionType.SIGNATURE, re.compile(r"\b(?:authorized\s+signature|signed\s+by|signature)\b", re.I), "signature_label"),  # noqa: E501
    (RegionType.STAMP, re.compile(r"\b(?:paid\s+stamp|received\s+stamp|approved\s+stamp|official\s+stamp)\b", re.I), "stamp_marker"),  # noqa: E501
)


def _union_bbox(boxes: list[BoundingBox]) -> BoundingBox:
    return BoundingBox(
        x0=min(b.x0 for b in boxes),
        y0=min(b.y0 for b in boxes),
        x1=max(b.x1 for b in boxes),
        y1=max(b.y1 for b in boxes),
    )


def _overlap_ratio(a: BoundingBox, b: BoundingBox) -> float:
    ix0 = max(a.x0, b.x0)
    iy0 = max(a.y0, b.y0)
    ix1 = min(a.x1, b.x1)
    iy1 = min(a.y1, b.y1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    denom = min(a.area, b.area)
    return (inter / denom) if denom > 0.0 else 0.0


def extract_page_number_label(elements: tuple[LayoutElement, ...]) -> str | None:
    """Detect explicit page numbering label (e.g., 'Page 1 of 3') without guessing."""
    for elem in elements:
        m = _PAGE_NUM_RE.search(elem.text)
        if m:
            return " ".join(m.group(0).split())
    return None


def parse_page_sequence(label: str | None) -> tuple[int, int | None] | None:
    """Return `(current_page, total_pages_or_None)` from a detected page label."""
    if not label:
        return None
    m = _PAGE_NUM_RE.search(label)
    if not m:
        return None
    if m.group(1) and m.group(2):
        return int(m.group(1)), int(m.group(2))
    if m.group(3):
        return int(m.group(3)), None
    return None


def build_layout_elements(
    *,
    page_number: int,
    native_page: PageExtractionResult | None,
    ocr_page: OcrPageResult | None,
    use_ocr_primary: bool,
    config: Dex4Config,
) -> tuple[tuple[LayoutElement, ...], float, float, int, str, str, tuple[str, ...]]:
    """Build normalized `LayoutElement`s from DEX-2 native or DEX-3 OCR output."""
    elements: list[LayoutElement] = []
    warnings: list[str] = []
    width_pt = 612.0
    height_pt = 792.0
    rotation_deg = 0
    reading_mode = "EMPTY"

    if native_page is not None and native_page.width_pt > 0 and native_page.height_pt > 0:
        width_pt = native_page.width_pt
        height_pt = native_page.height_pt
        rotation_deg = native_page.rotation_deg

    if not use_ocr_primary and native_page is not None and native_page.text_blocks:
        provenance = "NATIVE_PDF_TEXT"
        reading_mode = native_page.reading_order_mode
        for idx, blk in enumerate(native_page.text_blocks[: config.max_elements_per_page]):
            elements.append(
                LayoutElement(
                    element_id=f"p{page_number}_el{idx}",
                    page_number=page_number,
                    text=blk.text,
                    bbox=blk.bbox,
                    provenance=provenance,
                    source_block_id=blk.block_id,
                    reading_order_index=blk.reading_order_index,
                    rotation_deg=blk.rotation_deg,
                    has_overlap=blk.has_overlap,
                    font_size=blk.font.font_size,
                    is_bold=blk.font.is_bold,
                )
            )
        if len(native_page.text_blocks) > config.max_elements_per_page:
            warnings.append("Page text blocks exceeded max_elements_per_page; truncated.")
        return tuple(elements), width_pt, height_pt, rotation_deg, provenance, reading_mode, tuple(warnings)  # noqa: E501

    if ocr_page is not None and ocr_page.lines:
        provenance = "MIXED" if (native_page is not None and native_page.text_blocks) else "LOCAL_OCR"  # noqa: E501
        if native_page is None and ocr_page.image_width_px > 0 and ocr_page.image_height_px > 0:
            width_pt = float(ocr_page.image_width_px)
            height_pt = float(ocr_page.image_height_px)
        reading_mode = "OCR_LINE_ORDER"
        for idx, ln in enumerate(ocr_page.lines[: config.max_elements_per_page]):
            elements.append(
                LayoutElement(
                    element_id=f"p{page_number}_el{idx}",
                    page_number=page_number,
                    text=ln.text,
                    bbox=ln.bbox,
                    provenance=provenance,
                    source_block_id=ln.line_id,
                    reading_order_index=idx,
                )
            )
        if len(ocr_page.lines) > config.max_elements_per_page:
            warnings.append("OCR lines exceeded max_elements_per_page; truncated.")
        return tuple(elements), width_pt, height_pt, rotation_deg, provenance, reading_mode, tuple(warnings)  # noqa: E501

    if native_page is not None and native_page.text_blocks:
        # Fallback if OCR produced zero lines on mixed page.
        provenance = "NATIVE_PDF_TEXT"
        reading_mode = native_page.reading_order_mode
        for idx, blk in enumerate(native_page.text_blocks[: config.max_elements_per_page]):
            elements.append(
                LayoutElement(
                    element_id=f"p{page_number}_el{idx}",
                    page_number=page_number,
                    text=blk.text,
                    bbox=blk.bbox,
                    provenance=provenance,
                    source_block_id=blk.block_id,
                    reading_order_index=blk.reading_order_index,
                    rotation_deg=blk.rotation_deg,
                    has_overlap=blk.has_overlap,
                    font_size=blk.font.font_size,
                    is_bold=blk.font.is_bold,
                )
            )
        return tuple(elements), width_pt, height_pt, rotation_deg, provenance, reading_mode, tuple(warnings)  # noqa: E501

    return (), width_pt, height_pt, rotation_deg, "NONE", "EMPTY", tuple(warnings)


def detect_repeated_headers_and_footers(
    pages_elements: list[tuple[int, tuple[LayoutElement, ...], float]],
    *,
    header_band_ratio: float,
    footer_band_ratio: float,
) -> tuple[frozenset[str], frozenset[str]]:
    """Detect normalized header/footer text lines appearing on >= 2 distinct pages."""
    if len(pages_elements) < 2:
        return frozenset(), frozenset()
    header_pages: dict[str, set[int]] = {}
    footer_pages: dict[str, set[int]] = {}
    for pnum, elems, height in pages_elements:
        h_cut = height * header_band_ratio
        f_cut = height * (1.0 - footer_band_ratio)
        for elem in elems:
            norm = " ".join(elem.text.split()).casefold()
            if len(norm) < 3:
                continue
            mid_y = (elem.bbox.y0 + elem.bbox.y1) / 2.0
            if mid_y <= h_cut:
                header_pages.setdefault(norm, set()).add(pnum)
            elif mid_y >= f_cut:
                footer_pages.setdefault(norm, set()).add(pnum)
    rep_h = frozenset(k for k, ps in header_pages.items() if len(ps) >= 2)
    rep_f = frozenset(k for k, ps in footer_pages.items() if len(ps) >= 2)
    return rep_h, rep_f


def identify_page_regions(
    *,
    page_number: int,
    elements: tuple[LayoutElement, ...],
    table_bboxes: tuple[BoundingBox, ...],
    page_height: float,
    provenance: str,
    repeated_headers: frozenset[str],
    repeated_footers: frozenset[str],
    config: Dex4Config,
) -> tuple[tuple[LayoutRegion, ...], tuple[str, ...]]:
    """Assign semantic `RegionType` regions while preserving uncertainty and evidence."""
    regions: list[LayoutRegion] = []
    warnings: list[str] = []
    h_cut = page_height * config.header_band_ratio
    f_cut = page_height * (1.0 - config.footer_band_ratio)

    # First emit LINE_ITEM_TABLE regions for detected structured tables.
    for t_idx, tb in enumerate(table_bboxes):
        member_ids = tuple(
            e.element_id for e in elements if _overlap_ratio(e.bbox, tb) > 0.45
        )
        member_text = "\n".join(
            e.text for e in elements if e.element_id in member_ids
        )
        regions.append(
            LayoutRegion(
                region_id=f"p{page_number}_r{len(regions)}",
                page_number=page_number,
                region_type=RegionType.LINE_ITEM_TABLE,
                bbox=tb,
                element_ids=member_ids,
                text=member_text,
                provenance=provenance,
                evidence=(f"table_structure_detected:{t_idx}",),
                uncertain=False,
            )
        )

    for elem in elements:
        if any(_overlap_ratio(elem.bbox, tb) > 0.45 for tb in table_bboxes):
            continue
        norm = " ".join(elem.text.split()).casefold()
        mid_y = (elem.bbox.y0 + elem.bbox.y1) / 2.0
        matched_types: list[tuple[RegionType, str]] = []
        for rtype, pat, ev_label in _REGION_PATTERNS:
            if pat.search(elem.text):
                matched_types.append((rtype, ev_label))

        uncertain = False
        r_warnings: list[str] = []
        evidence: list[str] = []

        if _PAGE_NUM_RE.search(elem.text):
            rtype = RegionType.PAGE_NUMBER
            evidence.append("page_number_pattern")
        elif norm in repeated_headers and mid_y <= h_cut:
            rtype = RegionType.PAGE_HEADER
            evidence.append("repeated_across_pages_top_band")
        elif norm in repeated_footers and mid_y >= f_cut:
            rtype = RegionType.FOOTER
            evidence.append("repeated_across_pages_bottom_band")
        elif matched_types:
            rtype = matched_types[0][0]
            evidence.append(matched_types[0][1])
            if len(matched_types) > 1:
                uncertain = True
                r_warnings.append(
                    f"Element matches multiple regions: {[m[0].value for m in matched_types]}"
                )
        elif mid_y <= h_cut:
            rtype = RegionType.HEADER
            evidence.append("top_band_position")
        elif mid_y >= f_cut:
            rtype = RegionType.FOOTER
            evidence.append("bottom_band_position")
        elif elem.has_overlap:
            rtype = RegionType.UNKNOWN_REGION
            evidence.append("overlapping_text_block")
            uncertain = True
            r_warnings.append("Overlapping text region flagged for layout review.")
        else:
            rtype = RegionType.OTHER if len(elem.text.strip()) >= 3 else RegionType.UNKNOWN_REGION
            evidence.append("unmatched_body_content")
            if rtype is RegionType.UNKNOWN_REGION:
                uncertain = True

        if elem.has_overlap and rtype is not RegionType.UNKNOWN_REGION:
            uncertain = True
            r_warnings.append("Element overlaps another block.")
        warnings.extend(r_warnings)

        regions.append(
            LayoutRegion(
                region_id=f"p{page_number}_r{len(regions)}",
                page_number=page_number,
                region_type=rtype,
                bbox=elem.bbox,
                element_ids=(elem.element_id,),
                text=elem.text,
                provenance=elem.provenance,
                evidence=tuple(evidence),
                uncertain=uncertain,
                warnings=tuple(r_warnings),
            )
        )

    return tuple(regions), tuple(dict.fromkeys(warnings))


def compute_page_layout_status(
    *,
    elements: tuple[LayoutElement, ...],
    regions: tuple[LayoutRegion, ...],
    page_error: bool,
    geometry_valid: bool,
    reading_order_mode: str,
    warnings: tuple[str, ...],
) -> LayoutStatus:
    """Assign honest page layout status (never treats unassessed/failed as ANALYSED)."""
    if page_error or not geometry_valid:
        return LayoutStatus.FAILED
    if not elements:
        return LayoutStatus.ANALYSED_WITH_WARNINGS if warnings else LayoutStatus.ANALYSED
    uncertain_count = sum(1 for r in regions if r.uncertain)
    if reading_order_mode == "AMBIGUOUS_SOURCE_ORDER" or any(e.has_overlap for e in elements):
        return LayoutStatus.REVIEW_REQUIRED
    if uncertain_count > max(1, len(regions) // 2):
        return LayoutStatus.REVIEW_REQUIRED
    if warnings or uncertain_count > 0:
        return LayoutStatus.ANALYSED_WITH_WARNINGS
    return LayoutStatus.ANALYSED


def count_region_types(regions: tuple[LayoutRegion, ...]) -> dict[str, int]:
    return dict(Counter(r.region_type.value for r in regions))
