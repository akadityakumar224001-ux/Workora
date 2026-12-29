"""Enriched discovery, deterministic synonym matching & semantic safety guards (ISM §2–§3).

Reuses E4 `normalise_column_name`, `is_type_compatible`, and `token_similarity_score`
directly without duplicating core profiling/normalisation logic.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from workora_engine.schema.ism.models import (
    AiMappingRecommendation,
    ColumnDiscoveryRecord,
    IsmApprovalPolicy,
    IsmDecisionStatus,
    IsmMappingEntry,
    MappingProfile,
    new_mapping_id,
)
from workora_engine.schema.mapping import is_type_compatible, token_similarity_score
from workora_engine.schema.models import (
    DEFAULT_SENSITIVE_COLUMN_PATTERNS,
    CanonicalFieldSpec,
    ColumnProfile,
    DatasetSchema,
    InferredDataType,
    MappingMethod,
)
from workora_engine.schema.normalisation import normalise_column_name

# Curated business synonym tokens (strictly candidate hints; never unconditional auto-approvals).
_SYNONYM_GROUPS: Final[tuple[frozenset[str], ...]] = (
    frozenset({"customer", "cust", "client", "buyer"}),
    frozenset({"id", "identifier", "number", "no", "num", "code"}),
    frozenset({"invoice", "inv", "bill", "billed", "billing"}),
    frozenset({"date", "dt"}),
    frozenset({"amount", "amt", "total", "value", "val"}),
    frozenset({"vendor", "supplier", "seller"}),
    frozenset({"tax", "vat", "gst"}),
    frozenset({"quantity", "qty", "units"}),
    frozenset({"description", "desc", "narrative", "memo"}),
    frozenset({"currency", "curr", "ccy"}),
    frozenset({"reference", "ref"}),
    frozenset({"product", "item", "sku"}),
    frozenset({"region", "territory", "area"}),
)

_TOKEN_TO_CANON_SYNONYM: Final[dict[str, str]] = {
    tok: sorted(group)[0] for group in _SYNONYM_GROUPS for tok in group
}

# Strict protected concept pairs per ISM §3 & E4 §7 (must remain distinct unless approved).
_ISM_PROTECTED_PAIRS: Final[tuple[tuple[frozenset[str], frozenset[str], str], ...]] = (
    (frozenset({"gross"}), frozenset({"net"}), "gross_vs_net"),
    (
        frozenset({"invoice", "inv", "billing", "bill"}),
        frozenset({"order", "po"}),
        "invoice_vs_order",
    ),
    (
        frozenset({"customer", "cust", "client"}),
        frozenset({"account", "acct", "iban"}),
        "customer_vs_account",
    ),
    (
        frozenset({"taxable", "subtotal", "sub"}),
        frozenset({"total", "grand"}),
        "taxable_vs_total",
    ),
    (frozenset({"debit", "dr"}), frozenset({"credit", "cr"}), "debit_vs_credit"),
    (
        frozenset({"tax", "vat", "gst"}),
        frozenset({"subtotal", "net", "gross", "total"}),
        "tax_vs_subtotal_or_total",
    ),
    (
        frozenset({"invoice", "inv", "bill"}),
        frozenset({"payment", "paid", "settlement", "due"}),
        "invoice_vs_payment_or_due",
    ),
    (
        frozenset({"id", "identifier", "code", "number"}),
        frozenset({"name", "holder", "title", "label"}),
        "identifier_vs_name",
    ),
    (
        frozenset({"quantity", "qty", "units"}),
        frozenset({"price", "rate", "cost", "amount", "value", "total"}),
        "quantity_vs_amount",
    ),
)

_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LEADING_ZERO_RE: Final[re.Pattern[str]] = re.compile(r"^0\d+$")
_CURRENCY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{3}$")


@dataclass(frozen=True, slots=True)
class _RawProposal:
    col: ColumnDiscoveryRecord
    proposed: str | None
    method: MappingMethod | str
    score: float | None
    explanation: str
    evidence: tuple[str, ...]
    conflicts: tuple[str, ...]
    alternatives: tuple[str, ...]
    ai_rec: AiMappingRecommendation | None


def _is_column_sensitive(normalised_name: str, col: ColumnProfile) -> bool:
    if col.sample_values_suppressed_reason:
        return True
    return any(pat in normalised_name for pat in DEFAULT_SENSITIVE_COLUMN_PATTERNS)


def _infer_value_patterns(col: ColumnProfile) -> tuple[str, ...]:
    ti = col.inferred_type
    patterns: list[str] = []
    if ti.has_leading_zeros:
        patterns.append("LEADING_ZERO_IDENTIFIER")
    for fmt in ti.detected_date_formats[:3]:
        patterns.append(f"DATE:{fmt}")
    for cur in ti.detected_currencies[:3]:
        patterns.append(f"CURRENCY:{cur}")
    for sample in col.sample_values[:5]:
        if _ISO_DATE_RE.fullmatch(sample) and "ISO_DATE" not in patterns:
            patterns.append("ISO_DATE")
        elif _LEADING_ZERO_RE.fullmatch(sample) and "LEADING_ZERO_IDENTIFIER" not in patterns:
            patterns.append("LEADING_ZERO_IDENTIFIER")
        elif _CURRENCY_RE.fullmatch(sample) and "ISO_CURRENCY_CODE" not in patterns:
            patterns.append("ISO_CURRENCY_CODE")
    if ti.inferred_type is InferredDataType.DECIMAL:
        patterns.append("DECIMAL_NUMERIC")
    elif ti.inferred_type is InferredDataType.INTEGER:
        patterns.append("INTEGER_NUMERIC")
    elif ti.inferred_type is InferredDataType.PERCENTAGE:
        patterns.append("PERCENTAGE")
    return tuple(dict.fromkeys(patterns))


def build_discovery_records(
    schema: DatasetSchema,
    *,
    policy: IsmApprovalPolicy,
) -> tuple[ColumnDiscoveryRecord, ...]:
    """Build enriched ISM ColumnDiscoveryRecord snapshots from an E4 DatasetSchema."""
    records: list[ColumnDiscoveryRecord] = []
    for col in schema.columns:
        ti = col.inferred_type
        is_sens = _is_column_sensitive(col.normalised_name, col)
        suppress = is_sens or not policy.authorize_sample_values_in_workbook
        samples = () if suppress else col.sample_values[: policy.max_sample_values]
        lengths = [len(s) for s in col.sample_values if s]
        min_len = min(lengths) if lengths else None
        max_len = max(lengths) if lengths else None
        avg_len = round(sum(lengths) / len(lengths), 2) if lengths else None
        num_sum = (
            {
                "min": str(col.numeric_summary.minimum),
                "max": str(col.numeric_summary.maximum),
                "mean": str(col.numeric_summary.mean),
            }
            if col.numeric_summary is not None
            else None
        )
        records.append(
            ColumnDiscoveryRecord(
                source_filename=schema.source_filename,
                worksheet_name=schema.worksheet_name or "",
                schema_fingerprint=schema.fingerprint,
                original_name=col.original_name,
                normalised_name=col.normalised_name,
                position=col.position,
                detected_type=ti.inferred_type,
                type_distribution={str(k): int(v) for k, v in ti.type_counts.items()},
                null_percent=round(float(col.null_percentage), 2),
                empty_percent=(100.0 if col.is_empty else 0.0),
                distinct_count=col.distinct_count,
                value_patterns=_infer_value_patterns(col),
                sample_values=samples,
                samples_suppressed=suppress,
                min_length=min_len,
                max_length=max_len,
                avg_length=avg_len,
                numeric_summary=num_sum,
                date_formats=ti.detected_date_formats,
                is_sensitive=is_sens,
                has_leading_zeros=ti.has_leading_zeros,
            )
        )
    return tuple(records)


def _norm_tokens(text: str) -> frozenset[str]:
    return frozenset(t for t in normalise_column_name(text).split("_") if t)


def _synonym_tokens(text: str) -> frozenset[str]:
    return frozenset(_TOKEN_TO_CANON_SYNONYM.get(t, t) for t in _norm_tokens(text))


def check_ism_protected_conflict(
    source_column: str,
    target_spec: CanonicalFieldSpec,
) -> str | None:
    """Block silent equivalence between opposing business concepts."""
    src_toks = _norm_tokens(source_column)
    tgt_toks = _norm_tokens(target_spec.name)
    for grp_a, grp_b, label in _ISM_PROTECTED_PAIRS:
        src_a = bool(src_toks & grp_a)
        src_b = bool(src_toks & grp_b)
        tgt_a = bool(tgt_toks & grp_a)
        tgt_b = bool(tgt_toks & grp_b)
        if (src_a and not src_b and tgt_b and not tgt_a) or (
            src_b and not src_a and tgt_a and not tgt_b
        ):
            return f"Protected semantic conflict: {label}"
    src_norm = normalise_column_name(source_column)
    for forbidden in target_spec.forbidden_conflicts:
        if normalise_column_name(forbidden) == src_norm:
            return f"Explicit forbidden conflict with '{target_spec.name}'."
    return None


def _is_sensitive_or_financial(field_name: str, policy: IsmApprovalPolicy) -> tuple[bool, bool]:
    toks = _norm_tokens(field_name)
    is_fin = bool(toks & frozenset(t.lower() for t in policy.financial_field_tokens))
    is_cust = field_name in set(policy.customer_specific_fields)
    return is_fin, is_cust


def _synonym_similarity(source_norm: str, target_norm: str) -> float:
    s_syn = _synonym_tokens(source_norm)
    t_syn = _synonym_tokens(target_norm)
    if not s_syn or not t_syn:
        return 0.0
    syn_jaccard = len(s_syn & t_syn) / len(s_syn | t_syn)
    base_score = token_similarity_score(source_norm, target_norm)
    return round(max(syn_jaccard, base_score, 0.7 * syn_jaccard + 0.3 * base_score), 4)


def run_deterministic_and_ai_matching(
    *,
    schema: DatasetSchema,
    discovery: Sequence[ColumnDiscoveryRecord],
    canonical_fields: Sequence[CanonicalFieldSpec],
    policy: IsmApprovalPolicy,
    approved_profile: MappingProfile | None = None,
    profile_is_compatible: bool = False,
    ai_recommendations: Mapping[str, AiMappingRecommendation] | None = None,
) -> tuple[IsmMappingEntry, ...]:
    """Combine deterministic signals, optional approved profile, and optional AI hints."""
    ai_map = ai_recommendations or {}
    canon_by_name: dict[str, CanonicalFieldSpec] = {c.name: c for c in canonical_fields}
    canon_by_norm: dict[str, CanonicalFieldSpec] = {
        normalise_column_name(c.name): c for c in canonical_fields
    }
    alias_owner: dict[str, CanonicalFieldSpec] = {}
    for spec in canonical_fields:
        for alias in spec.aliases:
            an = normalise_column_name(alias)
            if an not in alias_owner:
                alias_owner[an] = spec

    ws = schema.worksheet_name or ""
    raw_proposals: list[_RawProposal] = []

    for col in discovery:
        orig = col.original_name
        norm = col.normalised_name
        src_type = col.detected_type
        evidence: list[str] = []
        conflicts: list[str] = []
        proposed: str | None = None
        method: MappingMethod | str = MappingMethod.NONE
        score: float | None = None
        explanation = "No matching canonical field found."
        alternatives: list[str] = []
        ai_rec = ai_map.get(orig)

        if (
            profile_is_compatible
            and approved_profile is not None
            and norm in approved_profile.approved_mappings
            and approved_profile.approved_mappings[norm] in canon_by_name
        ):
            proposed = approved_profile.approved_mappings[norm]
            method = "APPROVED_PROFILE"
            score = 1.0
            explanation = (
                f"Reused from approved mapping profile "
                f"'{approved_profile.profile_id}' v{approved_profile.mapping_version}."
            )
            evidence.append(
                f"profile:{approved_profile.profile_id}@v{approved_profile.mapping_version}"
            )
        elif orig in canon_by_name:
            proposed = orig
            method = MappingMethod.EXACT
            score = 1.0
            explanation = f"Exact column-name match with canonical field '{orig}'."
            evidence.append("exact_name_match")
        elif norm in canon_by_norm:
            spec = canon_by_norm[norm]
            proposed = spec.name
            method = MappingMethod.NORMALISED
            score = 0.98
            explanation = f"Normalised name '{norm}' matches canonical field '{spec.name}'."
            evidence.append(f"normalised_match:{norm}")
        elif norm in alias_owner:
            spec = alias_owner[norm]
            proposed = spec.name
            method = MappingMethod.CONFIGURED_ALIAS
            score = 0.95
            explanation = f"Configured alias '{orig}' maps to canonical field '{spec.name}'."
            evidence.append(f"configured_alias:{norm}")
        else:
            scored: list[tuple[float, CanonicalFieldSpec, str | None]] = []
            for spec in canonical_fields:
                guard = check_ism_protected_conflict(orig, spec)
                sim = _synonym_similarity(norm, normalise_column_name(spec.name))
                note: str | None = None
                if spec.expected_type is not None:
                    tc = is_type_compatible(src_type, spec.expected_type)
                    if tc is False:
                        sim = round(max(0.0, sim - 0.15), 4)
                        note = f"type_mismatch:{src_type.value}"
                if sim >= policy.synonym_review_threshold:
                    scored.append((sim, spec, guard or note))
            scored.sort(key=lambda t: (-t[0], t[1].name))
            non_conflicting = [t for t in scored if not (t[2] and "conflict" in t[2].lower())]
            if non_conflicting:
                best_sim, best_spec, _ = non_conflicting[0]
                proposed = best_spec.name
                method = MappingMethod.TOKEN_SIMILARITY
                score = best_sim
                explanation = (
                    f"Token/synonym candidate match '{orig}' -> '{best_spec.name}' "
                    f"(heuristic score {best_sim:.2f}; requires review)."
                )
                evidence.append(f"synonym_similarity:{best_sim:.2f}")
                alternatives = [
                    s[1].name for s in non_conflicting[1:1 + policy.max_alternatives]
                ]
            elif scored:
                conflicts.append(str(scored[0][2]))
                alternatives = [s[1].name for s in scored[: policy.max_alternatives]]
                explanation = f"Candidate '{scored[0][1].name}' blocked: {scored[0][2]}"

        if ai_rec is not None:
            if proposed is None and ai_rec.proposed_canonical_field is not None:
                ai_spec = canon_by_name[ai_rec.proposed_canonical_field]
                guard = check_ism_protected_conflict(orig, ai_spec)
                if guard:
                    conflicts.append(guard)
                    explanation = f"AI suggestion '{ai_spec.name}' blocked: {guard}"
                else:
                    proposed = ai_spec.name
                    method = MappingMethod.SEMANTIC_SIMILARITY
                    score = ai_rec.calibrated_score
                    explanation = ai_rec.explanation or f"AI recommended '{ai_spec.name}'."
                    evidence.extend(ai_rec.supporting_evidence)
                    conflicts.extend(ai_rec.potential_conflicts)
                    alternatives = list(
                        dict.fromkeys([*alternatives, *ai_rec.alternative_candidates])
                    )[: policy.max_alternatives]
            elif proposed is not None and ai_rec.proposed_canonical_field not in (None, proposed):
                alt_cand = ai_rec.proposed_canonical_field
                if alt_cand is not None:
                    alternatives = list(dict.fromkeys([alt_cand, *alternatives]))[
                        :policy.max_alternatives
                    ]
                if ai_rec.potential_conflicts:
                    conflicts.extend(ai_rec.potential_conflicts)

        raw_proposals.append(
            _RawProposal(
                col=col,
                proposed=proposed,
                method=method,
                score=score,
                explanation=explanation,
                evidence=tuple(dict.fromkeys(evidence)),
                conflicts=tuple(dict.fromkeys(conflicts)),
                alternatives=tuple(a for a in alternatives if a and a != proposed),
                ai_rec=ai_rec,
            )
        )

    claim_owners: dict[str, list[str]] = {}
    for p in raw_proposals:
        if p.proposed is not None and p.method in {
            "APPROVED_PROFILE",
            MappingMethod.EXACT,
            MappingMethod.NORMALISED,
            MappingMethod.CONFIGURED_ALIAS,
        }:
            claim_owners.setdefault(p.proposed, []).append(p.col.original_name)

    entries: list[IsmMappingEntry] = []
    for p in raw_proposals:
        conflicts_list = list(p.conflicts)
        spec_opt = canon_by_name.get(p.proposed) if p.proposed is not None else None
        is_req = bool(spec_opt.required) if spec_opt is not None else False

        status: IsmDecisionStatus
        reason: str
        if p.proposed is None or spec_opt is None:
            status = IsmDecisionStatus.UNMAPPED
            reason = (
                "No compatible canonical field matched."
                if not conflicts_list
                else conflicts_list[0]
            )
        else:
            guard = check_ism_protected_conflict(p.col.original_name, spec_opt)
            if guard and guard not in conflicts_list:
                conflicts_list.append(guard)
            dup_owners = claim_owners.get(p.proposed, [])
            if len(dup_owners) > 1:
                conflicts_list.append(
                    f"Duplicate mapping conflict: {dup_owners} all map to '{p.proposed}'."
                )

            exp_t = spec_opt.expected_type
            type_compat = is_type_compatible(p.col.detected_type, exp_t) if exp_t else None
            is_fin, is_cust = _is_sensitive_or_financial(p.proposed, policy)

            if type_compat is False and exp_t is not None:
                status = IsmDecisionStatus.INCOMPATIBLE
                reason = (
                    f"Source data type '{p.col.detected_type.value}' is incompatible with "
                    f"expected type '{exp_t.value}'."
                )
            elif conflicts_list:
                status = IsmDecisionStatus.REVIEW_REQUIRED
                reason = "; ".join(conflicts_list)
            elif (
                is_fin
                and policy.require_review_for_financial_fields
                and p.method != "APPROVED_PROFILE"
            ):
                status = IsmDecisionStatus.REVIEW_REQUIRED
                reason = "Financial field requires explicit approval per policy."
            elif (
                is_cust
                and policy.require_review_for_customer_specific_fields
                and p.method != "APPROVED_PROFILE"
            ):
                status = IsmDecisionStatus.REVIEW_REQUIRED
                reason = "Customer-specific field requires explicit approval per policy."
            elif p.method == "APPROVED_PROFILE" and policy.allow_auto_approve_profile_reuse:
                status = IsmDecisionStatus.AUTO_APPROVED
                reason = "Auto-approved via compatible previously approved mapping profile."
            elif p.method is MappingMethod.EXACT and policy.allow_auto_approve_exact:
                status = IsmDecisionStatus.AUTO_APPROVED
                reason = "Auto-approved via unambiguous exact column-name match."
            elif p.method is MappingMethod.NORMALISED and policy.allow_auto_approve_normalised:
                status = IsmDecisionStatus.AUTO_APPROVED
                reason = "Auto-approved via unambiguous normalised column-name match."
            elif p.method is MappingMethod.CONFIGURED_ALIAS and policy.allow_auto_approve_alias:
                status = IsmDecisionStatus.AUTO_APPROVED
                reason = "Auto-approved via unambiguous configured alias match."
            elif p.method is MappingMethod.TOKEN_SIMILARITY and policy.allow_auto_approve_synonyms:
                status = IsmDecisionStatus.AUTO_APPROVED
                reason = "Auto-approved via synonym match permitted by policy."
            elif p.method is MappingMethod.SEMANTIC_SIMILARITY:
                status = IsmDecisionStatus.REVIEW_REQUIRED
                reason = "AI-assisted recommendation always requires explicit human approval."
            else:
                status = IsmDecisionStatus.REVIEW_REQUIRED
                reason = "Match requires customer or operator confirmation per policy."

        entry = IsmMappingEntry(
            mapping_id=new_mapping_id(),
            source_filename=p.col.source_filename,
            worksheet_name=ws,
            original_column=p.col.original_name,
            normalised_column=p.col.normalised_name,
            detected_type=p.col.detected_type,
            sample_values=p.col.sample_values,
            suggested_canonical_field=p.proposed,
            alternative_suggestions=p.alternatives,
            method=p.method,
            explanation=p.explanation,
            supporting_evidence=p.evidence,
            conflicts=tuple(dict.fromkeys(conflicts_list)),
            status=status,
            decision_reason=reason,
            is_required=is_req,
            recommendation_score=p.score,
            ai_recommendation=p.ai_rec,
        )
        entries.append(
            IsmMappingEntry(
                mapping_id=entry.mapping_id,
                source_filename=entry.source_filename,
                worksheet_name=entry.worksheet_name,
                original_column=entry.original_column,
                normalised_column=entry.normalised_column,
                detected_type=entry.detected_type,
                sample_values=entry.sample_values,
                suggested_canonical_field=entry.suggested_canonical_field,
                alternative_suggestions=entry.alternative_suggestions,
                method=entry.method,
                explanation=entry.explanation,
                supporting_evidence=entry.supporting_evidence,
                conflicts=entry.conflicts,
                status=entry.status,
                decision_reason=entry.decision_reason,
                is_required=entry.is_required,
                recommendation_score=entry.recommendation_score,
                ai_recommendation=entry.ai_recommendation,
                reference_checksum=entry.compute_reference_checksum(),
            )
        )
    return tuple(entries)
