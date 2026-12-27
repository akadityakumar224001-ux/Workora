"""Cross-file schema/distribution comparison & recommendation engine for RBI-2.

Reuses E4 `compare_schemas` directly and adds distribution drift detection
(null-rate drift, numeric mean shift, date-pattern shift, category additions/removals).
Recommendations NEVER auto-apply or modify source data.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from workora_engine.core.models import utc_now
from workora_engine.core.status import ExceptionSeverity
from workora_engine.schema.comparison import compare_schemas
from workora_engine.schema.models import InferredDataType
from workora_engine.services.reporting.profiling_models import (
    ComparisonId,
    CrossFileComparisonReport,
    DatasetProfilingReport,
    DistributionShiftFinding,
    MeasurementBasis,
    PreparationOperation,
    PreparationRecommendation,
    RbiProfilingConfig,
    RecommendationId,
    RecommendationStatus,
)


def _safe_dec(val: str | None) -> Decimal | None:
    if val is None:
        return None
    try:
        d = Decimal(val)
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


def compare_dataset_profiles(
    left: DatasetProfilingReport,
    right: DatasetProfilingReport,
    *,
    config: RbiProfilingConfig | None = None,
) -> CrossFileComparisonReport:
    """Compare two RBI-2 profiling reports across schema and value distributions."""
    cfg = config if config is not None else RbiProfilingConfig()
    schema_cmp = compare_schemas(
        left.dataset_schema,
        right.dataset_schema,
        rename_similarity_threshold=cfg.rename_similarity_threshold,
    )

    left_cols = {c.normalised_name: c for c in left.columns}
    right_cols = {c.normalised_name: c for c in right.columns}
    common_names = sorted(set(left_cols) & set(right_cols))
    shifts: list[DistributionShiftFinding] = []

    for name in common_names:
        lc = left_cols[name]
        rc = right_cols[name]

        # 1. Null-rate drift check.
        l_null_pct = (lc.null_token_count / lc.rows_evaluated * 100.0) if lc.rows_evaluated else 0.0
        r_null_pct = (rc.null_token_count / rc.rows_evaluated * 100.0) if rc.rows_evaluated else 0.0
        null_delta = abs(r_null_pct - l_null_pct)
        if null_delta >= cfg.null_rate_drift_pct_threshold:
            shifts.append(
                DistributionShiftFinding(
                    column_name=name,
                    finding_type="NULL_RATE_DRIFT",
                    left_value=f"{l_null_pct:.2f}%",
                    right_value=f"{r_null_pct:.2f}%",
                    severity=ExceptionSeverity.WARNING,
                    details=f"Null rate shifted by {null_delta:.2f} percentage points.",
                )
            )

        # 2. Numeric mean shift check (only when both have valid numeric summaries).
        if lc.numeric_profile is not None and rc.numeric_profile is not None:
            lm = _safe_dec(lc.numeric_profile.mean)
            rm = _safe_dec(rc.numeric_profile.mean)
            if lm is not None and rm is not None and lm != 0:
                pct_shift = float(abs((rm - lm) / abs(lm)) * Decimal(100))
                if pct_shift >= cfg.distribution_mean_shift_pct_threshold:
                    shifts.append(
                        DistributionShiftFinding(
                            column_name=name,
                            finding_type="MEAN_SHIFT",
                            left_value=str(lm),
                            right_value=str(rm),
                            severity=ExceptionSeverity.WARNING,
                            details=f"Mean shifted by {pct_shift:.1f}%.",
                        )
                    )

        # 3. Date pattern drift check.
        if lc.date_profile is not None and rc.date_profile is not None:
            lp = set(lc.date_profile.recognised_patterns)
            rp = set(rc.date_profile.recognised_patterns)
            if lp and rp and lp != rp:
                shifts.append(
                    DistributionShiftFinding(
                        column_name=name,
                        finding_type="DATE_PATTERN_DRIFT",
                        left_value=",".join(sorted(lp)),
                        right_value=",".join(sorted(rp)),
                        severity=ExceptionSeverity.WARNING,
                        details="Date representation patterns differ between sources.",
                    )
                )

        # 4. Category set additions/removals across top values.
        if lc.categorical_profile is not None and rc.categorical_profile is not None:
            l_cats = {v.value for v in lc.categorical_profile.top_values}
            r_cats = {v.value for v in rc.categorical_profile.top_values}
            added = sorted(r_cats - l_cats)
            removed = sorted(l_cats - r_cats)
            if added or removed:
                shifts.append(
                    DistributionShiftFinding(
                        column_name=name,
                        finding_type="CATEGORY_DRIFT",
                        left_value=f"top={sorted(l_cats)[:5]}",
                        right_value=f"added={added[:5]}, removed={removed[:5]}",
                        severity=ExceptionSeverity.INFO,
                        details="Frequent category values changed between sources.",
                    )
                )

    schema_drift = (
        not schema_cmp.order_insensitive_match
        or bool(schema_cmp.type_conflicts)
        or bool(schema_cmp.missing_in_right)
        or bool(schema_cmp.extra_in_right)
    )
    return CrossFileComparisonReport(
        comparison_id=ComparisonId.generate(),
        left_profile_id=left.profile_id,
        right_profile_id=right.profile_id,
        left_source_id=left.source_id,
        right_source_id=right.source_id,
        compatibility_status=schema_cmp.compatibility.value,
        exact_match=schema_cmp.exact_match,
        order_insensitive_match=schema_cmp.order_insensitive_match,
        common_columns=schema_cmp.equivalent_columns,
        missing_in_right=schema_cmp.missing_in_right,
        extra_in_right=schema_cmp.extra_in_right,
        rename_candidates=schema_cmp.renamed_candidates,
        type_conflicts=schema_cmp.type_conflicts,
        distribution_shifts=tuple(shifts),
        schema_drift_detected=schema_drift,
        compared_at=utc_now(),
    )


def generate_recommendations(
    profile: DatasetProfilingReport,
    *,
    comparisons: tuple[CrossFileComparisonReport, ...] = (),
) -> tuple[PreparationRecommendation, ...]:
    """Generate explainable, approval-gated preparation recommendations (never auto-applied)."""
    recs: list[PreparationRecommendation] = []

    def _add(
        col_name: str | None,
        reason: str,
        evidence: str,
        action: str,
        risk: str,
        approval_required: bool,
        status: RecommendationStatus,
        op: PreparationOperation | None = None,
    ) -> None:
        recs.append(
            PreparationRecommendation(
                recommendation_id=RecommendationId.generate(),
                profile_id=profile.profile_id,
                source_id=profile.source_id,
                dataset_id=profile.dataset_id,
                column_name=col_name,
                reason=reason,
                supporting_evidence=evidence,
                suggested_action=action,
                impact_risk=risk,
                approval_required=approval_required,
                status=status,
                suggested_operation=op,
            )
        )

    if profile.blank_row_count > 0:
        _add(
            None,
            "Blank rows detected in source dataset.",
            f"blank_row_count={profile.blank_row_count} ({profile.row_measurement_basis.value})",
            "Approve removal of completely blank rows during preparation.",
            "LOW",
            True,
            RecommendationStatus.SUGGESTED,
            PreparationOperation.REMOVE_BLANK_ROWS,
        )

    if (
        profile.duplicate_row_count is not None
        and profile.duplicate_row_count > 0
        and profile.duplicate_row_basis is not MeasurementBasis.NOT_ASSESSED
    ):
        _add(
            None,
            "Duplicate rows observed in dataset.",
            f"duplicate_row_count={profile.duplicate_row_count} "
            f"({profile.duplicate_row_basis.value})",
            "Investigate whether repeated rows represent legitimate events or duplicates.",
            "MEDIUM",
            True,
            RecommendationStatus.REVIEW_REQUIRED,
        )

    for col in profile.columns:
        cname = col.original_name
        if col.is_completely_blank:
            _add(
                cname,
                "Column contains only blank/null values.",
                f"null_token_count={col.null_token_count}/{col.rows_evaluated}",
                "Confirm whether this column should be retained or removed.",
                "LOW",
                True,
                RecommendationStatus.SUGGESTED,
                PreparationOperation.REMOVE_BLANK_COLUMNS,
            )
            continue

        if col.whitespace_only_count > 0:
            _add(
                cname,
                "Whitespace-only strings detected.",
                f"whitespace_only_count={col.whitespace_only_count}",
                "Trim whitespace and review null-token handling.",
                "LOW",
                True,
                RecommendationStatus.SUGGESTED,
                PreparationOperation.TRIM_WHITESPACE,
            )

        if col.literal_null_token_count > 0:
            _add(
                cname,
                "String null tokens (e.g., 'NULL', 'N/A', 'None') present.",
                f"literal_null_token_count={col.literal_null_token_count}",
                "Approve canonical null-token normalisation before modelling.",
                "LOW",
                True,
                RecommendationStatus.SUGGESTED,
                PreparationOperation.NORMALISE_NULL_TOKENS,
            )

        if col.candidate_identifier and col.type_inference.has_leading_zeros:
            _add(
                cname,
                "Identifier-like column contains leading zeros.",
                f"inferred={col.type_inference.inferred_type.value}, has_leading_zeros=True",
                "Confirm field is an identifier and keep stored as text to preserve leading zeros.",
                "HIGH",
                True,
                RecommendationStatus.REVIEW_REQUIRED,
            )

        if col.type_inference.inferred_type is InferredDataType.CURRENCY:
            _add(
                cname,
                "Currency-like values detected; semantic currency requires confirmation.",
                f"currencies={list(col.type_inference.detected_currencies)}",
                "Confirm explicit ISO-4217 currency and business meaning (do not assume revenue).",
                "HIGH",
                True,
                RecommendationStatus.REVIEW_REQUIRED,
            )

        if col.is_mixed_type or col.type_inference.manual_confirmation_recommended:
            _add(
                cname,
                "Mixed or ambiguous column values require confirmation.",
                f"conflicting={list(col.type_inference.conflicting_evidence)[:3]}",
                "Confirm canonical data type and remediation rule for non-conforming values.",
                "MEDIUM",
                True,
                RecommendationStatus.REVIEW_REQUIRED,
            )

        if col.date_profile is not None:
            if col.date_profile.has_potential_ambiguity:
                _add(
                    cname,
                    "Ambiguous date formats detected (DD/MM vs MM/DD).",
                    f"ambiguous_count={col.date_profile.ambiguous_count}, "
                    f"patterns={list(col.date_profile.recognised_patterns)}",
                    "Supply an explicit approved input date format before standardising.",
                    "HIGH",
                    True,
                    RecommendationStatus.REVIEW_REQUIRED,
                    PreparationOperation.STANDARDISE_DATE,
                )
            elif len(col.date_profile.recognised_patterns) > 1:
                _add(
                    cname,
                    "Multiple date patterns detected in one column.",
                    f"patterns={list(col.date_profile.recognised_patterns)}",
                    "Standardise to canonical ISO-8601 date format with approved input formats.",
                    "MEDIUM",
                    True,
                    RecommendationStatus.SUGGESTED,
                    PreparationOperation.STANDARDISE_DATE,
                )

        if col.numeric_profile is not None:
            if col.numeric_profile.outlier_count > 0:
                _add(
                    cname,
                    "Candidate numeric outliers detected.",
                    f"outlier_count={col.numeric_profile.outlier_count} "
                    f"({col.numeric_profile.outlier_method.value})",
                    "Validate candidate outliers with domain owner; never auto-correct.",
                    "MEDIUM",
                    True,
                    RecommendationStatus.REVIEW_REQUIRED,
                )
            if col.numeric_profile.invalid_count > 0:
                _add(
                    cname,
                    "Invalid numeric values observed.",
                    f"invalid_count={col.numeric_profile.invalid_count}",
                    "Review non-numeric entries and approve standardisation policy.",
                    "MEDIUM",
                    True,
                    RecommendationStatus.REVIEW_REQUIRED,
                    PreparationOperation.STANDARDISE_NUMERIC,
                )

        if col.categorical_profile is not None:
            if col.categorical_profile.unexpected_case_variants > 0:
                _add(
                    cname,
                    "Inconsistent category casing variants detected.",
                    f"case_variant_groups={col.categorical_profile.unexpected_case_variants}",
                    "Review and approve canonical category mapping.",
                    "LOW",
                    True,
                    RecommendationStatus.SUGGESTED,
                    PreparationOperation.MAP_CATEGORIES,
                )

        if col.rows_evaluated > 0:
            null_pct = col.null_token_count / col.rows_evaluated * 100.0
            if null_pct >= 20.0:
                _add(
                    cname,
                    "High missing-value rate observed.",
                    f"missing_pct={null_pct:.1f}% ({col.null_token_count}/{col.rows_evaluated})",
                    "Confirm with customer whether missing values are expected or incomplete data.",
                    "MEDIUM",
                    True,
                    RecommendationStatus.REVIEW_REQUIRED,
                )

    for cmp_rep in comparisons:
        if cmp_rep.rename_candidates:
            pairs = ", ".join(f"{a} -> {b}" for a, b in cmp_rep.rename_candidates[:5])
            _add(
                None,
                "Potential renamed columns detected across sources.",
                f"comparison={cmp_rep.comparison_id.value}; candidates=[{pairs}]",
                "Review and approve column mapping explicitly; never silently merge.",
                "MEDIUM",
                True,
                RecommendationStatus.REVIEW_REQUIRED,
                PreparationOperation.APPLY_COLUMN_MAPPING,
            )
        if cmp_rep.type_conflicts:
            detail = ", ".join(
                f"{c}: {lt} vs {rt}" for c, lt, rt in cmp_rep.type_conflicts[:5]
            )
            _add(
                None,
                "Cross-file data type conflicts detected.",
                f"comparison={cmp_rep.comparison_id.value}; conflicts=[{detail}]",
                "Resolve schema conflict before combining sources.",
                "HIGH",
                True,
                RecommendationStatus.REVIEW_REQUIRED,
            )
        if cmp_rep.missing_in_right or cmp_rep.extra_in_right:
            _add(
                None,
                "Schema drift detected between reporting sources.",
                f"missing={list(cmp_rep.missing_in_right)[:5]}, "
                f"extra={list(cmp_rep.extra_in_right)[:5]}",
                "Confirm whether added/removed columns are intentional period changes.",
                "MEDIUM",
                True,
                RecommendationStatus.REVIEW_REQUIRED,
            )

    return tuple(recs)
