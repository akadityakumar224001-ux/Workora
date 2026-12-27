"""Deterministic reading-order, region, overlap, and column-layout analysis (DEX-2)."""

from __future__ import annotations

from dataclasses import dataclass

from workora_engine.services.document_extraction.extraction_models import (
    BoundingBox,
    PdfExtractionConfig,
    TextBlock,
    WordToken,
)


@dataclass(frozen=True, slots=True)
class LayoutAnalysisResult:
    """Analyzed text blocks with honest reading-order metadata."""

    blocks: tuple[TextBlock, ...]
    ordered_text: str
    reading_order_mode: str
    reading_order_ambiguous: bool
    overlap_count: int
    rotated_block_count: int
    warnings: tuple[str, ...]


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
    min_area = min(a.area, b.area)
    if min_area <= 0.0:
        return 0.0
    return inter / min_area


def _group_words_into_blocks(
    words: tuple[WordToken, ...],
    *,
    page_number: int,
    page_height: float,
    config: PdfExtractionConfig,
) -> list[TextBlock]:
    if not words:
        return []
    # Keep distinct rotations separated, then cluster words sharing a baseline into lines/blocks.
    sorted_words = sorted(
        words, key=lambda w: (round(w.rotation_deg, 1), round(w.bbox.y0, 1), w.bbox.x0)
    )
    lines: list[list[WordToken]] = []
    for w in sorted_words:
        placed = False
        for line in reversed(lines[-8:]):
            ref = line[0]
            if abs(ref.rotation_deg - w.rotation_deg) > 2.0:
                continue
            ref_mid_y = (ref.bbox.y0 + ref.bbox.y1) / 2.0
            w_mid_y = (w.bbox.y0 + w.bbox.y1) / 2.0
            if abs(ref_mid_y - w_mid_y) <= config.row_y_tolerance_pt:
                line.append(w)
                placed = True
                break
        if not placed:
            lines.append([w])

    header_y = page_height * config.header_band_ratio
    footer_y = page_height * (1.0 - config.footer_band_ratio)
    blocks: list[TextBlock] = []
    for line in lines:
        line_sorted = sorted(line, key=lambda w: w.bbox.x0)
        # Split widely separated columns on the same baseline into separate blocks.
        sub_groups: list[list[WordToken]] = [[line_sorted[0]]]
        for prev, cur in zip(line_sorted, line_sorted[1:], strict=False):
            gap = cur.bbox.x0 - prev.bbox.x1
            split_gap = max(config.col_gap_min_pt, (prev.font.font_size or 10.0) * 2.2)
            if gap > split_gap:
                sub_groups.append([cur])
            else:
                sub_groups[-1].append(cur)

        for grp in sub_groups:
            bbox = _union_bbox([w.bbox for w in grp])
            mid_y = (bbox.y0 + bbox.y1) / 2.0
            if mid_y <= header_y:
                region = "HEADER"
            elif mid_y >= footer_y:
                region = "FOOTER"
            else:
                region = "BODY"
            unusual_spacing = False
            if len(grp) >= 2:
                gaps = [b.bbox.x0 - a.bbox.x1 for a, b in zip(grp, grp[1:], strict=False)]
                avg_fs = sum((w.font.font_size or 10.0) for w in grp) / len(grp)
                unusual_spacing = any(g < -avg_fs * 0.5 or g > avg_fs * 1.8 for g in gaps)
            text = " ".join(w.text for w in grp)
            src_idx = min(w.source_order_index for w in grp)
            blocks.append(
                TextBlock(
                    block_id=f"p{page_number}_b{len(blocks)}",
                    text=text,
                    bbox=bbox,
                    words=tuple(grp),
                    font=grp[0].font,
                    rotation_deg=grp[0].rotation_deg,
                    source_order_index=src_idx,
                    reading_order_index=len(blocks),
                    region=region,
                    unusual_spacing=unusual_spacing,
                )
            )
    return blocks


def _detect_column_gutters(
    body_blocks: list[TextBlock], *, page_width: float, min_gap: float
) -> list[float]:
    if len(body_blocks) < 4 or page_width <= 0.0:
        return []
    # Build 1D horizontal occupancy coverage across 2pt bins (only unrotated body blocks).
    bins = max(1, int(page_width / 2.0) + 1)
    occ = [0] * bins
    for blk in body_blocks:
        if blk.bbox.width > page_width * 0.60:
            # Wide spanning heading/line prevents clean gutter inference across full page.
            continue
        b0 = max(0, min(bins - 1, int(blk.bbox.x0 / 2.0)))
        b1 = max(b0, min(bins - 1, int(blk.bbox.x1 / 2.0)))
        for idx in range(b0, b1 + 1):
            occ[idx] += 1

    # Find interior zero-occupancy spans >= min_gap.
    first_occ = next((i for i, v in enumerate(occ) if v > 0), None)
    last_occ = next((i for i in range(bins - 1, -1, -1) if occ[i] > 0), None)
    if first_occ is None or last_occ is None:
        return []

    gutters: list[float] = []
    run_start: int | None = None
    for i in range(first_occ, last_occ + 1):
        if occ[i] == 0:
            if run_start is None:
                run_start = i
        elif run_start is not None:
            gap_pt = (i - run_start) * 2.0
            if gap_pt >= min_gap:
                gutters.append(((run_start + i) / 2.0) * 2.0)
            run_start = None

    # Require at least 2 blocks in each inferred column with vertical overlap between columns.
    if not gutters:
        return []
    boundaries = [0.0, *gutters, page_width + 10.0]
    cols: list[list[TextBlock]] = [[] for _ in range(len(boundaries) - 1)]
    for blk in body_blocks:
        if blk.bbox.width > page_width * 0.60:
            continue
        cx = (blk.bbox.x0 + blk.bbox.x1) / 2.0
        for ci in range(len(cols)):
            if boundaries[ci] <= cx < boundaries[ci + 1]:
                cols[ci].append(blk)
                break
    populated = [c for c in cols if len(c) >= 2]
    if len(populated) < 2:
        return []
    # Confirm columns actually sit side-by-side vertically (not sequential left/right lines).
    y_ranges = [(min(b.bbox.y0 for b in c), max(b.bbox.y1 for b in c)) for c in populated]
    overlap_y = min(r[1] for r in y_ranges) - max(r[0] for r in y_ranges)
    return gutters if overlap_y > 10.0 else []


