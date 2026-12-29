"""Schema drift detection & classification against approved mapping profiles (ISM §10).

Reuses E4 `is_type_compatible` and `token_similarity_score` directly.
Never mutates approved mapping profiles; signals `requires_new_proposal=True` whenever
review or breaking drift is detected.
"""

from __future__ import annotations

from collections.abc import Sequence

from workora_engine.schema.ism.models import (
    ColumnDiscoveryRecord,
    IsmDriftClassification,
    IsmDriftReport,
    MappingDriftFinding,
    MappingProfile,
)
from workora_engine.schema.mapping import is_type_compatible, token_similarity_score
from workora_engine.schema.models import DatasetSchema, InferredDataType

_SEVERITY_RANK: dict[IsmDriftClassification, int] = {
    IsmDriftClassification.NO_CHANGE: 0,
    IsmDriftClassification.MINOR_CHANGE: 1,
    IsmDriftClassification.REVIEW_REQUIRED: 2,
    IsmDriftClassification.BREAKING_CHANGE: 3,
}


def _worst(
    current: IsmDriftClassification,
    candidate: IsmDriftClassification,
) -> IsmDriftClassification:
    return candidate if _SEVERITY_RANK[candidate] > _SEVERITY_RANK[current] else current


def assess_profile_drift(
    profile: MappingProfile,
    incoming_schema: DatasetSchema,
    discovery: Sequence[ColumnDiscoveryRecord],
    *,
    required_canonical_fields: frozenset[str] = frozenset(),
    rename_similarity_threshold: float = 0.55,
) -> IsmDriftReport:
    """Compare an incoming schema & discovery snapshot against an approved MappingProfile."""
    findings: list[MappingDriftFinding] = []
    worst = IsmDriftClassification.NO_CHANGE

    # Exact fingerprint match = fast NO_CHANGE path.
    if (
        incoming_schema.fingerprint == profile.source_schema_fingerprint
        and (incoming_schema.worksheet_name or "") == profile.worksheet_name
    ):
        return IsmDriftReport(
            profile_id=profile.profile_id,
            profile_version=profile.mapping_version,
            previous_fingerprint=profile.source_schema_fingerprint,
            current_fingerprint=incoming_schema.fingerprint,
            classification=IsmDriftClassification.NO_CHANGE,
            profile_still_valid=True,
            requires_new_proposal=False,
            findings=(),
            summary="Schema matches approved mapping profile with no drift.",
        )

    # Check worksheet structure change.
    incoming_ws = incoming_schema.worksheet_name or ""
    if incoming_ws != profile.worksheet_name:
        findings.append(
            MappingDriftFinding(
                drift_type="WORKSHEET_CHANGED",
                classification=IsmDriftClassification.REVIEW_REQUIRED,
                column_name=incoming_ws or "(default)",
                previous_value=profile.worksheet_name or "(default)",
                current_value=incoming_ws or "(default)",
                message="Source worksheet name changed relative to approved profile.",
            )
        )
        worst = _worst(worst, IsmDriftClassification.REVIEW_REQUIRED)

    # Check pure column reordering (order-insensitive fingerprint matches).
    if incoming_schema.order_insensitive_fingerprint == profile.order_insensitive_fingerprint:
        findings.append(
            MappingDriftFinding(
                drift_type="COLUMN_ORDER_CHANGED",
                classification=IsmDriftClassification.MINOR_CHANGE,
                column_name="*",
                previous_value=profile.source_schema_fingerprint[:12],
                current_value=incoming_schema.fingerprint[:12],
                message="Columns were reordered; names and types remain equivalent.",
            )
        )
        worst = _worst(worst, IsmDriftClassification.MINOR_CHANGE)
        return IsmDriftReport(
            profile_id=profile.profile_id,
            profile_version=profile.mapping_version,
            previous_fingerprint=profile.source_schema_fingerprint,
            current_fingerprint=incoming_schema.fingerprint,
            classification=worst,
            profile_still_valid=True,
            requires_new_proposal=False,
            findings=tuple(findings),
            summary="Minor column reorder detected; approved profile remains valid.",
        )

    prev_cols = dict(profile.approved_mappings)
    prev_keys = set(prev_cols.keys())
    disc_by_norm = {d.normalised_name: d for d in discovery}
    curr_keys = set(disc_by_norm.keys())

    removed = sorted(prev_keys - curr_keys)
    added = sorted(curr_keys - prev_keys)

    # Pair potential renames among unmatched columns.
    rename_pairs: list[tuple[str, str]] = []
    used_added: set[str] = set()
    used_removed: set[str] = set()
    candidates: list[tuple[float, str, str]] = []
    for old_c in removed:
        for new_c in added:
            sc = token_similarity_score(old_c, new_c)
            if sc >= rename_similarity_threshold:
                candidates.append((sc, old_c, new_c))
    candidates.sort(key=lambda t: (-t[0], t[1], t[2]))
    for sc, old_c, new_c in candidates:
        if old_c in used_removed or new_c in used_added:
            continue
        used_removed.add(old_c)
        used_added.add(new_c)
        rename_pairs.append((old_c, new_c))
        findings.append(
            MappingDriftFinding(
                drift_type="RENAMED_COLUMN",
                classification=IsmDriftClassification.REVIEW_REQUIRED,
                column_name=new_c,
                previous_value=old_c,
                current_value=new_c,
                message=(
                    f"Possible renamed column '{old_c}' -> '{new_c}' "
                    f"(similarity {sc:.2f}); manual confirmation required."
                ),
            )
        )
        worst = _worst(worst, IsmDriftClassification.REVIEW_REQUIRED)

    # Unpaired removed columns.
    for old_c in removed:
        if old_c in used_removed:
            continue
        canon_target = prev_cols[old_c]
        is_req = canon_target in required_canonical_fields
        sev = (
            IsmDriftClassification.BREAKING_CHANGE
            if is_req
            else IsmDriftClassification.REVIEW_REQUIRED
        )
        findings.append(
            MappingDriftFinding(
                drift_type="REMOVED_COLUMN",
                classification=sev,
                column_name=old_c,
                previous_value=canon_target,
                current_value=None,
                message=(
                    f"Previously mapped column '{old_c}' (-> '{canon_target}') is missing"
                    + (" (REQUIRED field!)." if is_req else ".")
                ),
            )
        )
        worst = _worst(worst, sev)

    # Unpaired new columns.
    for new_c in added:
        if new_c in used_added:
            continue
        findings.append(
            MappingDriftFinding(
                drift_type="NEW_COLUMN",
                classification=IsmDriftClassification.MINOR_CHANGE,
                column_name=new_c,
                previous_value=None,
                current_value=disc_by_norm[new_c].detected_type.value,
                message=f"New unmapped column '{new_c}' detected.",
            )
        )
        worst = _worst(worst, IsmDriftClassification.MINOR_CHANGE)

    # Type & value-pattern changes on common columns.
    for col_name in sorted(prev_keys & curr_keys):
        drec = disc_by_norm[col_name]
        prev_type = profile.expected_types.get(col_name, InferredDataType.UNKNOWN)
        curr_type = drec.detected_type
        if prev_type is not curr_type:
            compat = is_type_compatible(curr_type, prev_type)
            sev = (
                IsmDriftClassification.BREAKING_CHANGE
                if compat is False
                else IsmDriftClassification.REVIEW_REQUIRED
            )
            findings.append(
                MappingDriftFinding(
                    drift_type="TYPE_CHANGED",
                    classification=sev,
                    column_name=col_name,
                    previous_value=prev_type.value,
                    current_value=curr_type.value,
                    message=(
                        f"Column '{col_name}' data type changed "
                        f"{prev_type.value} -> {curr_type.value}."
                    ),
                )
            )
            worst = _worst(worst, sev)

        prev_pat = profile.value_pattern_signatures.get(col_name, "")
        curr_pat = "|".join(sorted(drec.value_patterns))
        if prev_pat and curr_pat and prev_pat != curr_pat:
            findings.append(
                MappingDriftFinding(
                    drift_type="PATTERN_CHANGED",
                    classification=IsmDriftClassification.REVIEW_REQUIRED,
                    column_name=col_name,
                    previous_value=prev_pat,
                    current_value=curr_pat,
                    message=(
                        f"Column '{col_name}' value pattern shifted "
                        f"({prev_pat} -> {curr_pat})."
                    ),
                )
            )
            worst = _worst(worst, IsmDriftClassification.REVIEW_REQUIRED)

    # Material fingerprint change with no other finding falls back to REVIEW_REQUIRED.
    if not findings and incoming_schema.fingerprint != profile.source_schema_fingerprint:
        findings.append(
            MappingDriftFinding(
                drift_type="FINGERPRINT_CHANGED",
                classification=IsmDriftClassification.REVIEW_REQUIRED,
                column_name="*",
                previous_value=profile.source_schema_fingerprint[:12],
                current_value=incoming_schema.fingerprint[:12],
                message="Material schema fingerprint changed; profile requires review.",
            )
        )
        worst = IsmDriftClassification.REVIEW_REQUIRED

    still_valid = worst in {IsmDriftClassification.NO_CHANGE, IsmDriftClassification.MINOR_CHANGE}
    return IsmDriftReport(
        profile_id=profile.profile_id,
        profile_version=profile.mapping_version,
        previous_fingerprint=profile.source_schema_fingerprint,
        current_fingerprint=incoming_schema.fingerprint,
        classification=worst,
        profile_still_valid=still_valid,
        requires_new_proposal=not still_valid,
        findings=tuple(findings),
        summary=f"Schema drift classified as {worst.value} with {len(findings)} finding(s).",
    )
