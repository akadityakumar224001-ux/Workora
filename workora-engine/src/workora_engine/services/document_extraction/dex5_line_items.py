"""Dedicated multi-page invoice line-item extraction from DEX-4 tables (DEX-5).

Supports arbitrary column order, configurable aliases, vendor template overrides,
repeated multi-page header deduplication, missing optional columns, exact `Decimal`
values, negative/discounted amounts, and malformed row retention for review.

Does NOT invent missing quantities/prices or verify arithmetic (DEX-6).
"""

from __future__ import annotations

import hashlib
from decimal import Decimal

from workora_engine.services.document_extraction.dex4_models import (
    DerivedDocument,
    StructuredTable,
    StructuredTableRow,
)
from workora_engine.services.document_extraction.dex5_models import (
    Dex5Config,
    FieldStatus,
    LineItemRecord,
    VendorTemplate,
)
from workora_engine.services.document_extraction.dex5_parsing import (
    parse_safe_decimal,
    parse_safe_percentage,
)


def _norm_header(text: str) -> str:
    return " ".join(text.lower().replace("_", " ").replace("-", " ").split()).strip()


def _resolve_column_map(
    header_row: StructuredTableRow,
    alias_map: dict[str, tuple[str, ...]],
) -> dict[int, str]:
    """Map column index -> canonical line-item field using exact then substring alias matching."""
    col_map: dict[int, str] = {}
    used_fields: set[str] = set()
    norm_cells = {c.col_index: _norm_header(c.text) for c in header_row.cells}

    # Pass 1: exact matches (highest precision).
    for c_idx, hdr in sorted(norm_cells.items()):
        if not hdr:
            continue
        for canon_field, aliases in alias_map.items():
            if canon_field in used_fields:
                continue
            if hdr in aliases:
                col_map[c_idx] = canon_field
                used_fields.add(canon_field)
                break

    # Pass 2: contained phrase match (avoid short false hits like 'tax' overriding 'tax %').
    for c_idx, hdr in sorted(norm_cells.items()):
        if c_idx in col_map or not hdr:
            continue
        for canon_field, aliases in alias_map.items():
            if canon_field in used_fields:
                continue
            if any(alias in hdr for alias in sorted(aliases, key=len, reverse=True)):
                col_map[c_idx] = canon_field
                used_fields.add(canon_field)
                break

    return col_map


def _header_sig(row: StructuredTableRow) -> tuple[str, ...]:
    return tuple(_norm_header(c.text) for c in row.cells)


def _deterministic_line_id(derived_doc_id: str, table_id: str, page: int, row_idx: int) -> str:
    seed = f"{derived_doc_id}:{table_id}:{page}:{row_idx}"
    return f"li_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]}"


def _is_summary_row(text: str) -> bool:
    low = text.lower().strip()
    return any(
        low.startswith(prefix)
        for prefix in ("subtotal", "sub-total", "grand total", "total due", "tax total", "total:")
    )


