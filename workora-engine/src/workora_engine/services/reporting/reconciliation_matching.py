"""Deterministic hash-indexed matching, field comparison & E6 dedup reuse for RBI-6."""

from __future__ import annotations

import bisect
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    ROUND_UP,
    Decimal,
    InvalidOperation,
)
from typing import Any, Final

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError
from workora_engine.services.data_processing.dedup_models import (
    DeduplicationConfig,
    DeduplicationResult,
    NullPolicy,
    SourceRecord,
)
from workora_engine.services.data_processing.deduplication import deduplicate_records
from workora_engine.services.data_processing.models import RoundingMode
from workora_engine.services.reporting.modelling_models import RelationshipCardinality
from workora_engine.services.reporting.reconciliation_models import (
    FieldComparisonMode,
    FieldComparisonOutcome,
    FieldComparisonRule,
    MatchingStrategy,
    ReconciliationDefinition,
    ReconciliationMatchStatus,
    RecordMatchEntry,
    ToleranceRule,
    ToleranceUnit,
)

_WS_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
_NULL_SENTINEL: Final[str] = "\x00__RBI6_NULL__\x00"
_ROUNDING_MAP: Final[dict[RoundingMode, str]] = {
    RoundingMode.HALF_UP: ROUND_HALF_UP,
    RoundingMode.HALF_EVEN: ROUND_HALF_EVEN,
    RoundingMode.DOWN: ROUND_DOWN,
    RoundingMode.UP: ROUND_UP,
}


def _is_missing(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return val.strip() == ""
    return False


def _parse_decimal(raw: Any) -> Decimal | None:
    if _is_missing(raw) or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, int):
        return Decimal(raw)
    text = str(raw).strip().replace(",", "")
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _parse_date(raw: Any) -> date | None:
    if _is_missing(raw):
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _quantize(val: Decimal, scale: int, mode: RoundingMode) -> Decimal:
    if mode is RoundingMode.NONE:
        return val
    q = Decimal(1) if scale == 0 else Decimal("1." + "0" * scale)
    return val.quantize(q, rounding=_ROUNDING_MAP.get(mode, ROUND_HALF_UP))


def _check_decimal_tolerance(
    abs_diff: Decimal,
    baseline: Decimal,
    tolerance: ToleranceRule | None,
) -> tuple[bool, str | None]:
    if tolerance is None:
        return abs_diff == 0, None
    label = f"{tolerance.field_or_metric}:{tolerance.threshold}:{tolerance.unit.value}"
    if tolerance.unit is ToleranceUnit.ABSOLUTE:
        return abs_diff <= tolerance.threshold, label
    if tolerance.unit is ToleranceUnit.PERCENT:
        if baseline == 0:
            return abs_diff == 0, label
        pct = (abs_diff / abs(baseline)) * Decimal(100)
        return pct <= tolerance.threshold, label
    return abs_diff <= tolerance.threshold, label


