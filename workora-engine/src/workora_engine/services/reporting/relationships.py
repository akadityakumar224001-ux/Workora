"""Relationship discovery, cardinality checks, and join-safety protection (RBI-3).

Prevents silent 1:N / M:N join multiplication from distorting financial totals.
Never auto-approves discovered relationships; never silently deduplicates inputs.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from workora_engine.core.exceptions import DataError, ErrorCode
from workora_engine.schema.mapping import is_type_compatible, token_similarity_score
from workora_engine.schema.models import DEFAULT_NULL_TOKENS
from workora_engine.schema.normalisation import normalise_column_name
from workora_engine.services.reporting.key_analysis import _norm_key_cell
from workora_engine.services.reporting.modelling_models import (
    AnalyticalDatasetRecord,
    JoinType,
    JoinValidationId,
    JoinValidationOutcome,
    JoinValidationReport,
    RelationshipCandidate,
    RelationshipCandidateClass,
    RelationshipCardinality,
    RelationshipDefinition,
)


def _extract_key_stats(
    rows: Sequence[Mapping[str, Any]],
    key_cols: tuple[str, ...],
    null_tokens: tuple[str, ...],
) -> tuple[Counter[tuple[str, ...]], int, int]:
    """Return `(non_null_key_counts, null_rows, duplicate_rows)`."""
    counts: Counter[tuple[str, ...]] = Counter()
    null_rows = 0
    for row in rows:
        parts: list[str] = []
        has_null = False
        for col in key_cols:
            norm_val, _lz = _norm_key_cell(row.get(col), null_tokens)
            if norm_val is None:
                has_null = True
                break
            parts.append(norm_val)
        if has_null:
            null_rows += 1
            continue
        counts[tuple(parts)] += 1
    dup_rows = sum(c - 1 for c in counts.values() if c > 1)
    return counts, null_rows, dup_rows


def determine_cardinality(
    left_counts: Counter[tuple[str, ...]],
    right_counts: Counter[tuple[str, ...]],
) -> RelationshipCardinality:
    """Determine empirical cardinality strictly from observed key uniqueness."""
    if not left_counts or not right_counts:
        return RelationshipCardinality.UNKNOWN
    left_unique = all(c == 1 for c in left_counts.values())
    right_unique = all(c == 1 for c in right_counts.values())
    if left_unique and right_unique:
        return RelationshipCardinality.ONE_TO_ONE
    if left_unique and not right_unique:
        return RelationshipCardinality.ONE_TO_MANY
    if not left_unique and right_unique:
        return RelationshipCardinality.MANY_TO_ONE
    return RelationshipCardinality.MANY_TO_MANY


def discover_relationships(
    left_ds: AnalyticalDatasetRecord,
    left_rows: Sequence[Mapping[str, Any]],
    right_ds: AnalyticalDatasetRecord,
    right_rows: Sequence[Mapping[str, Any]],
    *,
    min_name_similarity: float = 0.55,
    min_overlap_ratio: float = 0.1,
    column_aliases: Mapping[str, str] | None = None,
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
) -> tuple[RelationshipCandidate, ...]:
    """Discover candidate single-column relationships strictly with measured evidence."""
    alias_map = {
        normalise_column_name(k): normalise_column_name(v)
        for k, v in (column_aliases or {}).items()
    }
    candidates: list[RelationshipCandidate] = []
    # Pre-index non-null values per column once -> avoids O(L*R) nested row scans!
    left_idx: dict[str, tuple[Counter[tuple[str, ...]], int, int]] = {}
    right_idx: dict[str, tuple[Counter[tuple[str, ...]], int, int]] = {}

    for lcol in left_ds.columns:
        l_norm = alias_map.get(normalise_column_name(lcol.name), normalise_column_name(lcol.name))
        for rcol in right_ds.columns:
            r_norm = alias_map.get(
                normalise_column_name(rcol.name), normalise_column_name(rcol.name)
            )
            exact_name = l_norm == r_norm
            sim = 1.0 if exact_name else token_similarity_score(l_norm, r_norm)
            if not exact_name and sim < min_name_similarity:
                continue

            t_compat = is_type_compatible(lcol.inferred_type, rcol.inferred_type)
            if t_compat is False:
                candidates.append(
                    RelationshipCandidate(
                        left_dataset_id=left_ds.analytical_dataset_id,
                        right_dataset_id=right_ds.analytical_dataset_id,
                        left_keys=(lcol.original_name,),
                        right_keys=(rcol.original_name,),
                        candidate_class=RelationshipCandidateClass.INCOMPATIBLE,
                        observed_cardinality=RelationshipCardinality.UNKNOWN,
                        name_similarity=sim,
                        left_overlap_ratio=0.0,
                        right_overlap_ratio=0.0,
                        unmatched_left_count=0,
                        unmatched_right_count=0,
                        left_null_key_rows=0,
                        right_null_key_rows=0,
                        type_compatible=False,
                        evidence=(
                            f"incompatible_types:{lcol.inferred_type.value}"
                            f"_vs_{rcol.inferred_type.value}",
                        ),
                    )
                )
                continue

            if lcol.original_name not in left_idx:
                left_idx[lcol.original_name] = _extract_key_stats(
                    left_rows, (lcol.original_name,), null_tokens
                )
            if rcol.original_name not in right_idx:
                right_idx[rcol.original_name] = _extract_key_stats(
                    right_rows, (rcol.original_name,), null_tokens
                )
            lc, l_null, _ld = left_idx[lcol.original_name]
            rc, r_null, _rd = right_idx[rcol.original_name]
            l_keys = set(lc.keys())
            r_keys = set(rc.keys())
            shared = l_keys & r_keys
            if not shared:
                continue
            l_cov = len(shared) / len(l_keys) if l_keys else 0.0
            r_cov = len(shared) / len(r_keys) if r_keys else 0.0
            if max(l_cov, r_cov) < min_overlap_ratio:
                continue

            card = determine_cardinality(lc, rc)
            ev = [
                f"exact_name={exact_name}",
                f"name_similarity={sim:.3f}",
                f"left_overlap={l_cov:.3f}",
                f"right_overlap={r_cov:.3f}",
                f"observed_cardinality={card.value}",
            ]
            if card is RelationshipCardinality.MANY_TO_MANY:
                c_cls = RelationshipCandidateClass.REVIEW_REQUIRED
                ev.append("many_to_many_requires_explicit_review_or_bridge")
            elif exact_name and max(l_cov, r_cov) >= 0.9:
                c_cls = RelationshipCandidateClass.EXACT_MATCH_CANDIDATE
            elif max(l_cov, r_cov) >= 0.7:
                c_cls = RelationshipCandidateClass.HIGH_CONFIDENCE_CANDIDATE
            else:
                c_cls = RelationshipCandidateClass.POSSIBLE_RELATIONSHIP

            candidates.append(
                RelationshipCandidate(
                    left_dataset_id=left_ds.analytical_dataset_id,
                    right_dataset_id=right_ds.analytical_dataset_id,
                    left_keys=(lcol.original_name,),
                    right_keys=(rcol.original_name,),
                    candidate_class=c_cls,
                    observed_cardinality=card,
                    name_similarity=sim,
                    left_overlap_ratio=l_cov,
                    right_overlap_ratio=r_cov,
                    unmatched_left_count=len(l_keys - r_keys),
                    unmatched_right_count=len(r_keys - l_keys),
                    left_null_key_rows=l_null,
                    right_null_key_rows=r_null,
                    type_compatible=True,
                    evidence=tuple(ev),
                )
            )
    candidates.sort(
        key=lambda c: (-max(c.left_overlap_ratio, c.right_overlap_ratio), -c.name_similarity)
    )
    return tuple(candidates)


def validate_join_safety(
    relationship: RelationshipDefinition,
    left_rows: Sequence[Mapping[str, Any]],
    right_rows: Sequence[Mapping[str, Any]],
    *,
    left_types: Mapping[str, Any] | None = None,
    right_types: Mapping[str, Any] | None = None,
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
) -> JoinValidationReport:
    """Validate join cardinality, key uniqueness, type safety & row-expansion risk."""
    messages: list[str] = []
    if left_types is not None and right_types is not None:
        for lk, rk in zip(relationship.left_keys, relationship.right_keys, strict=True):
            lt = left_types.get(lk)
            rt = right_types.get(rk)
            if lt is not None and rt is not None and is_type_compatible(lt, rt) is False:
                return JoinValidationReport(
                    validation_id=JoinValidationId.generate(),
                    relationship_id=relationship.relationship_id,
                    left_row_count=len(left_rows),
                    right_row_count=len(right_rows),
                    projected_output_row_count=0,
                    matched_left_rows=0,
                    unmatched_left_rows=len(left_rows),
                    unmatched_right_keys=0,
                    left_duplicate_key_rows=0,
                    right_duplicate_key_rows=0,
                    left_null_key_rows=0,
                    right_null_key_rows=0,
                    expected_cardinality=relationship.expected_cardinality,
                    actual_cardinality=RelationshipCardinality.UNKNOWN,
                    expansion_ratio=0.0,
                    row_multiplication_detected=False,
                    outcome=JoinValidationOutcome.BLOCKED_INCOMPATIBLE_TYPES,
                    messages=(f"Incompatible key types for {lk} ({lt}) vs {rk} ({rt}).",),
                )

    lc, l_null, l_dup = _extract_key_stats(left_rows, relationship.left_keys, null_tokens)
    rc, r_null, r_dup = _extract_key_stats(right_rows, relationship.right_keys, null_tokens)
    actual_card = determine_cardinality(lc, rc)

    matched_left = 0
    unmatched_left = l_null
    projected = 0
    for key, l_cnt in lc.items():
        r_cnt = rc.get(key, 0)
        if r_cnt > 0:
            matched_left += l_cnt
            projected += l_cnt * r_cnt
        else:
            unmatched_left += l_cnt
            if relationship.join_type in {JoinType.LEFT, JoinType.FULL_RECONCILE}:
                projected += l_cnt
    if relationship.join_type in {JoinType.LEFT, JoinType.FULL_RECONCILE}:
        projected += l_null
    unmatched_right_keys = len(set(rc.keys()) - set(lc.keys()))
    if relationship.join_type is JoinType.FULL_RECONCILE:
        projected += sum(rc[k] for k in set(rc.keys()) - set(lc.keys()))

    left_total = len(left_rows)
    expansion = (projected / left_total) if left_total > 0 else 1.0
    multiplied = projected > left_total and any(
        rc.get(k, 0) > 1 for k in lc
    )

    outcome = JoinValidationOutcome.SAFE
    # 1. Many-to-many blocked unless explicit bridge strategy opted in.
    if (
        actual_card is RelationshipCardinality.MANY_TO_MANY
        and not relationship.allow_many_to_many_bridge
    ):
        outcome = JoinValidationOutcome.BLOCKED_FANOUT
        messages.append(
            "Detected MANY_TO_MANY join without approved bridge strategy; blocked to "
            "prevent silent row multiplication."
        )
    # 2. Row multiplication beyond configured threshold (e.g. duplicate dim rows!).
    elif multiplied and expansion > relationship.max_row_expansion_ratio:
        outcome = JoinValidationOutcome.BLOCKED_FANOUT
        messages.append(
            f"Join expands {left_total} left rows to {projected} rows "
            f"(factor={expansion:.3f} > max={relationship.max_row_expansion_ratio:.3f}); "
            "possible revenue/measure multiplication detected."
        )
    # 3. Declared vs actual cardinality mismatch (e.g., expected N:1 but right has duplicates!).
    elif (
        relationship.expected_cardinality
        in {RelationshipCardinality.ONE_TO_ONE, RelationshipCardinality.MANY_TO_ONE}
        and r_dup > 0
    ):
        outcome = JoinValidationOutcome.BLOCKED_CARDINALITY
        messages.append(
            f"Expected {relationship.expected_cardinality.value} but right key has "
            f"{r_dup} duplicate row(s)."
        )
    elif (
        actual_card is not RelationshipCardinality.UNKNOWN
        and relationship.expected_cardinality is not RelationshipCardinality.UNKNOWN
        and actual_card is not relationship.expected_cardinality
    ):
        if (
            relationship.expected_cardinality is RelationshipCardinality.ONE_TO_ONE
            and actual_card is not RelationshipCardinality.ONE_TO_ONE
        ):
            outcome = JoinValidationOutcome.BLOCKED_CARDINALITY
            messages.append(
                f"Expected ONE_TO_ONE but observed {actual_card.value}."
            )
        else:
            outcome = JoinValidationOutcome.REVIEW_REQUIRED
            messages.append(
                f"Expected {relationship.expected_cardinality.value} "
                f"but observed {actual_card.value}."
            )
    elif unmatched_left > 0 or l_null > 0 or r_null > 0:
        outcome = JoinValidationOutcome.SAFE_WITH_WARNINGS
        if unmatched_left > 0:
            messages.append(f"{unmatched_left} left row(s) have no matching right key.")
        if l_null > 0 or r_null > 0:
            messages.append(f"Null keys observed (left={l_null}, right={r_null}).")

    return JoinValidationReport(
        validation_id=JoinValidationId.generate(),
        relationship_id=relationship.relationship_id,
        left_row_count=left_total,
        right_row_count=len(right_rows),
        projected_output_row_count=projected,
        matched_left_rows=matched_left,
        unmatched_left_rows=unmatched_left,
        unmatched_right_keys=unmatched_right_keys,
        left_duplicate_key_rows=l_dup,
        right_duplicate_key_rows=r_dup,
        left_null_key_rows=l_null,
        right_null_key_rows=r_null,
        expected_cardinality=relationship.expected_cardinality,
        actual_cardinality=actual_card,
        expansion_ratio=expansion,
        row_multiplication_detected=multiplied,
        outcome=outcome,
        messages=tuple(messages),
    )


def validate_bridge_weights(
    bridge_rows: Sequence[Mapping[str, Any]],
    parent_key_columns: tuple[str, ...],
    weight_column: str,
    *,
    tolerance: Decimal = Decimal("0.0001"),
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
) -> tuple[bool, tuple[str, ...]]:
    """Verify M:N bridge allocation weights sum to 1.0000 per parent key (exact Decimal)."""
    sums: dict[tuple[str, ...], Decimal] = {}
    issues: list[str] = []
    for idx, row in enumerate(bridge_rows, start=1):
        parts: list[str] = []
        skip = False
        for col in parent_key_columns:
            nv, _ = _norm_key_cell(row.get(col), null_tokens)
            if nv is None:
                issues.append(f"Row {idx}: null parent key in bridge table.")
                skip = True
                break
            parts.append(nv)
        if skip:
            continue
        raw_w = row.get(weight_column)
        try:
            w = Decimal(str(raw_w).strip())
        except (InvalidOperation, ValueError):
            issues.append(f"Row {idx}: invalid Decimal weight {raw_w!r}.")
            continue
        kt = tuple(parts)
        sums[kt] = sums.get(kt, Decimal(0)) + w

    for kt, total in sorted(sums.items()):
        if abs(total - Decimal(1)) > tolerance:
            issues.append(f"Bridge key {kt} weights sum to {total}, expected 1.0.")
    return len(issues) == 0, tuple(issues)


def execute_safe_join(
    relationship: RelationshipDefinition,
    left_rows: Sequence[Mapping[str, Any]],
    right_rows: Sequence[Mapping[str, Any]],
    *,
    right_prefix: str = "dim_",
    left_types: Mapping[str, Any] | None = None,
    right_types: Mapping[str, Any] | None = None,
    null_tokens: tuple[str, ...] = DEFAULT_NULL_TOKENS,
) -> tuple[tuple[dict[str, Any], ...], JoinValidationReport]:
    """Execute a join ONLY if join-safety validation passes; never deduplicates silently."""
    report = validate_join_safety(
        relationship,
        left_rows,
        right_rows,
        left_types=left_types,
        right_types=right_types,
        null_tokens=null_tokens,
    )
    if report.outcome is JoinValidationOutcome.BLOCKED_FANOUT:
        raise DataError(
            "; ".join(report.messages) or "Unsafe join fan-out detected.",
            code=ErrorCode.JOIN_FANOUT_DETECTED,
            customer_message="Join blocked because it would multiply business records.",
        )
    if report.outcome in {
        JoinValidationOutcome.BLOCKED_CARDINALITY,
        JoinValidationOutcome.BLOCKED_INCOMPATIBLE_TYPES,
    }:
        raise DataError(
            "; ".join(report.messages) or "Join cardinality/type validation failed.",
            code=ErrorCode.JOIN_CARDINALITY_VIOLATION,
            customer_message="Join blocked due to relationship cardinality or type mismatch.",
        )

    right_lookup: dict[tuple[str, ...], list[Mapping[str, Any]]] = {}
    for row in right_rows:
        parts: list[str] = []
        valid = True
        for col in relationship.right_keys:
            nv, _ = _norm_key_cell(row.get(col), null_tokens)
            if nv is None:
                valid = False
                break
            parts.append(nv)
        if valid:
            right_lookup.setdefault(tuple(parts), []).append(row)

    joined: list[dict[str, Any]] = []
    matched_right_keys: set[tuple[str, ...]] = set()
    for lrow in left_rows:
        parts = []
        valid = True
        for col in relationship.left_keys:
            nv, _ = _norm_key_cell(lrow.get(col), null_tokens)
            if nv is None:
                valid = False
                break
            parts.append(nv)
        matches = right_lookup.get(tuple(parts), []) if valid else []
        if matches:
            matched_right_keys.add(tuple(parts))
            for rrow in matches:
                merged = dict(lrow)
                for k, v in rrow.items():
                    merged[f"{right_prefix}{k}"] = v
                merged["_join_matched"] = True
                joined.append(merged)
        elif relationship.join_type in {JoinType.LEFT, JoinType.FULL_RECONCILE}:
            merged = dict(lrow)
            merged["_join_matched"] = False
            joined.append(merged)

    if relationship.join_type is JoinType.FULL_RECONCILE:
        for rk, rrows in right_lookup.items():
            if rk in matched_right_keys:
                continue
            for rrow in rrows:
                merged = {f"{right_prefix}{k}": v for k, v in rrow.items()}
                merged["_join_matched"] = False
                joined.append(merged)

    return tuple(joined), report