def extract_line_items(
    derived: DerivedDocument,
    *,
    doc_currency: str | None,
    config: Dex5Config,
    template: VendorTemplate | None,
) -> tuple[tuple[LineItemRecord, ...], tuple[str, ...]]:
    """Extract deterministic `LineItemRecord`s across single- and multi-page DEX-4 tables."""
    alias_map = dict(config.column_aliases)
    if template is not None and template.column_aliases:
        for k, v in template.column_aliases.items():
            alias_map[k] = tuple(dict.fromkeys([*v, *alias_map.get(k, ())]))

    locale = (
        template.number_locale
        if (template is not None and template.number_locale)
        else config.number_locale
    )

    items: list[LineItemRecord] = []
    warnings: list[str] = []
    last_col_map_by_table: dict[str, dict[int, str]] = {}
    last_header_sig_by_table: dict[str, tuple[str, ...]] = {}

    # Detect non-contiguous page numbers inside derived doc (possible missing page!).
    if len(derived.page_numbers) >= 2:
        sorted_p = sorted(derived.page_numbers)
        gaps = [
            (a, b)
            for a, b in zip(sorted_p, sorted_p[1:], strict=False)
            if b - a > 1
        ]
        if gaps:
            warnings.append(f"Non-contiguous page sequence detected (possible missing page): {gaps}")  # noqa: E501

    ordered_tables: list[StructuredTable] = sorted(
        derived.tables, key=lambda t: (t.page_number, t.bbox.y0)
    )
    line_seq = 0

    for tbl in ordered_tables:
        if len(items) >= config.max_line_items:
            warnings.append(f"Reached max_line_items cap ({config.max_line_items}); truncated.")
            break

        col_map: dict[int, str] = {}
        hdr_sig: tuple[str, ...] = ()
        if tbl.header_rows:
            hdr_row = tbl.header_rows[0]
            col_map = _resolve_column_map(hdr_row, alias_map)
            hdr_sig = _header_sig(hdr_row)
        elif tbl.is_continuation and tbl.continued_from_table_id in last_col_map_by_table:
            col_map = last_col_map_by_table[tbl.continued_from_table_id]
            hdr_sig = last_header_sig_by_table.get(tbl.continued_from_table_id, ())

        if col_map:
            last_col_map_by_table[tbl.table_id] = col_map
            last_header_sig_by_table[tbl.table_id] = hdr_sig
        else:
            warnings.append(
                f"Table '{tbl.table_id}' (page {tbl.page_number}) lacked recognisable column "
                "headers; rows retained for manual review."
            )

        prev_sig = (
            last_header_sig_by_table.get(tbl.continued_from_table_id)
            if tbl.is_continuation and tbl.continued_from_table_id
            else None
        )

        for row in tbl.data_rows:
            if len(items) >= config.max_line_items:
                warnings.append(f"Reached max_line_items cap ({config.max_line_items}); truncated.")
                break

            raw_row_text = " | ".join(c.text.strip() for c in row.cells if c.text.strip())
            if not raw_row_text:
                continue
            # Deduplicate repeated column header rows emitted inside data_rows on page breaks.
            if (prev_sig and _header_sig(row) == prev_sig) or (
                hdr_sig and _header_sig(row) == hdr_sig
            ):
                continue
            # Skip summary subtotal/total rows accidentally absorbed at table bottom.
            first_text = row.cells[0].text.strip() if row.cells else ""
            if _is_summary_row(first_text):
                continue

            line_seq += 1
            row_warns: list[str] = list(row.warnings)
            review_req = row.is_malformed or not bool(col_map)
            field_vals: dict[str, str] = {}
            for cell in row.cells:
                canon = col_map.get(cell.col_index)
                if canon and cell.text.strip():
                    field_vals[canon] = cell.text.strip()

            def _dec_field(key: str, *, is_pct: bool = False) -> Decimal | None:
                nonlocal review_req
                raw_v = field_vals.get(key)
                if not raw_v:
                    return None
                if is_pct:
                    pct = parse_safe_percentage(raw_v, number_locale=locale)
                    if pct is None:
                        row_warns.append(f"Could not safely parse {key}: '{raw_v}'.")
                        review_req = True
                    return pct
                val, _c, st, reason = parse_safe_decimal(raw_v, number_locale=locale)
                if st in {FieldStatus.AMBIGUOUS, FieldStatus.INVALID}:
                    row_warns.append(f"{key}: {reason or st.value}")
                    review_req = True
                elif st is FieldStatus.EXTRACTED_WITH_WARNING and reason:
                    row_warns.append(f"{key}: {reason}")
                return val

            qty = _dec_field("quantity")
            u_price = _dec_field("unit_price")
            disc_rate = _dec_field("discount_rate", is_pct=True)
            disc_amt = _dec_field("discount_amount")
            tax_rate = _dec_field("tax_rate", is_pct=True)
            tax_amt = _dec_field("tax_amount")
            l_sub = _dec_field("line_subtotal")
            l_tot = _dec_field("line_total")
            desc = field_vals.get("description")

            if not col_map and desc is None:
                # Preserve original row content without inventing columns.
                row_warns.append("Unmapped table row preserved verbatim for review.")

            line_cur = doc_currency
            if "line_total" in field_vals:
                _lv, detected_c, _ls, _lr = parse_safe_decimal(
                    field_vals["line_total"], number_locale=locale
                )
                if detected_c is not None:
                    line_cur = detected_c

            status = (
                FieldStatus.REVIEW_REQUIRED
                if review_req
                else (FieldStatus.EXTRACTED_WITH_WARNING if row_warns else FieldStatus.EXTRACTED)
            )
            items.append(
                LineItemRecord(
                    line_item_id=_deterministic_line_id(
                        derived.derived_document_id, tbl.table_id, row.page_number, row.row_index
                    ),
                    source_line_number=line_seq,
                    description=desc,
                    product_code=field_vals.get("product_code"),
                    sku=field_vals.get("sku"),
                    service_code=field_vals.get("service_code"),
                    quantity=qty,
                    unit_of_measure=field_vals.get("unit_of_measure"),
                    unit_price=u_price,
                    discount_rate=disc_rate,
                    discount_amount=disc_amt,
                    tax_rate=tax_rate,
                    tax_amount=tax_amt,
                    line_subtotal=l_sub,
                    line_total=l_tot,
                    currency=line_cur,
                    source_page=row.page_number,
                    source_table_id=tbl.table_id,
                    source_row_id=f"{tbl.table_id}_r{row.row_index}",
                    raw_row_text=raw_row_text,
                    status=status,
                    review_required=review_req,
                    warnings=tuple(dict.fromkeys(row_warns)),
                )
            )

    return tuple(items), tuple(dict.fromkeys(warnings))