def compare_field_values(
    source_val: Any,
    target_val: Any,
    rule: FieldComparisonRule,
) -> FieldComparisonOutcome:
    """Compare one source/target field pair preserving original values and tolerance evidence."""
    src_missing = _is_missing(source_val)
    tgt_missing = _is_missing(target_val)
    if src_missing or tgt_missing:
        both_missing = src_missing and tgt_missing
        matched = both_missing and rule.allow_null_match
        return FieldComparisonOutcome(
            source_field=rule.source_field,
            target_field=rule.target_field,
            original_source_value=source_val,
            original_target_value=target_val,
            normalised_source_value=None if src_missing else str(source_val),
            normalised_target_value=None if tgt_missing else str(target_val),
            difference=None,
            applied_rule=rule.mode,
            tolerance_applied=None,
            exact_match=matched,
            within_tolerance=matched,
            is_missing_difference=not both_missing or not rule.allow_null_match,
            note="Both values missing." if both_missing else "One side missing (not equal to 0).",
        )

    mode = rule.mode
    if mode in {
        FieldComparisonMode.EXACT_TEXT,
        FieldComparisonMode.CASE_NORMALISED,
        FieldComparisonMode.WHITESPACE_NORMALISED,
        FieldComparisonMode.CATEGORY,
    }:
        s_txt = str(source_val)
        t_txt = str(target_val)
        if rule.trim_whitespace or mode is FieldComparisonMode.WHITESPACE_NORMALISED:
            s_txt = s_txt.strip()
            t_txt = t_txt.strip()
        if mode is FieldComparisonMode.WHITESPACE_NORMALISED:
            s_txt = _WS_RE.sub(" ", s_txt)
            t_txt = _WS_RE.sub(" ", t_txt)
        if mode is FieldComparisonMode.CATEGORY and rule.category_aliases:
            s_txt = rule.category_aliases.get(s_txt, s_txt)
            t_txt = rule.category_aliases.get(t_txt, t_txt)
        if not rule.case_sensitive and mode is not FieldComparisonMode.EXACT_TEXT:
            s_cmp = s_txt.casefold()
            t_cmp = t_txt.casefold()
        else:
            s_cmp = s_txt
            t_cmp = t_txt
        matched = s_cmp == t_cmp
        return FieldComparisonOutcome(
            source_field=rule.source_field,
            target_field=rule.target_field,
            original_source_value=source_val,
            original_target_value=target_val,
            normalised_source_value=s_cmp,
            normalised_target_value=t_cmp,
            difference=None if matched else f"{s_cmp!r} != {t_cmp!r}",
            applied_rule=mode,
            tolerance_applied=None,
            exact_match=matched,
            within_tolerance=matched,
        )

    if mode is FieldComparisonMode.DATE:
        sd = _parse_date(source_val)
        td = _parse_date(target_val)
        if sd is None or td is None:
            return FieldComparisonOutcome(
                source_field=rule.source_field,
                target_field=rule.target_field,
                original_source_value=source_val,
                original_target_value=target_val,
                normalised_source_value=sd.isoformat() if sd else None,
                normalised_target_value=td.isoformat() if td else None,
                difference=None,
                applied_rule=mode,
                tolerance_applied=None,
                exact_match=False,
                within_tolerance=False,
                note="Invalid date value encountered.",
            )
        day_diff = abs((sd - td).days)
        tol_label: str | None = None
        within = day_diff == 0
        if rule.tolerance is not None and rule.tolerance.unit is ToleranceUnit.DAYS:
            within = Decimal(day_diff) <= rule.tolerance.threshold
            tol_label = (
                f"{rule.tolerance.field_or_metric}:{rule.tolerance.threshold}:DAYS"
            )
        return FieldComparisonOutcome(
            source_field=rule.source_field,
            target_field=rule.target_field,
            original_source_value=source_val,
            original_target_value=target_val,
            normalised_source_value=sd.isoformat(),
            normalised_target_value=td.isoformat(),
            difference=f"{(sd - td).days}d",
            applied_rule=mode,
            tolerance_applied=tol_label,
            exact_match=day_diff == 0,
            within_tolerance=within,
        )

    # NUMERIC, DECIMAL_FINANCIAL, PERCENTAGE — exact Decimal math only.
    s_dec = _parse_decimal(source_val)
    t_dec = _parse_decimal(target_val)
    if s_dec is None or t_dec is None:
        return FieldComparisonOutcome(
            source_field=rule.source_field,
            target_field=rule.target_field,
            original_source_value=source_val,
            original_target_value=target_val,
            normalised_source_value=str(s_dec) if s_dec is not None else None,
            normalised_target_value=str(t_dec) if t_dec is not None else None,
            difference=None,
            applied_rule=mode,
            tolerance_applied=None,
            exact_match=False,
            within_tolerance=False,
            note="Invalid numeric/decimal value encountered.",
        )
    if not rule.respect_sign:
        s_dec = abs(s_dec)
        t_dec = abs(t_dec)
    if rule.rounding_scale is not None:
        s_cmp_d = _quantize(s_dec, rule.rounding_scale, rule.rounding_mode)
        t_cmp_d = _quantize(t_dec, rule.rounding_scale, rule.rounding_mode)
    else:
        s_cmp_d = s_dec
        t_cmp_d = t_dec
    raw_diff = s_dec - t_dec
    cmp_diff = abs(s_cmp_d - t_cmp_d)
    exact = raw_diff == 0
    within, tol_lbl = _check_decimal_tolerance(cmp_diff, s_cmp_d, rule.tolerance)
    return FieldComparisonOutcome(
        source_field=rule.source_field,
        target_field=rule.target_field,
        original_source_value=source_val,
        original_target_value=target_val,
        normalised_source_value=format(s_cmp_d, "f"),
        normalised_target_value=format(t_cmp_d, "f"),
        difference=format(raw_diff, "f"),
        applied_rule=mode,
        tolerance_applied=tol_lbl,
        exact_match=exact,
        within_tolerance=within,
        note=(
            "Matched within approved tolerance; actual difference preserved."
            if (not exact and within)
            else ""
        ),
    )


