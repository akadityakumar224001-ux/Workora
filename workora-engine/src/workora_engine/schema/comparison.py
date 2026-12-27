"""Cross-file schema comparison and versioned schema drift detection."""

from __future__ import annotations

from collections.abc import Sequence

from workora_engine.core.exceptions import ErrorCode
from workora_engine.core.status import ExceptionSeverity
from workora_engine.schema.mapping import is_type_compatible, token_similarity_score
from workora_engine.schema.models import (
    ApprovedColumnSpec,
    ApprovedSchemaDefinition,
    CrossFileSchemaReport,
    DatasetSchema,
    DriftSeverity,
    InferredDataType,
    MappingOutcome,
    MappingReport,
    SchemaComparisonResult,
    SchemaCompatibilityStatus,
    SchemaDriftItem,
    SchemaDriftReport,
    SchemaIssue,
)


def _source_label(schema: DatasetSchema) -> str:
    return (
        f"{schema.source_filename}:{schema.worksheet_name}"
        if schema.worksheet_name
        else schema.source_filename
    )


def _find_rename_candidates(
    left_only: Sequence[str],
    right_only: Sequence[str],
    *,
    threshold: float,
) -> list[tuple[str, str]]:
    """Greedy one-to-one rename matching restricted to unmatched residual columns."""
    candidates: list[tuple[float, str, str]] = []
    for l_col in left_only:
        for r_col in right_only:
            score = token_similarity_score(l_col, r_col)
            if score >= threshold:
                candidates.append((score, l_col, r_col))
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    used_left: set[str] = set()
    used_right: set[str] = set()
    pairs: list[tuple[str, str]] = []
    for _score, l_col, r_col in candidates:
        if l_col in used_left or r_col in used_right:
            continue
        used_left.add(l_col)
        used_right.add(r_col)
        pairs.append((l_col, r_col))
    return pairs


def compare_schemas(
    left: DatasetSchema,
    right: DatasetSchema,
    *,
    rename_similarity_threshold: float = 0.55,
) -> SchemaComparisonResult:
    """Compare two discovered schemas using O(C) exact/normalised lookup plus residual matching."""
    left_map = {col.normalised_name: col for col in left.columns}
    right_map = {col.normalised_name: col for col in right.columns}
    left_keys = list(left_map.keys())
    right_keys = list(right_map.keys())
    left_set = set(left_keys)
    right_set = set(right_keys)

    common = sorted(left_set & right_set)
    missing = [k for k in left_keys if k not in right_set]
    extra = [k for k in right_keys if k not in left_set]

    reordered = tuple(
        name
        for name in common
        if left_map[name].position != right_map[name].position
    )
    type_conflicts: list[tuple[str, str, str]] = []
    for name in common:
        lt = left_map[name].inferred_type.inferred_type
        rt = right_map[name].inferred_type.inferred_type
        if lt is not rt and is_type_compatible(lt, rt) is False:
            type_conflicts.append((name, lt.value, rt.value))

    renamed_pairs = _find_rename_candidates(
        missing,
        extra,
        threshold=rename_similarity_threshold,
    )

    exact_match = left.fingerprint == right.fingerprint
    order_insensitive_match = (
        left.order_insensitive_fingerprint == right.order_insensitive_fingerprint
    )

    if exact_match:
        status = SchemaCompatibilityStatus.EXACT_MATCH
    elif order_insensitive_match:
        status = SchemaCompatibilityStatus.REORDERED_EQUIVALENT
    elif type_conflicts:
        status = SchemaCompatibilityStatus.TYPE_CONFLICT
    elif not common and not renamed_pairs:
        status = SchemaCompatibilityStatus.INCOMPATIBLE
    elif renamed_pairs and len(renamed_pairs) == max(len(missing), len(extra)):
        status = SchemaCompatibilityStatus.SIMILAR_RENAMED
    else:
        status = SchemaCompatibilityStatus.MISSING_OR_EXTRA_COLUMNS

    return SchemaComparisonResult(
        left_source=_source_label(left),
        right_source=_source_label(right),
        compatibility=status,
        exact_match=exact_match,
        order_insensitive_match=order_insensitive_match,
        equivalent_columns=tuple(common),
        renamed_candidates=tuple(renamed_pairs),
        missing_in_right=tuple(missing),
        extra_in_right=tuple(extra),
        type_conflicts=tuple(type_conflicts),
        reordered_columns=reordered,
    )


