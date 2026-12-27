"""DEX-4 enriched table structure analysis, multi-line stitching, and page continuity.

Does NOT map table columns to invoice business fields or compute arithmetic (DEX-5/6).
"""

from __future__ import annotations

import re
from typing import Final

from workora_engine.services.document_extraction.dex4_models import (
    Dex4Config,
    StructuredTable,
    StructuredTableCell,
    StructuredTableRow,
)
from workora_engine.services.document_extraction.extraction_models import (
    BoundingBox,
    PageExtractionResult,
    PdfExtractionConfig,
    TableCandidate,
    TableCandidateKind,
    WordToken,
)
from workora_engine.services.document_extraction.ocr_models import OcrPageResult
from workora_engine.services.document_extraction.tables import CoordinateTableExtractor

_HEADER_KEYWORD_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:desc(?:ription)?|item|qty|quantity|unit|price|rate|tax|vat|gst|"
    r"amount|total|discount|code|sku|hsn|date|reference)\b",
    re.IGNORECASE,
)


def _union_bbox(boxes: list[BoundingBox]) -> BoundingBox:
    return BoundingBox(
        x0=min(b.x0 for b in boxes),
        y0=min(b.y0 for b in boxes),
        x1=max(b.x1 for b in boxes),
        y1=max(b.y1 for b in boxes),
    )


def _is_likely_header_row(texts: list[str]) -> bool:
    non_empty = [t.strip() for t in texts if t.strip()]
    if len(non_empty) < 2:
        return False
    numeric_only = sum(1 for t in non_empty if re.fullmatch(r"[\d,.$£€₹%\-+/ ]+", t))
    if numeric_only >= len(non_empty) * 0.6:
        return False
    kw_hits = sum(1 for t in non_empty if _HEADER_KEYWORD_RE.search(t))
    return kw_hits >= 1