def _norm_key_token(
    raw: Any,
    definition: ReconciliationDefinition,
) -> str | None:
    if _is_missing(raw):
        if definition.null_policy is NullPolicy.EQUAL:
            return _NULL_SENTINEL
        return None
    text = str(raw)
    if definition.trim_keys or definition.matching_strategy in {
        MatchingStrategy.NORMALISED_KEY,
        MatchingStrategy.ALIAS_KEY,
    }:
        text = text.strip()
    if definition.matching_strategy is MatchingStrategy.NORMALISED_KEY:
        text = _WS_RE.sub(" ", text)
    if definition.matching_strategy is MatchingStrategy.ALIAS_KEY:
        aliased = definition.key_aliases.get(text)
        if aliased is not None:
            text = aliased
        elif not definition.case_sensitive_keys:
            for k, v in definition.key_aliases.items():
                if k.casefold() == text.casefold():
                    text = v
                    break
    if not definition.case_sensitive_keys:
        text = text.casefold()
    return text


def _build_key(
    row: Mapping[str, Any],
    keys: Sequence[str],
    definition: ReconciliationDefinition,
) -> tuple[str, ...] | None:
    parts: list[str] = []
    for col in keys:
        tok = _norm_key_token(row.get(col), definition)
        if tok is None:
            return None
        parts.append(tok)
    return tuple(parts)


def _validate_row_currency(
    s_row: Mapping[str, Any],
    t_row: Mapping[str, Any],
    definition: ReconciliationDefinition,
) -> None:
    crule = definition.currency_rule
    if not crule.require_matching_currency:
        return
    sc = (
        str(s_row.get(crule.source_currency_field, "")).strip().upper()
        if crule.source_currency_field
        else (crule.expected_currency or "").upper()
    )
    tc = (
        str(t_row.get(crule.target_currency_field, "")).strip().upper()
        if crule.target_currency_field
        else (crule.expected_currency or "").upper()
    )
    if crule.expected_currency:
        exp = crule.expected_currency.upper()
        if sc and sc != exp or tc and tc != exp:
            raise DataError(
                f"Currency mismatch against expected '{exp}': source='{sc}', target='{tc}'.",
                code=ErrorCode.CURRENCY_MISMATCH,
            )
    if sc and tc and sc != tc:
        raise DataError(
            f"Incompatible currencies encountered: source='{sc}', target='{tc}'. "
            "Implicit currency conversion is forbidden.",
            code=ErrorCode.CURRENCY_MISMATCH,
        )


def _row_ref(prefix: str, row: Mapping[str, Any], idx: int) -> str:
    rid = row.get("_record_id") or row.get("record_id")
    if rid is not None and str(rid).strip():
        return f"{prefix}:{rid}"
    return f"{prefix}#row{idx}"