def compare_multiple_schemas(
    schemas: Sequence[DatasetSchema],
    *,
    mapping_reports: Sequence[MappingReport] | None = None,
    rename_similarity_threshold: float = 0.55,
) -> CrossFileSchemaReport:
    """Produce a consolidated schema compatibility report across multiple files/worksheets."""
    if not schemas:
        return CrossFileSchemaReport(
            sources=(),
            all_fields_union=(),
            common_fields_intersection=(),
            missing_by_source={},
            extra_by_source={},
            type_conflicts={},
            naming_variations={},
            pairwise_comparisons=(),
            unresolved_required_mappings=(),
            compatible_for_consolidation=False,
        )

    sources = tuple(_source_label(s) for s in schemas)
    report_by_source: dict[str, MappingReport] = {}
    if mapping_reports is not None:
        for rep in mapping_reports:
            key = (
                f"{rep.source_file}:{rep.worksheet_name}"
                if rep.worksheet_name
                else rep.source_file
            )
            report_by_source[key] = rep

    # Map each source column to its approved canonical name (when mapped) or normalised name.
    source_fields: dict[str, dict[str, InferredDataType]] = {}
    naming_vars: dict[str, set[str]] = {}
    for schema, label in zip(schemas, sources, strict=True):
        mapping_rep: MappingReport | None = report_by_source.get(label)
        approved_lookup: dict[str, str] = {}
        if mapping_rep is not None:
            for m in mapping_rep.mappings:
                if (
                    m.proposed_canonical_field is not None
                    and m.outcome is MappingOutcome.AUTO_APPROVED
                ):
                    approved_lookup[m.original_column] = m.proposed_canonical_field
        col_types: dict[str, InferredDataType] = {}
        for col in schema.columns:
            field_name = approved_lookup.get(col.original_name, col.normalised_name)
            col_types[field_name] = col.inferred_type.inferred_type
            naming_vars.setdefault(field_name, set()).add(col.original_name)
        source_fields[label] = col_types

    all_union = tuple(sorted({f for cols in source_fields.values() for f in cols}))
    common_intersection = tuple(
        sorted(set.intersection(*(set(cols.keys()) for cols in source_fields.values())))
    )

    missing_by_source = {
        label: tuple(sorted(set(all_union) - set(cols.keys())))
        for label, cols in source_fields.items()
    }
    common_set = set(common_intersection)
    extra_by_source = {
        label: tuple(sorted(set(cols.keys()) - common_set))
        for label, cols in source_fields.items()
    }

    type_conflicts: dict[str, tuple[str, ...]] = {}
    issues: list[SchemaIssue] = []
    for field_name in all_union:
        observed_types = sorted(
            {
                cols[field_name]
                for cols in source_fields.values()
                if field_name in cols
            },
            key=lambda t: t.value,
        )
        if len(observed_types) > 1:
            has_conflict = any(
                is_type_compatible(t1, t2) is False
                for i, t1 in enumerate(observed_types)
                for t2 in observed_types[i + 1:]
            )
            if has_conflict:
                type_conflicts[field_name] = tuple(t.value for t in observed_types)
                issues.append(
                    SchemaIssue(
                        error_code=ErrorCode.SCHEMA_INCOMPATIBLE,
                        component="schema.comparison",
                        source_reference=field_name,
                        severity=ExceptionSeverity.ERROR,
                        message=(
                            f"Field '{field_name}' has incompatible inferred types across "
                            f"datasets: {', '.join(t.value for t in observed_types)}."
                        ),
                        technical_diagnostic=(
                            f"field={field_name}, types={type_conflicts[field_name]}"
                        ),
                        processing_impact="Resolve type conflict before consolidating datasets.",
                    )
                )

    pairwise: list[SchemaComparisonResult] = []
    for i in range(len(schemas)):
        for j in range(i + 1, len(schemas)):
            pairwise.append(
                compare_schemas(
                    schemas[i],
                    schemas[j],
                    rename_similarity_threshold=rename_similarity_threshold,
                )
            )

    unresolved_req: set[str] = set()
    has_mapping_review = False
    if mapping_reports is not None:
        for rep in mapping_reports:
            unresolved_req.update(rep.required_fields_unmapped)
            if rep.conflicts or rep.review_required:
                has_mapping_review = True

    incompatible_pair = any(
        p.compatibility is SchemaCompatibilityStatus.INCOMPATIBLE for p in pairwise
    )
    compatible = (
        not type_conflicts
        and not unresolved_req
        and not has_mapping_review
        and not incompatible_pair
    )

    return CrossFileSchemaReport(
        sources=sources,
        all_fields_union=all_union,
        common_fields_intersection=common_intersection,
        missing_by_source=missing_by_source,
        extra_by_source=extra_by_source,
        type_conflicts=type_conflicts,
        naming_variations={k: tuple(sorted(v)) for k, v in sorted(naming_vars.items())},
        pairwise_comparisons=tuple(pairwise),
        unresolved_required_mappings=tuple(sorted(unresolved_req)),
        compatible_for_consolidation=compatible,
        issues=tuple(issues),
    )