def analyze_page_layout(
    words: tuple[WordToken, ...],
    *,
    page_number: int,
    page_width: float,
    page_height: float,
    config: PdfExtractionConfig,
    table_bboxes: tuple[BoundingBox, ...] = (),
) -> LayoutAnalysisResult:
    """Group words into text blocks and assign deterministic or honest-ambiguous reading order."""
    if not words:
        return LayoutAnalysisResult(
            blocks=(),
            ordered_text="",
            reading_order_mode="EMPTY",
            reading_order_ambiguous=False,
            overlap_count=0,
            rotated_block_count=0,
            warnings=(),
        )

    blocks = _group_words_into_blocks(
        words, page_number=page_number, page_height=page_height, config=config
    )
    warnings: list[str] = []

    # Detect overlapping blocks and rotated blocks.
    overlap_flags = [False] * len(blocks)
    overlap_pairs = 0
    for i in range(len(blocks)):
        for j in range(i + 1, len(blocks)):
            if _overlap_ratio(blocks[i].bbox, blocks[j].bbox) > 0.15:
                overlap_flags[i] = True
                overlap_flags[j] = True
                overlap_pairs += 1

    rotated_indices = [
        i for i, b in enumerate(blocks) if abs(b.rotation_deg % 180.0) > 1.0
    ]
    rotated_count = len(rotated_indices)
    unusual_spacing_count = sum(1 for b in blocks if b.unusual_spacing)
    if rotated_count:
        warnings.append(f"Detected {rotated_count} rotated text block(s).")
    if overlap_pairs:
        warnings.append(f"Detected {overlap_pairs} overlapping text block pair(s).")
    if unusual_spacing_count:
        warnings.append(f"Detected {unusual_spacing_count} block(s) with unusual word spacing.")

    # Decide reading-order mode honestly.
    # Exclude detected table regions when testing prose multi-column gutters.
    def _inside_table(blk: TextBlock) -> bool:
        return any(_overlap_ratio(blk.bbox, tb) > 0.5 for tb in table_bboxes)

    body_blocks = [
        b
        for b in blocks
        if b.region == "BODY" and abs(b.rotation_deg % 180.0) <= 1.0 and not _inside_table(b)
    ]
    gutters = _detect_column_gutters(
        body_blocks, page_width=page_width, min_gap=config.col_gap_min_pt
    )
    ambiguous = overlap_pairs > 0 or (0 < rotated_count < len(blocks))
    if ambiguous:
        mode = "AMBIGUOUS_SOURCE_ORDER"
        ordered_indices = sorted(range(len(blocks)), key=lambda i: blocks[i].source_order_index)
        warnings.append(
            "Reading order is ambiguous due to overlapping or mixed-rotation text; "
            "preserving original stream order alongside coordinates."
        )
    elif gutters:
        mode = "MULTI_COLUMN"
        headers = [i for i, b in enumerate(blocks) if b.region == "HEADER"]
        footers = [i for i, b in enumerate(blocks) if b.region == "FOOTER"]
        body_idx = [i for i, b in enumerate(blocks) if b.region == "BODY"]
        boundaries = [0.0, *gutters, page_width + 10.0]

        def _col_key(i: int) -> tuple[int, float, float]:
            b = blocks[i]
            cx = (b.bbox.x0 + b.bbox.x1) / 2.0
            col = len(gutters)
            for ci in range(len(boundaries) - 1):
                if boundaries[ci] <= cx < boundaries[ci + 1]:
                    col = ci
                    break
            return (col, round(b.bbox.y0, 1), b.bbox.x0)

        ordered_indices = (
            sorted(headers, key=lambda i: (round(blocks[i].bbox.y0, 1), blocks[i].bbox.x0))
            + sorted(body_idx, key=_col_key)
            + sorted(footers, key=lambda i: (round(blocks[i].bbox.y0, 1), blocks[i].bbox.x0))
        )
        warnings.append(f"Multi-column layout detected ({len(gutters) + 1} columns).")
    else:
        mode = "SINGLE_COLUMN"
        ordered_indices = sorted(
            range(len(blocks)), key=lambda i: (round(blocks[i].bbox.y0, 1), blocks[i].bbox.x0)
        )

    final_blocks: list[TextBlock] = []
    for read_idx, orig_idx in enumerate(ordered_indices):
        b = blocks[orig_idx]
        final_blocks.append(
            TextBlock(
                block_id=b.block_id,
                text=b.text,
                bbox=b.bbox,
                words=b.words,
                font=b.font,
                rotation_deg=b.rotation_deg,
                source_order_index=b.source_order_index,
                reading_order_index=read_idx,
                region=b.region,
                has_overlap=overlap_flags[orig_idx],
                unusual_spacing=b.unusual_spacing,
            )
        )

    ordered_text = "\n".join(b.text for b in final_blocks)
    return LayoutAnalysisResult(
        blocks=tuple(final_blocks),
        ordered_text=ordered_text,
        reading_order_mode=mode,
        reading_order_ambiguous=ambiguous,
        overlap_count=overlap_pairs,
        rotated_block_count=rotated_count,
        warnings=tuple(warnings),
    )