def _compare_pair(
    s_row: Mapping[str, Any],
    t_row: Mapping[str, Any],
    definition: ReconciliationDefinition,
) -> tuple[tuple[FieldComparisonOutcome, ...], ReconciliationMatchStatus]:
    _validate_row_currency(s_row, t_row, definition)
    if not definition.comparison_rules:
        return (), ReconciliationMatchStatus.EXACT_MATCH
    outcomes = tuple(
        compare_field_values(s_row.get(r.source_field), t_row.get(r.target_field), r)
        for r in definition.comparison_rules
    )
    if all(o.exact_match for o in outcomes):
        return outcomes, ReconciliationMatchStatus.EXACT_MATCH
    if all(o.within_tolerance for o in outcomes):
        return outcomes, ReconciliationMatchStatus.MATCHED_WITH_VARIANCE
    if any(o.within_tolerance for o in outcomes):
        return outcomes, ReconciliationMatchStatus.PARTIAL_MATCH
    return outcomes, ReconciliationMatchStatus.CONFLICTING_RECORD


def match_records(
    source_rows: Sequence[Mapping[str, Any]],
    target_rows: Sequence[Mapping[str, Any]],
    definition: ReconciliationDefinition,
    *,
    source_prefix: str = "SRC",
    target_prefix: str = "TGT",
) -> tuple[RecordMatchEntry, ...]:
    """Deterministically match source and target records without Cartesian scans."""
    if len(source_rows) > definition.max_records or len(target_rows) > definition.max_records:
        raise ProcessingError(
            f"Dataset exceeds max_records limit ({definition.max_records}).",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )

    entries: list[RecordMatchEntry] = []
    if definition.matching_strategy is MatchingStrategy.DATE_TOLERANT:
        return _match_date_tolerant(
            source_rows, target_rows, definition, source_prefix, target_prefix
        )
    if definition.matching_strategy is MatchingStrategy.NUMERIC_TOLERANT:
        return _match_numeric_tolerant(
            source_rows, target_rows, definition, source_prefix, target_prefix
        )

    # Hash-indexed exact / composite / normalised / alias key matching: O(N + M).
    s_index: dict[tuple[str, ...], list[tuple[int, Mapping[str, Any]]]] = defaultdict(list)
    t_index: dict[tuple[str, ...], list[tuple[int, Mapping[str, Any]]]] = defaultdict(list)

    for idx, row in enumerate(source_rows, start=1):
        key = _build_key(row, definition.source_keys, definition)
        if key is None:
            entries.append(
                RecordMatchEntry(
                    source_refs=(_row_ref(source_prefix, row, idx),),
                    target_refs=(),
                    candidate_refs=(),
                    matching_keys=(),
                    matching_method=definition.matching_strategy,
                    status=ReconciliationMatchStatus.INVALID_RECORD,
                    evidence="Missing/null matching key on source record.",
                )
            )
            continue
        s_index[key].append((idx, row))

    for idx, row in enumerate(target_rows, start=1):
        key = _build_key(row, definition.target_keys, definition)
        if key is None:
            entries.append(
                RecordMatchEntry(
                    source_refs=(),
                    target_refs=(_row_ref(target_prefix, row, idx),),
                    candidate_refs=(),
                    matching_keys=(),
                    matching_method=definition.matching_strategy,
                    status=ReconciliationMatchStatus.INVALID_RECORD,
                    evidence="Missing/null matching key on target record.",
                )
            )
            continue
        t_index[key].append((idx, row))

    all_keys = sorted(set(s_index.keys()) | set(t_index.keys()))
    card = definition.expected_cardinality
    for key in all_keys:
        s_grp = s_index.get(key, [])
        t_grp = t_index.get(key, [])
        s_refs = tuple(_row_ref(source_prefix, r, i) for i, r in s_grp)
        t_refs = tuple(_row_ref(target_prefix, r, i) for i, r in t_grp)

        if s_grp and not t_grp:
            if definition.flag_duplicates and len(s_grp) > 1 and card in {
                RelationshipCardinality.ONE_TO_ONE,
                RelationshipCardinality.ONE_TO_MANY,
            }:
                st = ReconciliationMatchStatus.DUPLICATE_SOURCE
                ev = f"Duplicate source key ({len(s_grp)} rows) with no target match."
            else:
                st = ReconciliationMatchStatus.UNMATCHED_SOURCE
                ev = "No matching target record found for key."
            entries.append(
                RecordMatchEntry(
                    source_refs=s_refs,
                    target_refs=(),
                    candidate_refs=(),
                    matching_keys=key,
                    matching_method=definition.matching_strategy,
                    status=st,
                    evidence=ev,
                )
            )
            continue

        if t_grp and not s_grp:
            if definition.flag_duplicates and len(t_grp) > 1 and card in {
                RelationshipCardinality.ONE_TO_ONE,
                RelationshipCardinality.MANY_TO_ONE,
            }:
                st = ReconciliationMatchStatus.DUPLICATE_TARGET
                ev = f"Duplicate target key ({len(t_grp)} rows) with no source match."
            else:
                st = ReconciliationMatchStatus.UNMATCHED_TARGET
                ev = "No matching source record found for key."
            entries.append(
                RecordMatchEntry(
                    source_refs=(),
                    target_refs=t_refs,
                    candidate_refs=(),
                    matching_keys=key,
                    matching_method=definition.matching_strategy,
                    status=st,
                    evidence=ev,
                )
            )
            continue

        # Both sides present: enforce declared cardinality without silent picks!
        if len(s_grp) == 1 and len(t_grp) == 1:
            outcomes, st = _compare_pair(s_grp[0][1], t_grp[0][1], definition)
            tols = tuple(o.tolerance_applied for o in outcomes if o.tolerance_applied)
            entries.append(
                RecordMatchEntry(
                    source_refs=s_refs,
                    target_refs=t_refs,
                    candidate_refs=(),
                    matching_keys=key,
                    matching_method=definition.matching_strategy,
                    status=st,
                    field_outcomes=outcomes,
                    evidence=f"1:1 key match ({st.value}).",
                    tolerance_applied=",".join(tols) if tols else None,
                )
            )
            continue

        if len(s_grp) > 1 and len(t_grp) == 1:
            if card in {RelationshipCardinality.MANY_TO_ONE, RelationshipCardinality.MANY_TO_MANY}:
                entries.append(
                    RecordMatchEntry(
                        source_refs=s_refs,
                        target_refs=t_refs,
                        candidate_refs=(),
                        matching_keys=key,
                        matching_method=definition.matching_strategy,
                        status=ReconciliationMatchStatus.EXACT_MATCH,
                        evidence=f"Expected {len(s_grp)}:1 match under {card.value}.",
                    )
                )
            else:
                entries.append(
                    RecordMatchEntry(
                        source_refs=s_refs,
                        target_refs=t_refs,
                        candidate_refs=t_refs,
                        matching_keys=key,
                        matching_method=definition.matching_strategy,
                        status=ReconciliationMatchStatus.DUPLICATE_SOURCE,
                        evidence=(
                            f"Ambiguous/duplicate source: {len(s_grp)} source rows "
                            f"for 1 target row under {card.value}."
                        ),
                    )
                )
            continue

        if len(s_grp) == 1 and len(t_grp) > 1:
            if card in {RelationshipCardinality.ONE_TO_MANY, RelationshipCardinality.MANY_TO_MANY}:
                entries.append(
                    RecordMatchEntry(
                        source_refs=s_refs,
                        target_refs=t_refs,
                        candidate_refs=(),
                        matching_keys=key,
                        matching_method=definition.matching_strategy,
                        status=ReconciliationMatchStatus.EXACT_MATCH,
                        evidence=f"Expected 1:{len(t_grp)} match under {card.value}.",
                    )
                )
            else:
                entries.append(
                    RecordMatchEntry(
                        source_refs=s_refs,
                        target_refs=t_refs,
                        candidate_refs=t_refs,
                        matching_keys=key,
                        matching_method=definition.matching_strategy,
                        status=ReconciliationMatchStatus.AMBIGUOUS_MATCH,
                        evidence=(
                            f"Ambiguous match: 1 source row matched {len(t_grp)} "
                            f"target candidates; refusing arbitrary selection."
                        ),
                    )
                )
            continue

        # Both len > 1.
        if card is RelationshipCardinality.MANY_TO_MANY and definition.allow_many_to_many:
            entries.append(
                RecordMatchEntry(
                    source_refs=s_refs,
                    target_refs=t_refs,
                    candidate_refs=t_refs,
                    matching_keys=key,
                    matching_method=definition.matching_strategy,
                    status=ReconciliationMatchStatus.REVIEW_REQUIRED,
                    evidence=(
                        f"Explicit MANY_TO_MANY group ({len(s_grp)}x{len(t_grp)}); "
                        "flagged for review."
                    ),
                )
            )
        else:
            entries.append(
                RecordMatchEntry(
                    source_refs=s_refs,
                    target_refs=t_refs,
                    candidate_refs=t_refs,
                    matching_keys=key,
                    matching_method=definition.matching_strategy,
                    status=ReconciliationMatchStatus.AMBIGUOUS_MATCH,
                    evidence=(
                        f"Multiple source ({len(s_grp)}) and target ({len(t_grp)}) rows "
                        f"share key under {card.value}; refusing arbitrary pairing."
                    ),
                )
            )
    return tuple(entries)