def build_approved_schema(
    schema: DatasetSchema,
    *,
    approved_by: str,
    required_columns: frozenset[str] = frozenset(),
) -> ApprovedSchemaDefinition:
    """Create an immutable approved baseline snapshot from a reviewed DatasetSchema."""
    specs = tuple(
        ApprovedColumnSpec(
            normalised_name=col.normalised_name,
            original_name=col.original_name,
            expected_type=col.inferred_type.inferred_type,
            position=col.position,
            baseline_null_percentage=col.null_percentage,
            required=(col.normalised_name in required_columns),
        )
        for col in schema.columns
    )
    return ApprovedSchemaDefinition(
        schema_version=schema.schema_version,
        approved_by=approved_by,
        columns=specs,
        fingerprint=schema.fingerprint,
        order_insensitive_fingerprint=schema.order_insensitive_fingerprint,
    )


_SEVERITY_RANK: dict[DriftSeverity, int] = {
    DriftSeverity.INFORMATIONAL: 1,
    DriftSeverity.WARNING: 2,
    DriftSeverity.BREAKING: 3,
}


def detect_schema_drift(
    approved: ApprovedSchemaDefinition,
    current: DatasetSchema,
    *,
    null_rate_increase_threshold: float = 20.0,
    added_column_severity: DriftSeverity = DriftSeverity.WARNING,
    rename_similarity_threshold: float = 0.55,
) -> SchemaDriftReport:
    """Compare a discovered schema against an approved baseline without mutating the baseline."""
    base_map = {col.normalised_name: col for col in approved.columns}
    curr_map = {col.normalised_name: col for col in current.columns}

    base_names = list(base_map.keys())
    curr_names = list(curr_map.keys())
    base_set = set(base_names)
    curr_set = set(curr_names)

    removed = [name for name in base_names if name not in curr_set]
    added = [name for name in curr_names if name not in base_set]
    common = [name for name in base_names if name in curr_set]

    renamed_pairs = _find_rename_candidates(
        removed,
        added,
        threshold=rename_similarity_threshold,
    )
    renamed_from = {old for old, _new in renamed_pairs}
    renamed_to = {new for _old, new in renamed_pairs}

    items: list[SchemaDriftItem] = []
    type_changes: list[tuple[str, str, str]] = []
    reordered: list[str] = []
    null_changes: list[tuple[str, float, float]] = []

    for old_col, new_col in renamed_pairs:
        items.append(
            SchemaDriftItem(
                drift_type="COLUMN_RENAMED_CANDIDATE",
                column=new_col,
                severity=DriftSeverity.WARNING,
                detail=f"Column '{old_col}' may have been renamed to '{new_col}'.",
                previous_value=old_col,
                current_value=new_col,
            )
        )

    for name in removed:
        if name in renamed_from:
            continue
        items.append(
            SchemaDriftItem(
                drift_type="COLUMN_REMOVED",
                column=name,
                severity=DriftSeverity.BREAKING,
                detail=f"Approved column '{name}' is missing in the new dataset.",
                previous_value=name,
            )
        )

    for name in added:
        if name in renamed_to:
            continue
        items.append(
            SchemaDriftItem(
                drift_type="COLUMN_ADDED",
                column=name,
                severity=added_column_severity,
                detail=f"New column '{name}' was not present in the approved baseline.",
                current_value=name,
            )
        )

    for name in common:
        b_col = base_map[name]
        c_col = curr_map[name]
        c_type = c_col.inferred_type.inferred_type

        if c_type is not b_col.expected_type:
            compat = is_type_compatible(c_type, b_col.expected_type)
            sev = DriftSeverity.BREAKING if compat is False else DriftSeverity.WARNING
            type_changes.append((name, b_col.expected_type.value, c_type.value))
            items.append(
                SchemaDriftItem(
                    drift_type="TYPE_CHANGED",
                    column=name,
                    severity=sev,
                    detail=(
                        f"Column '{name}' type changed from {b_col.expected_type.value} "
                        f"to {c_type.value}."
                    ),
                    previous_value=b_col.expected_type.value,
                    current_value=c_type.value,
                )
            )

        if c_col.position != b_col.position:
            reordered.append(name)
            items.append(
                SchemaDriftItem(
                    drift_type="COLUMN_REORDERED",
                    column=name,
                    severity=DriftSeverity.INFORMATIONAL,
                    detail=(
                        f"Column '{name}' moved from position {b_col.position} "
                        f"to {c_col.position}."
                    ),
                    previous_value=str(b_col.position),
                    current_value=str(c_col.position),
                )
            )

        null_delta = c_col.null_percentage - b_col.baseline_null_percentage
        if null_delta >= null_rate_increase_threshold:
            null_changes.append(
                (name, round(b_col.baseline_null_percentage, 2), round(c_col.null_percentage, 2))
            )
            items.append(
                SchemaDriftItem(
                    drift_type="NULL_PATTERN_CHANGED",
                    column=name,
                    severity=DriftSeverity.WARNING,
                    detail=(
                        f"Column '{name}' null percentage increased from "
                        f"{b_col.baseline_null_percentage:.1f}% to {c_col.null_percentage:.1f}%."
                    ),
                    previous_value=f"{b_col.baseline_null_percentage:.2f}%",
                    current_value=f"{c_col.null_percentage:.2f}%",
                )
            )

    highest: DriftSeverity | None = None
    for item in items:
        if highest is None or _SEVERITY_RANK[item.severity] > _SEVERITY_RANK[highest]:
            highest = item.severity

    return SchemaDriftReport(
        baseline_version=approved.schema_version,
        current_source=_source_label(current),
        baseline_fingerprint=approved.fingerprint,
        current_fingerprint=current.fingerprint,
        added_columns=tuple(added),
        removed_columns=tuple(removed),
        renamed_columns=tuple(renamed_pairs),
        type_changes=tuple(type_changes),
        reordered_columns=tuple(reordered),
        null_pattern_changes=tuple(null_changes),
        items=tuple(items),
        highest_severity=highest,
        has_breaking_drift=(highest is DriftSeverity.BREAKING),
    )