def _enrich_table_candidate(
    cand: TableCandidate,
    *,
    page_number: int,
    provenance: str,
) -> StructuredTable | None:
    """Upgrade a DEX-2/OCR `TableCandidate` into `StructuredTable` with span/multiline/malformed."""
    if cand.kind is TableCandidateKind.TABLE_LIKE_TEXT or cand.kind is TableCandidateKind.UNSTRUCTURED:  # noqa: E501
        return None
    if not cand.rows:
        return None

    col_count = cand.col_count
    # Compute reference column x-intervals from full rows to spot merged/spanning cells.
    col_bounds: list[list[float]] = [[1e9, -1e9] for _ in range(col_count)]
    for row in cand.rows:
        for cell in row:
            if cell.text.strip() and 0 <= cell.col_index < col_count:
                col_bounds[cell.col_index][0] = min(col_bounds[cell.col_index][0], cell.bbox.x0)
                col_bounds[cell.col_index][1] = max(col_bounds[cell.col_index][1], cell.bbox.x1)

    warnings: list[str] = list(cand.warnings)
    header_rows: list[StructuredTableRow] = []
    data_rows: list[StructuredTableRow] = []
    malformed_count = 0

    raw_rows = list(cand.rows)
    header_detected = False
    stitched_rows: list[tuple[list[tuple[str, BoundingBox, int, int, bool]], bool, list[str]]] = []

    for r_idx, row in enumerate(raw_rows):
        row_texts = [c.text for c in row]
        non_empty = [c for c in row if c.text.strip()]
        row_warns: list[str] = []
        is_malformed = len(row) != col_count
        if is_malformed:
            malformed_count += 1
            row_warns.append(f"Row {r_idx} has {len(row)} cells; expected {col_count}.")

        # Detect multi-line continuation row: only 1 non-empty cell matching previous row's col.
        if (
            r_idx > 0
            and stitched_rows
            and not is_malformed
            and len(non_empty) == 1
            and non_empty[0].col_index == 0
            and re.search(r"[A-Za-z]", non_empty[0].text)
            and not re.fullmatch(r"[\d,.$£€₹%\-+/ ]+", non_empty[0].text.strip())
        ):
            prev_cells, prev_malformed, prev_warns = stitched_rows[-1]
            # Only stitch into data rows (never into the header row!).
            if not (len(stitched_rows) == 1 and header_detected):
                p_text, p_box, p_span, p_rspan, p_merged = prev_cells[0]
                if p_text.strip():
                    merged_box = _union_bbox([p_box, non_empty[0].bbox])
                    prev_cells[0] = (
                        f"{p_text}\n{non_empty[0].text}",
                        merged_box,
                        p_span,
                        p_rspan + 1,
                        True,
                    )
                    prev_warns.append("Stitched multi-line continuation text into cell.")
                    stitched_rows[-1] = (prev_cells, prev_malformed, prev_warns)
                    continue

        if r_idx == 0 and _is_likely_header_row(row_texts):
            header_detected = True

        built_cells: list[tuple[str, BoundingBox, int, int, bool]] = []
        for cell in row:
            col_span = 1
            merged = False
            if cell.text.strip():
                spanned = sum(
                    1
                    for cb0, cb1 in col_bounds
                    if cb1 > cb0 and cell.bbox.x0 <= cb1 and cell.bbox.x1 >= cb0
                )
                if spanned > 1:
                    col_span = spanned
                    merged = True
            built_cells.append((cell.text, cell.bbox, col_span, 1, merged))
        stitched_rows.append((built_cells, is_malformed, row_warns))

    for out_r_idx, (cell_tuples, is_malformed, row_warns) in enumerate(stitched_rows):
        is_hdr = out_r_idx == 0 and header_detected
        boxes = [ct[1] for ct in cell_tuples]
        row_bbox = _union_bbox(boxes) if boxes else cand.bbox
        cells_out = tuple(
            StructuredTableCell(
                cell_id=f"p{page_number}_{cand.table_id}_r{out_r_idx}_c{ci}",
                row_index=out_r_idx,
                col_index=ci,
                row_span=ct[3],
                col_span=ct[2],
                text=ct[0],
                bbox=ct[1],
                page_number=page_number,
                is_header=is_hdr,
                provenance=provenance,
                merged=ct[4],
            )
            for ci, ct in enumerate(cell_tuples)
        )
        srow = StructuredTableRow(
            row_index=out_r_idx,
            page_number=page_number,
            is_header=is_hdr,
            is_malformed=is_malformed,
            cells=cells_out,
            bbox=row_bbox,
            warnings=tuple(row_warns),
        )
        if is_hdr:
            header_rows.append(srow)
        else:
            data_rows.append(srow)

    uncertain = (
        cand.kind is TableCandidateKind.POSSIBLE_TABLE
        or malformed_count > 0
        or not header_detected
    )
    if not header_detected:
        warnings.append("No distinct header row confidently detected.")

    return StructuredTable(
        table_id=cand.table_id,
        page_number=page_number,
        bbox=cand.bbox,
        col_count=col_count,
        header_rows=tuple(header_rows),
        data_rows=tuple(data_rows),
        malformed_row_count=malformed_count,
        has_ruling_lines=cand.has_ruling_lines,
        is_continuation=False,
        continued_from_table_id=None,
        continued_from_page=None,
        repeated_header=False,
        provenance=provenance,
        uncertain=uncertain,
        column_alignment_ratio=cand.column_alignment_ratio,
        warnings=tuple(dict.fromkeys(warnings)),
    )