def _match_date_tolerant(
    source_rows: Sequence[Mapping[str, Any]],
    target_rows: Sequence[Mapping[str, Any]],
    definition: ReconciliationDefinition,
    source_prefix: str,
    target_prefix: str,
) -> tuple[RecordMatchEntry, ...]:
    """Sorted-index date-window matching (avoids O(N*M) Cartesian scan)."""
    s_col = definition.source_keys[0]
    t_col = definition.target_keys[0]
    tol = definition.date_match_tolerance_days

    tgt_sorted: list[tuple[date, int, Mapping[str, Any]]] = []
    entries: list[RecordMatchEntry] = []
    for idx, row in enumerate(target_rows, start=1):
        d = _parse_date(row.get(t_col))
        if d is None:
            entries.append(
                RecordMatchEntry(
                    source_refs=(),
                    target_refs=(_row_ref(target_prefix, row, idx),),
                    candidate_refs=(),
                    matching_keys=(),
                    matching_method=MatchingStrategy.DATE_TOLERANT,
                    status=ReconciliationMatchStatus.INVALID_RECORD,
                    evidence="Invalid target date key.",
                )
            )
            continue
        tgt_sorted.append((d, idx, row))
    tgt_sorted.sort(key=lambda item: (item[0], item[1]))
    tgt_dates = [item[0].toordinal() for item in tgt_sorted]
    matched_tgt: set[int] = set()

    for s_idx, s_row in enumerate(source_rows, start=1):
        sd = _parse_date(s_row.get(s_col))
        s_ref = _row_ref(source_prefix, s_row, s_idx)
        if sd is None:
            entries.append(
                RecordMatchEntry(
                    source_refs=(s_ref,),
                    target_refs=(),
                    candidate_refs=(),
                    matching_keys=(),
                    matching_method=MatchingStrategy.DATE_TOLERANT,
                    status=ReconciliationMatchStatus.INVALID_RECORD,
                    evidence="Invalid source date key.",
                )
            )
            continue
        lo = bisect.bisect_left(tgt_dates, sd.toordinal() - tol)
        hi = bisect.bisect_right(tgt_dates, sd.toordinal() + tol)
        cands = tgt_sorted[lo:hi]
        if not cands:
            entries.append(
                RecordMatchEntry(
                    source_refs=(s_ref,),
                    target_refs=(),
                    candidate_refs=(),
                    matching_keys=(sd.isoformat(),),
                    matching_method=MatchingStrategy.DATE_TOLERANT,
                    status=ReconciliationMatchStatus.UNMATCHED_SOURCE,
                    evidence=f"No target date within +/-{tol}d.",
                )
            )
        elif len(cands) == 1:
            td, t_idx, t_row = cands[0]
            matched_tgt.add(t_idx)
            outcomes, st = _compare_pair(s_row, t_row, definition)
            if td != sd and st is ReconciliationMatchStatus.EXACT_MATCH:
                st = ReconciliationMatchStatus.MATCHED_WITH_VARIANCE
            entries.append(
                RecordMatchEntry(
                    source_refs=(s_ref,),
                    target_refs=(_row_ref(target_prefix, t_row, t_idx),),
                    candidate_refs=(),
                    matching_keys=(sd.isoformat(), td.isoformat()),
                    matching_method=MatchingStrategy.DATE_TOLERANT,
                    status=st,
                    field_outcomes=outcomes,
                    tolerance_applied=f"{tol}:DAYS",
                    evidence=f"Matched date delta={(sd - td).days}d.",
                )
            )
        else:
            cand_refs = tuple(_row_ref(target_prefix, r, i) for _td, i, r in cands)
            for _td, i, _r in cands:
                matched_tgt.add(i)
            entries.append(
                RecordMatchEntry(
                    source_refs=(s_ref,),
                    target_refs=(),
                    candidate_refs=cand_refs,
                    matching_keys=(sd.isoformat(),),
                    matching_method=MatchingStrategy.DATE_TOLERANT,
                    status=ReconciliationMatchStatus.AMBIGUOUS_MATCH,
                    tolerance_applied=f"{tol}:DAYS",
                    evidence=f"{len(cands)} target candidates within +/-{tol}d.",
                )
            )

    for td, t_idx, t_row in tgt_sorted:
        if t_idx not in matched_tgt:
            entries.append(
                RecordMatchEntry(
                    source_refs=(),
                    target_refs=(_row_ref(target_prefix, t_row, t_idx),),
                    candidate_refs=(),
                    matching_keys=(td.isoformat(),),
                    matching_method=MatchingStrategy.DATE_TOLERANT,
                    status=ReconciliationMatchStatus.UNMATCHED_TARGET,
                    evidence="Unmatched target date record.",
                )
            )
    return tuple(entries)


