"""Deterministic coordinate-based table candidate detection (DEX-2).

Distinguishes EXTRACTED_TABLE, POSSIBLE_TABLE, TABLE_LIKE_TEXT, and UNSTRUCTURED.
Does NOT map columns to invoice business fields (belongs to DEX-5).
"""

from __future__ import annotations

from workora_engine.services.document_extraction.extraction_models import (
    BoundingBox,
    PdfExtractionConfig,
    RulingLine,
    TableCandidate,
    TableCandidateKind,
    TableCell,
    TextBlock,
    WordToken,
)


def _union(boxes: list[BoundingBox]) -> BoundingBox:
    return BoundingBox(
        x0=min(b.x0 for b in boxes),
        y0=min(b.y0 for b in boxes),
        x1=max(b.x1 for b in boxes),
        y1=max(b.y1 for b in boxes),
    )


def _split_row_spans(row_words: list[WordToken], min_gap: float) -> list[list[WordToken]]:
    ordered = sorted(row_words, key=lambda w: w.bbox.x0)
    spans: list[list[WordToken]] = [[ordered[0]]]
    for prev, cur in zip(ordered, ordered[1:], strict=False):
        if cur.bbox.x0 - prev.bbox.x1 >= min_gap:
            spans.append([cur])
        else:
            spans[-1].append(cur)
    return spans


def _merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[list[float]] = [[ordered[0][0], ordered[0][1]]]
    for x0, x1 in ordered[1:]:
        if x0 <= merged[-1][1] + 4.0:
            merged[-1][1] = max(merged[-1][1], x1)
        else:
            merged.append([x0, x1])
    return [(a, b) for a, b in merged]


def _cluster_rows(
    words: tuple[WordToken, ...], y_tol: float
) -> list[list[WordToken]]:
    unrotated = [w for w in words if abs(w.rotation_deg % 180.0) <= 2.0]
    if not unrotated:
        return []
    ordered = sorted(unrotated, key=lambda w: ((w.bbox.y0 + w.bbox.y1) / 2.0, w.bbox.x0))
    rows: list[list[WordToken]] = [[ordered[0]]]
    for w in ordered[1:]:
        ref_y = (rows[-1][0].bbox.y0 + rows[-1][0].bbox.y1) / 2.0
        cur_y = (w.bbox.y0 + w.bbox.y1) / 2.0
        if abs(cur_y - ref_y) <= y_tol:
            rows[-1].append(w)
        else:
            rows.append([w])
    return rows


def _has_intersecting_rulings(bbox: BoundingBox, rulings: tuple[RulingLine, ...]) -> bool:
    h_count = 0
    v_count = 0
    pad = 16.0
    for ln in rulings:
        if (
            ln.x1 < bbox.x0 - pad
            or ln.x0 > bbox.x1 + pad
            or ln.y1 < bbox.y0 - pad
            or ln.y0 > bbox.y1 + pad
        ):
            continue
        if ln.orientation == "H":
            h_count += 1
        else:
            v_count += 1
    return h_count >= 2 or (h_count >= 1 and v_count >= 1)