def detect_page_tables(
    *,
    page_number: int,
    native_page: PageExtractionResult | None,
    ocr_page: OcrPageResult | None,
    use_ocr_primary: bool,
    config: Dex4Config,
) -> tuple[tuple[StructuredTable, ...], tuple[str, ...]]:
    """Detect structured tables from DEX-2 candidates or DEX-3 OCR word coordinates."""
    warnings: list[str] = []
    structured: list[StructuredTable] = []

    if not use_ocr_primary and native_page is not None:
        for cand in native_page.table_candidates[: config.max_tables_per_page]:
            enriched = _enrich_table_candidate(
                cand, page_number=page_number, provenance="NATIVE_PDF_TEXT"
            )
            if enriched is not None:
                structured.append(enriched)
        return tuple(structured), tuple(warnings)

    if ocr_page is not None and ocr_page.words:
        # Adapt OCR words into DEX-2 CoordinateTableExtractor with zero duplicated clustering logic!
        from workora_engine.services.document_extraction.extraction_models import FontInfo

        pseudo_words = tuple(
            WordToken(
                text=w.text,
                bbox=w.bbox,
                font=FontInfo(font_name="OCR", font_size=max(6.0, w.bbox.height)),
                rotation_deg=0.0,
                source_order_index=idx,
            )
            for idx, w in enumerate(ocr_page.words)
        )
        pdf_cfg = PdfExtractionConfig(
            row_y_tolerance_pt=config.row_y_tolerance_pt,
            col_gap_min_pt=config.col_gap_min_pt,
            max_table_candidates_per_page=config.max_tables_per_page,
        )
        cands = CoordinateTableExtractor().extract_tables(
            page_number=page_number,
            blocks=(),
            words=pseudo_words,
            rulings=(),
            config=pdf_cfg,
        )
        for cand in cands:
            enriched = _enrich_table_candidate(
                cand, page_number=page_number, provenance="LOCAL_OCR"
            )
            if enriched is not None:
                structured.append(enriched)
        return tuple(structured), tuple(warnings)

    return (), tuple(warnings)


def _header_signature(table: StructuredTable) -> tuple[str, ...]:
    if not table.header_rows:
        return ()
    return tuple(" ".join(c.text.split()).casefold() for c in table.header_rows[0].cells)


def link_multipage_tables(
    tables_by_page: dict[int, tuple[StructuredTable, ...]],
) -> tuple[dict[int, tuple[StructuredTable, ...]], tuple[tuple[str, str], ...]]:
    """Link continuation tables across consecutive pages via repeated headers or column geometry."""
    updated: dict[int, list[StructuredTable]] = {
        p: list(tbls) for p, tbls in tables_by_page.items()
    }
    links: list[tuple[str, str]] = []
    sorted_pages = sorted(updated.keys())

    for p_prev, p_cur in zip(sorted_pages, sorted_pages[1:], strict=False):
        if p_cur != p_prev + 1:
            continue
        prev_tbls = updated[p_prev]
        cur_tbls = updated[p_cur]
        if not prev_tbls or not cur_tbls:
            continue
        prev_t = prev_tbls[-1]
        cur_t = cur_tbls[0]
        prev_sig = _header_signature(prev_t)
        cur_sig = _header_signature(cur_t)

        repeated_hdr = bool(prev_sig and cur_sig and prev_sig == cur_sig)
        same_cols = prev_t.col_count == cur_t.col_count
        x_overlap = min(prev_t.bbox.x1, cur_t.bbox.x1) - max(prev_t.bbox.x0, cur_t.bbox.x0)
        min_w = max(1.0, min(prev_t.bbox.width, cur_t.bbox.width))
        x_aligned = (x_overlap / min_w) >= 0.70

        if repeated_hdr or (same_cols and x_aligned and not cur_t.header_rows):
            reason = (
                "Repeated table header matched previous page."
                if repeated_hdr
                else "Matching column count and X-alignment without new header."
            )
            linked = StructuredTable(
                table_id=cur_t.table_id,
                page_number=cur_t.page_number,
                bbox=cur_t.bbox,
                col_count=cur_t.col_count,
                header_rows=cur_t.header_rows,
                data_rows=cur_t.data_rows,
                malformed_row_count=cur_t.malformed_row_count,
                has_ruling_lines=cur_t.has_ruling_lines,
                is_continuation=True,
                continued_from_table_id=prev_t.table_id,
                continued_from_page=p_prev,
                repeated_header=repeated_hdr,
                provenance=cur_t.provenance,
                uncertain=cur_t.uncertain,
                column_alignment_ratio=cur_t.column_alignment_ratio,
                warnings=tuple(dict.fromkeys([*cur_t.warnings, reason])),
            )
            updated[p_cur][0] = linked
            links.append((prev_t.table_id, cur_t.table_id))

    return {p: tuple(lst) for p, lst in updated.items()}, tuple(links)