def _match_numeric_tolerant(
    source_rows: Sequence[Mapping[str, Any]],
    target_rows: Sequence[Mapping[str, Any]],
    definition: ReconciliationDefinition,
    source_prefix: str,
    target_prefix: str,
) -> tuple[RecordMatchEntry, ...]:
    """Sorted-index numeric tolerance matching (avoids O(N*M) Cartesian scan)."""
    s_col = definition.source_keys[0]
    t_col = definition.target_keys[0]
    tol = definition.numeric_match_tolerance

    tgt_sorted: list[tuple[Decimal, int, Mapping[str, Any]]] = []
    entries: list[RecordMatchEntry] = []
    for idx, row in enumerate(target_rows, start=1):
        val = _parse_decimal(row.get(t_col))
        if val is None:
            entries.append(
                RecordMatchEntry(
                    source_refs=(),
                    target_refs=(_row_ref(target_prefix, row, idx),),
                    candidate_refs=(),
                    matching_keys=(),
                    matching_method=MatchingStrategy.NUMERIC_TOLERANT,
                    status=ReconciliationMatchStatus.INVALID_RECORD,
                    evidence="Invalid target numeric key.",
                )
            )
            continue
        tgt_sorted.append((val, idx, row))
    tgt_sorted.sort(key=lambda item: (item[0], item[1]))
    tgt_vals = [item[0] for item in tgt_sorted]
    matched_tgt: set[int] = set()

    for s_idx, s_row in enumerate(source_rows, start=1):
        sv = _parse_decimal(s_row.get(s_col))
        s_ref = _row_ref(source_prefix, s_row, s_idx)
        if sv is None:
            entries.append(
                RecordMatchEntry(
                    source_refs=(s_ref,),
                    target_refs=(),
                    candidate_refs=(),
                    matching_keys=(),
                    matching_method=MatchingStrategy.NUMERIC_TOLERANT,
                    status=ReconciliationMatchStatus.INVALID_RECORD,
                    evidence="Invalid source numeric key.",
                )
            )
            continue
        lo = bisect.bisect_left(tgt_vals, sv - tol)
        hi = bisect.bisect_right(tgt_vals, sv + tol)
        cands = tgt_sorted[lo:hi]
        if not cands:
            entries.append(
                RecordMatchEntry(
                    source_refs=(s_ref,),
                    target_refs=(),
                    candidate_refs=(),
                    matching_keys=(format(sv, "f"),),
                    matching_method=MatchingStrategy.NUMERIC_TOLERANT,
                    status=ReconciliationMatchStatus.UNMATCHED_SOURCE,
                    evidence=f"No target numeric key within +/-{tol}.",
                )
            )
        elif len(cands) == 1:
            tv, t_idx, t_row = cands[0]
            matched_tgt.add(t_idx)
            outcomes, st = _compare_pair(s_row, t_row, definition)
            if tv != sv and st is ReconciliationMatchStatus.EXACT_MATCH:
                st = ReconciliationMatchStatus.MATCHED_WITH_VARIANCE
            entries.append(
                RecordMatchEntry(
                    source_refs=(s_ref,),
                    target_refs=(_row_ref(target_prefix, t_row, t_idx),),
                    candidate_refs=(),
                    matching_keys=(format(sv, "f"), format(tv, "f")),
                    matching_method=MatchingStrategy.NUMERIC_TOLERANT,
                    status=st,
                    field_outcomes=outcomes,
                    tolerance_applied=f"{tol}:ABSOLUTE",
                    evidence=f"Matched numeric delta={format(sv - tv, 'f')}.",
                )
            )
        else:
            cand_refs = tuple(_row_ref(target_prefix, r, i) for _tv, i, r in cands)
            for _tv, i, _r in cands:
                matched_tgt.add(i)
            entries.append(
                RecordMatchEntry(
                    source_refs=(s_ref,),
                    target_refs=(),
                    candidate_refs=cand_refs,
                    matching_keys=(format(sv, "f"),),
                    matching_method=MatchingStrategy.NUMERIC_TOLERANT,
                    status=ReconciliationMatchStatus.AMBIGUOUS_MATCH,
                    tolerance_applied=f"{tol}:ABSOLUTE",
                    evidence=f"{len(cands)} target candidates within +/-{tol}.",
                )
            )

    for tv, t_idx, t_row in tgt_sorted:
        if t_idx not in matched_tgt:
            entries.append(
                RecordMatchEntry(
                    source_refs=(),
                    target_refs=(_row_ref(target_prefix, t_row, t_idx),),
                    candidate_refs=(),
                    matching_keys=(format(tv, "f"),),
                    matching_method=MatchingStrategy.NUMERIC_TOLERANT,
                    status=ReconciliationMatchStatus.UNMATCHED_TARGET,
                    evidence="Unmatched target numeric record.",
                )
            )
    return tuple(entries)