class CoordinateTableExtractor:
    """Pure-stdlib `TableExtractor` clustering aligned word spans and ruling lines."""

    def extract_tables(
        self,
        *,
        page_number: int,
        blocks: tuple[TextBlock, ...],
        words: tuple[WordToken, ...],
        rulings: tuple[RulingLine, ...],
        config: PdfExtractionConfig,
    ) -> tuple[TableCandidate, ...]:
        del blocks  # Coordinate extractor operates directly on word tokens + ruling lines.
        if not words:
            return ()

        rows = _cluster_rows(words, config.row_y_tolerance_pt)
        row_spans = [_split_row_spans(r, config.col_gap_min_pt) for r in rows]

        # Collect contiguous runs of rows containing >= table_min_cols spans.
        clusters: list[list[list[list[WordToken]]]] = []
        current: list[list[list[WordToken]]] = []
        for spans in row_spans:
            if len(spans) >= config.table_min_cols:
                current.append(spans)
            else:
                if len(current) >= config.table_min_rows:
                    clusters.append(current)
                current = []
        if len(current) >= config.table_min_rows:
            clusters.append(current)

        candidates: list[TableCandidate] = []
        for cluster in clusters:
            if len(candidates) >= config.max_table_candidates_per_page:
                break
            all_intervals: list[tuple[float, float]] = []
            all_boxes: list[BoundingBox] = []
            for r_spans in cluster:
                for span in r_spans:
                    sb = _union([w.bbox for w in span])
                    all_intervals.append((sb.x0, sb.x1))
                    all_boxes.append(sb)
            col_ranges = _merge_intervals(all_intervals)
            col_count = len(col_ranges)
            row_count = len(cluster)
            if col_count < config.table_min_cols or row_count < config.table_min_rows:
                continue

            table_bbox = _union(all_boxes)
            has_rulings = _has_intersecting_rulings(table_bbox, rulings)
            built_rows: list[tuple[TableCell, ...]] = []
            filled_cells = 0

            for r_idx, r_spans in enumerate(cluster):
                buckets: list[list[WordToken]] = [[] for _ in range(col_count)]
                for span in r_spans:
                    sb = _union([w.bbox for w in span])
                    cx = (sb.x0 + sb.x1) / 2.0
                    best_col = min(
                        range(col_count),
                        key=lambda ci: (
                            0.0
                            if col_ranges[ci][0] <= cx <= col_ranges[ci][1]
                            else min(abs(cx - col_ranges[ci][0]), abs(cx - col_ranges[ci][1]))
                        ),
                    )
                    buckets[best_col].extend(span)

                row_cells: list[TableCell] = []
                for c_idx, cell_words in enumerate(buckets):
                    ordered_cw = sorted(cell_words, key=lambda w: w.bbox.x0)
                    text = " ".join(w.text for w in ordered_cw)
                    if text:
                        filled_cells += 1
                        cb = _union([w.bbox for w in ordered_cw])
                    else:
                        row_box = _union([w.bbox for sp in r_spans for w in sp])
                        cb = BoundingBox(
                            x0=col_ranges[c_idx][0],
                            y0=row_box.y0,
                            x1=col_ranges[c_idx][1],
                            y1=row_box.y1,
                        )
                    row_cells.append(
                        TableCell(
                            row_index=r_idx,
                            col_index=c_idx,
                            text=text,
                            bbox=cb,
                            word_count=len(ordered_cw),
                        )
                    )
                built_rows.append(tuple(row_cells))

            if filled_cells == 0:
                continue
            total_words = sum(cell.word_count for row in built_rows for cell in row)
            avg_words_per_cell = total_words / float(filled_cells)
            # Avoid misclassifying borderless 2-column prose layouts as tables.
            if col_count == 2 and not has_rulings and avg_words_per_cell >= 4.0:
                continue
            alignment_ratio = filled_cells / float(row_count * col_count)
            warnings: list[str] = []

            if alignment_ratio >= 0.70 or (has_rulings and alignment_ratio >= 0.50):
                kind = TableCandidateKind.EXTRACTED_TABLE
                emitted_rows: tuple[tuple[TableCell, ...], ...] = tuple(built_rows)
            elif alignment_ratio >= 0.45:
                kind = TableCandidateKind.POSSIBLE_TABLE
                emitted_rows = tuple(built_rows)
                warnings.append(
                    "Partial column alignment detected; review table boundaries before mapping."
                )
            elif alignment_ratio >= 0.25:
                kind = TableCandidateKind.TABLE_LIKE_TEXT
                emitted_rows = ()
                warnings.append(
                    "Weak column alignment resembles tabular text; raw text blocks preserved "
                    "instead of emitting an unreliable grid."
                )
            else:
                continue

            if not has_rulings:
                warnings.append("No ruling lines detected; structure inferred from coordinates.")

            candidates.append(
                TableCandidate(
                    table_id=f"p{page_number}_t{len(candidates)}",
                    page_number=page_number,
                    kind=kind,
                    bbox=table_bbox,
                    row_count=row_count,
                    col_count=col_count,
                    rows=emitted_rows,
                    column_alignment_ratio=alignment_ratio,
                    has_ruling_lines=has_rulings,
                    warnings=tuple(warnings),
                )
            )

        return tuple(candidates)