def analyze_duplicates(
    rows: Sequence[Mapping[str, Any]],
    *,
    dataset_id: str,
    business_key_fields: tuple[str, ...] = (),
    conflict_check_fields: tuple[str, ...] = (),
    legitimate_repeat_fields: tuple[str, ...] = (),
) -> DeduplicationResult:
    """Reuse E6 deduplicate_records() directly (zero duplicate dedup logic)."""
    src_records = tuple(
        SourceRecord(
            record_id=f"{dataset_id}:r{idx}",
            source_dataset_id=dataset_id,
            source_file_id=str(row.get("_source_file_id", dataset_id)),
            source_worksheet=str(row.get("_source_worksheet", "")),
            source_row_number=idx,
            values={str(k): "" if v is None else str(v) for k, v in row.items()},
        )
        for idx, row in enumerate(rows, start=1)
    )
    cfg = DeduplicationConfig(
        rule_id=f"rbi6_dedup_{dataset_id}",
        rule_version="1.0.0",
        business_key_fields=business_key_fields,
        conflict_check_fields=conflict_check_fields,
        legitimate_repeat_fields=legitimate_repeat_fields,
        allow_auto_exclude_exact=False,
        allow_auto_merge_exact=False,
    )
    return deduplicate_records(src_records, cfg)
