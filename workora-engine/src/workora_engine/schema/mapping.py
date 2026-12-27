"""Explainable multi-signal column mapping engine with approval safety controls."""

from __future__ import annotations

from collections.abc import Mapping
from difflib import SequenceMatcher
from typing import Final, Protocol

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.status import ExceptionSeverity
from workora_engine.schema.models import (
    CanonicalFieldSpec,
    ColumnMapping,
    DatasetSchema,
    InferredDataType,
    ManualOverrideRecord,
    MappingConfidence,
    MappingMethod,
    MappingOutcome,
    MappingPolicy,
    MappingReport,
    SchemaIssue,
    generate_override_id,
)
from workora_engine.schema.normalisation import normalise_column_name

# Semantic safety guards preventing vague similarity from merging opposing business concepts.
_PROTECTED_CONCEPT_PAIRS: Final[tuple[tuple[frozenset[str], frozenset[str], str], ...]] = (
    (
        frozenset({"id", "identifier", "code", "key"}),
        frozenset({"name", "holder", "title", "label", "description"}),
        "identifier_vs_name",
    ),
    (
        frozenset({"gross"}),
        frozenset({"net"}),
        "gross_vs_net",
    ),
    (
        frozenset({"invoice", "bill", "inv"}),
        frozenset({"payment", "paid", "settlement", "due"}),
        "invoice_vs_payment_or_due",
    ),
    (
        frozenset({"quantity", "qty", "units", "count"}),
        frozenset({"price", "rate", "cost", "amount", "value", "total"}),
        "quantity_vs_price_or_amount",
    ),
    (
        frozenset({"account", "acct", "iban"}),
        frozenset({"transaction", "txn", "reference", "ref"}),
        "account_vs_transaction_reference",
    ),
    (
        frozenset({"tax", "vat", "gst"}),
        frozenset({"subtotal", "net", "gross", "total"}),
        "tax_vs_subtotal_or_total",
    ),
)

_COMPATIBLE_TYPE_MATRIX: Final[dict[InferredDataType, frozenset[InferredDataType]]] = {
    InferredDataType.TEXT: frozenset({InferredDataType.TEXT, InferredDataType.IDENTIFIER}),
    InferredDataType.IDENTIFIER: frozenset({InferredDataType.IDENTIFIER, InferredDataType.TEXT}),
    InferredDataType.INTEGER: frozenset({InferredDataType.INTEGER, InferredDataType.DECIMAL}),
    InferredDataType.DECIMAL: frozenset(
        {InferredDataType.DECIMAL, InferredDataType.INTEGER, InferredDataType.CURRENCY}
    ),
    InferredDataType.CURRENCY: frozenset({InferredDataType.CURRENCY, InferredDataType.DECIMAL}),
    InferredDataType.PERCENTAGE: frozenset(
        {InferredDataType.PERCENTAGE, InferredDataType.DECIMAL}
    ),
    InferredDataType.BOOLEAN: frozenset({InferredDataType.BOOLEAN}),
    InferredDataType.DATE: frozenset({InferredDataType.DATE, InferredDataType.DATETIME}),
    InferredDataType.DATETIME: frozenset({InferredDataType.DATETIME, InferredDataType.DATE}),
    InferredDataType.TIME: frozenset({InferredDataType.TIME}),
}


class SemanticSimilarityProvider(Protocol):
    """Optional external similarity hook (never invoked unless explicitly configured)."""

    def score(self, source_column: str, canonical_field: str) -> float:
        """Return a similarity score in [0.0, 1.0]."""


def is_type_compatible(inferred: InferredDataType, expected: InferredDataType) -> bool | None:
    """Return True if compatible, False if conflicting, None if undetermined."""
    if inferred in {InferredDataType.UNKNOWN, InferredDataType.MIXED}:
        return None
    if expected in {InferredDataType.UNKNOWN, InferredDataType.MIXED}:
        return None
    return inferred in _COMPATIBLE_TYPE_MATRIX.get(expected, frozenset({expected}))


def _tokens(normalised: str) -> frozenset[str]:
    return frozenset(tok for tok in normalised.split("_") if tok)


def _check_protected_conflict(
    source_norm: str,
    target_spec: CanonicalFieldSpec,
) -> str | None:
    src_tokens = _tokens(source_norm)
    tgt_tokens = _tokens(normalise_column_name(target_spec.name))

    for group_a, group_b, label in _PROTECTED_CONCEPT_PAIRS:
        src_has_a = bool(src_tokens & group_a)
        src_has_b = bool(src_tokens & group_b)
        tgt_has_a = bool(tgt_tokens & group_a)
        tgt_has_b = bool(tgt_tokens & group_b)
        if (src_has_a and not src_has_b and tgt_has_b and not tgt_has_a) or (
            src_has_b and not src_has_a and tgt_has_a and not tgt_has_b
        ):
            return f"Protected concept mismatch: {label}"

    for forbidden in target_spec.forbidden_conflicts:
        if normalise_column_name(forbidden) == source_norm:
            return f"Explicitly forbidden conflict with '{target_spec.name}'."
    return None


def token_similarity_score(source_norm: str, target_norm: str) -> float:
    """Blend token Jaccard similarity and normalised character SequenceMatcher ratio."""
    s_toks = _tokens(source_norm)
    t_toks = _tokens(target_norm)
    if not s_toks or not t_toks:
        return 0.0
    jaccard = len(s_toks & t_toks) / len(s_toks | t_toks)
    seq_ratio = SequenceMatcher(None, source_norm, target_norm).ratio()
    return round(0.6 * jaccard + 0.4 * seq_ratio, 4)


def validate_mapping_policy(policy: MappingPolicy) -> None:
    """Validate canonical definitions, alias collisions, thresholds, and override targets."""
    if not policy.schema_version.strip():
        raise ProcessingError(
            "MappingPolicy.schema_version must not be empty.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not (0.0 <= policy.review_token_similarity_threshold <= 1.0):
        raise ProcessingError(
            "review_token_similarity_threshold must be between 0.0 and 1.0.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not (0.0 <= policy.min_semantic_similarity_threshold <= 1.0):
        raise ProcessingError(
            "min_semantic_similarity_threshold must be between 0.0 and 1.0.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    canonical_names: set[str] = set()
    alias_owner: dict[str, str] = {}
    for spec in policy.canonical_fields:
        norm_name = normalise_column_name(spec.name)
        if not spec.name.strip() or spec.name in canonical_names:
            raise ProcessingError(
                f"Duplicate or empty canonical field name: {spec.name!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        canonical_names.add(spec.name)
        if norm_name in alias_owner and alias_owner[norm_name] != spec.name:
            raise ProcessingError(
                f"Canonical field '{spec.name}' collides with alias of '{alias_owner[norm_name]}'.",
                code=ErrorCode.MAPPING_CONFLICT,
            )
        alias_owner[norm_name] = spec.name
        for alias in spec.aliases:
            alias_norm = normalise_column_name(alias)
            if alias_norm in alias_owner and alias_owner[alias_norm] != spec.name:
                raise ProcessingError(
                    f"Alias '{alias}' conflicts between '{alias_owner[alias_norm]}' and "
                    f"'{spec.name}'.",
                    code=ErrorCode.MAPPING_CONFLICT,
                )
            alias_owner[alias_norm] = spec.name

    for key, target in policy.manual_overrides.items():
        if target not in canonical_names:
            raise ProcessingError(
                f"Manual override '{key}' points to unknown canonical field '{target}'.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )


def _find_override(
    overrides: Mapping[str, str],
    *,
    source_file: str,
    worksheet_name: str | None,
    original_col: str,
    normalised_col: str,
) -> str | None:
    ws_key = worksheet_name or ""
    candidates = (
        f"{source_file}::{ws_key}::{original_col}",
        f"{source_file}::{original_col}",
        original_col,
        normalised_col,
    )
    for key in candidates:
        if key in overrides:
            return overrides[key]
    return None


def map_schema_columns(
    schema: DatasetSchema,
    policy: MappingPolicy,
    *,
    semantic_provider: SemanticSimilarityProvider | None = None,
    approved_by: str = "policy_override",
    override_reason: str = "Configured manual override",
) -> MappingReport:
    """Map discovered columns to canonical business fields with explainable safety controls."""
    validate_mapping_policy(policy)

    spec_by_name: dict[str, CanonicalFieldSpec] = {s.name: s for s in policy.canonical_fields}
    spec_by_norm: dict[str, CanonicalFieldSpec] = {
        normalise_column_name(s.name): s for s in policy.canonical_fields
    }
    alias_lookup: dict[str, tuple[CanonicalFieldSpec, str]] = {}
    for spec in policy.canonical_fields:
        for alias in spec.aliases:
            alias_lookup[normalise_column_name(alias)] = (spec, alias)

    mappings: list[ColumnMapping] = []
    overrides_recorded: list[ManualOverrideRecord] = []
    issues: list[SchemaIssue] = []
    source_ref = (
        f"{schema.source_filename}:{schema.worksheet_name}"
        if schema.worksheet_name
        else schema.source_filename
    )

    for col in schema.columns:
        orig = col.original_name
        norm = col.normalised_name
        inferred = col.inferred_type.inferred_type
        warnings: list[str] = []
        evidence: list[str] = []
        proposed: str | None = None
        method = MappingMethod.NONE
        confidence = MappingConfidence.NONE
        outcome = MappingOutcome.UNMAPPED
        manual_record: ManualOverrideRecord | None = None

        override_target = _find_override(
            policy.manual_overrides,
            source_file=schema.source_filename,
            worksheet_name=schema.worksheet_name,
            original_col=orig,
            normalised_col=norm,
        )

        # Evaluate best automatic suggestion first so overrides can record previous_canonical_field.
        auto_target: CanonicalFieldSpec | None = None
        auto_method = MappingMethod.NONE
        auto_conf = MappingConfidence.NONE

        if orig in spec_by_name:
            auto_target = spec_by_name[orig]
            auto_method = MappingMethod.EXACT
            auto_conf = MappingConfidence.HIGH
            evidence.append(f"Exact header match with canonical field '{auto_target.name}'.")
        elif norm in spec_by_norm:
            auto_target = spec_by_norm[norm]
            auto_method = MappingMethod.NORMALISED
            auto_conf = MappingConfidence.HIGH
            evidence.append(
                f"Normalised header '{norm}' matched canonical field '{auto_target.name}'."
            )
        elif norm in alias_lookup:
            auto_target, matched_alias = alias_lookup[norm]
            auto_method = MappingMethod.CONFIGURED_ALIAS
            auto_conf = MappingConfidence.HIGH
            evidence.append(
                f"Matched configured alias '{matched_alias}' for '{auto_target.name}'."
            )
        else:
            best_score = 0.0
            best_spec: CanonicalFieldSpec | None = None
            for spec in policy.canonical_fields:
                targets = (spec.name, *spec.aliases)
                for candidate_name in targets:
                    cand_norm = normalise_column_name(candidate_name)
                    score = token_similarity_score(norm, cand_norm)
                    if score > best_score:
                        best_score = score
                        best_spec = spec
            if best_spec is not None and best_score >= policy.review_token_similarity_threshold:
                auto_target = best_spec
                auto_method = MappingMethod.TOKEN_SIMILARITY
                auto_conf = (
                    MappingConfidence.MEDIUM if best_score >= 0.75 else MappingConfidence.LOW
                )
                evidence.append(
                    f"Token similarity score {best_score:.2f} with '{best_spec.name}'."
                )
            elif semantic_provider is not None:
                sem_best = 0.0
                sem_spec: CanonicalFieldSpec | None = None
                for spec in policy.canonical_fields:
                    score = semantic_provider.score(norm, spec.name)
                    if score > sem_best:
                        sem_best = score
                        sem_spec = spec
                if sem_spec is not None and sem_best >= policy.min_semantic_similarity_threshold:
                    auto_target = sem_spec
                    auto_method = MappingMethod.SEMANTIC_SIMILARITY
                    auto_conf = MappingConfidence.LOW
                    evidence.append(
                        f"Optional semantic provider score {sem_best:.2f} with '{sem_spec.name}'."
                    )

        if override_target is not None:
            target_spec = spec_by_name[override_target]
            proposed = target_spec.name
            method = MappingMethod.MANUAL_OVERRIDE
            confidence = MappingConfidence.HIGH
            outcome = MappingOutcome.AUTO_APPROVED
            type_ok = is_type_compatible(inferred, target_spec.expected_type)
            if type_ok is False:
                warnings.append(
                    f"Manual override type mismatch: source={inferred.value}, "
                    f"expected={target_spec.expected_type.value}."
                )
            manual_record = ManualOverrideRecord(
                override_id=generate_override_id(),
                source_file=schema.source_filename,
                worksheet_name=schema.worksheet_name,
                original_column=orig,
                normalised_column=norm,
                previous_canonical_field=auto_target.name if auto_target is not None else None,
                override_canonical_field=target_spec.name,
                reason=override_reason,
                approved_by=approved_by,
            )
            overrides_recorded.append(manual_record)
            evidence.append(f"Explicit manual override to '{target_spec.name}'.")
        elif auto_target is not None:
            proposed = auto_target.name
            method = auto_method
            confidence = auto_conf
            type_ok = is_type_compatible(inferred, auto_target.expected_type)
            if type_ok is False:
                warnings.append(
                    f"Incompatible data type: source={inferred.value}, "
                    f"expected={auto_target.expected_type.value}."
                )

            concept_conflict = _check_protected_conflict(norm, auto_target)
            if concept_conflict is not None and auto_method not in {
                MappingMethod.EXACT,
                MappingMethod.NORMALISED,
                MappingMethod.CONFIGURED_ALIAS,
            }:
                warnings.append(concept_conflict)

            can_auto = (
                (auto_method is MappingMethod.EXACT and policy.auto_approve_exact)
                or (auto_method is MappingMethod.NORMALISED and policy.auto_approve_normalised)
                or (
                    auto_method is MappingMethod.CONFIGURED_ALIAS
                    and policy.auto_approve_configured_alias
                )
            )
            if (
                can_auto
                and (type_ok is not False or policy.allow_auto_approve_with_type_mismatch)
                and not col.collision_resolved
                and concept_conflict is None
            ):
                outcome = MappingOutcome.AUTO_APPROVED
            else:
                outcome = MappingOutcome.REVIEW_REQUIRED
                if col.collision_resolved:
                    warnings.append("Source header required collision resolution; review mapping.")
                if auto_method in {
                    MappingMethod.TOKEN_SIMILARITY,
                    MappingMethod.SEMANTIC_SIMILARITY,
                }:
                    warnings.append(
                        "Similarity-based suggestion always requires human review before approval."
                    )
        else:
            type_ok = None
            evidence.append("No matching canonical field met configured thresholds.")

        mappings.append(
            ColumnMapping(
                source_file=schema.source_filename,
                worksheet_name=schema.worksheet_name,
                original_column=orig,
                normalised_column=norm,
                proposed_canonical_field=proposed,
                method=method,
                evidence=tuple(evidence),
                confidence=confidence,
                type_compatible=type_ok,
                conflict_warnings=tuple(warnings),
                outcome=outcome,
                manual_override=manual_record,
            )
        )

    # Two-pass conflict detection:
    # 1. Strong matches (MANUAL_OVERRIDE, EXACT, NORMALISED, CONFIGURED_ALIAS) claim fields.
    # 2. Weak similarity guesses never hijack or conflict with already-claimed strong fields.
    strong_methods = {
        MappingMethod.MANUAL_OVERRIDE,
        MappingMethod.EXACT,
        MappingMethod.NORMALISED,
        MappingMethod.CONFIGURED_ALIAS,
    }
    strong_owners: dict[str, list[int]] = {}
    for idx, mapping in enumerate(mappings):
        if mapping.proposed_canonical_field is not None and mapping.method in strong_methods:
            strong_owners.setdefault(mapping.proposed_canonical_field, []).append(idx)

    updated_mappings = list(mappings)
    for idx, mapping in enumerate(updated_mappings):
        if (
            mapping.proposed_canonical_field is not None
            and mapping.method not in strong_methods
            and mapping.proposed_canonical_field in strong_owners
        ):
            updated_mappings[idx] = ColumnMapping(
                source_file=mapping.source_file,
                worksheet_name=mapping.worksheet_name,
                original_column=mapping.original_column,
                normalised_column=mapping.normalised_column,
                proposed_canonical_field=None,
                method=MappingMethod.NONE,
                evidence=(
                    *mapping.evidence,
                    (
                        f"Ignored weaker similarity candidate "
                        f"'{mapping.proposed_canonical_field}' because another column "
                        "matched it strongly."
                    ),
                ),
                confidence=MappingConfidence.NONE,
                type_compatible=None,
                conflict_warnings=(),
                outcome=MappingOutcome.UNMAPPED,
                manual_override=mapping.manual_override,
            )

    target_owners: dict[str, list[int]] = {}
    for idx, mapping in enumerate(updated_mappings):
        if mapping.proposed_canonical_field is not None:
            target_owners.setdefault(mapping.proposed_canonical_field, []).append(idx)

    conflicts: list[str] = []
    for canonical_name, owner_indices in sorted(target_owners.items()):
        if len(owner_indices) > 1:
            cols_desc = ", ".join(updated_mappings[i].original_column for i in owner_indices)
            msg = f"Multiple source columns mapped to '{canonical_name}': {cols_desc}."
            conflicts.append(msg)
            issues.append(
                SchemaIssue(
                    error_code=ErrorCode.MAPPING_CONFLICT,
                    component="schema.mapping",
                    source_reference=source_ref,
                    severity=ExceptionSeverity.ERROR,
                    message=msg,
                    technical_diagnostic=f"canonical={canonical_name}, count={len(owner_indices)}",
                    processing_impact="Conflicting mappings downgraded to REVIEW_REQUIRED.",
                )
            )
            for idx in owner_indices:
                existing = updated_mappings[idx]
                updated_mappings[idx] = ColumnMapping(
                    source_file=existing.source_file,
                    worksheet_name=existing.worksheet_name,
                    original_column=existing.original_column,
                    normalised_column=existing.normalised_column,
                    proposed_canonical_field=existing.proposed_canonical_field,
                    method=existing.method,
                    evidence=existing.evidence,
                    confidence=existing.confidence,
                    type_compatible=existing.type_compatible,
                    conflict_warnings=(*existing.conflict_warnings, msg),
                    outcome=MappingOutcome.REVIEW_REQUIRED,
                    manual_override=existing.manual_override,
                )

    approved_targets = {
        m.proposed_canonical_field
        for m in updated_mappings
        if m.proposed_canonical_field is not None and m.outcome is MappingOutcome.AUTO_APPROVED
    }
    required_unmapped = tuple(
        sorted(
            spec.name
            for spec in policy.canonical_fields
            if spec.required and spec.name not in approved_targets
        )
    )
    for req_name in required_unmapped:
        issues.append(
            SchemaIssue(
                error_code=ErrorCode.REQUIRED_FIELD_UNMAPPED,
                component="schema.mapping",
                source_reference=source_ref,
                severity=ExceptionSeverity.ERROR,
                message=f"Required canonical field '{req_name}' is not approved/mapped.",
                technical_diagnostic=f"required_field={req_name} missing from AUTO_APPROVED set.",
                processing_impact="Dataset cannot be auto-consolidated until resolved.",
            )
        )

    return MappingReport(
        source_file=schema.source_filename,
        worksheet_name=schema.worksheet_name,
        schema_version=policy.schema_version,
        mappings=tuple(updated_mappings),
        required_fields_unmapped=required_unmapped,
        conflicts=tuple(conflicts),
        manual_overrides=tuple(overrides_recorded),
        issues=tuple(issues),
    )


def apply_manual_override(
    report: MappingReport,
    *,
    original_column: str,
    target_canonical_field: str | None,
    approved_by: str,
    reason: str,
    policy: MappingPolicy,
    schema: DatasetSchema | None = None,
) -> MappingReport:
    """Return a new MappingReport applying one audited human override (immutable)."""
    if not approved_by.strip() or not reason.strip():
        raise ProcessingError(
            "Manual override requires non-empty 'approved_by' and 'reason'.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    spec_by_name = {s.name: s for s in policy.canonical_fields}
    if target_canonical_field is not None and target_canonical_field not in spec_by_name:
        raise ProcessingError(
            f"Unknown canonical field target: '{target_canonical_field}'.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    matched = False
    new_mappings: list[ColumnMapping] = []
    new_overrides = list(report.manual_overrides)

    for item in report.mappings:
        if item.original_column != original_column or matched:
            new_mappings.append(item)
            continue
        matched = True
        rec = ManualOverrideRecord(
            override_id=generate_override_id(),
            source_file=item.source_file,
            worksheet_name=item.worksheet_name,
            original_column=item.original_column,
            normalised_column=item.normalised_column,
            previous_canonical_field=item.proposed_canonical_field,
            override_canonical_field=target_canonical_field,
            reason=reason.strip(),
            approved_by=approved_by.strip(),
        )
        new_overrides.append(rec)
        outcome = (
            MappingOutcome.AUTO_APPROVED
            if target_canonical_field is not None
            else MappingOutcome.UNMAPPED
        )
        new_type_ok: bool | None = None
        if target_canonical_field is not None and schema is not None:
            col_match = next(
                (c for c in schema.columns if c.original_name == item.original_column), None
            )
            if col_match is not None:
                new_type_ok = is_type_compatible(
                    col_match.inferred_type.inferred_type,
                    spec_by_name[target_canonical_field].expected_type,
                )
        new_mappings.append(
            ColumnMapping(
                source_file=item.source_file,
                worksheet_name=item.worksheet_name,
                original_column=item.original_column,
                normalised_column=item.normalised_column,
                proposed_canonical_field=target_canonical_field,
                method=MappingMethod.MANUAL_OVERRIDE,
                evidence=(*item.evidence, f"Manual override by {approved_by.strip()}: {reason}."),
                confidence=MappingConfidence.HIGH,
                type_compatible=new_type_ok,
                conflict_warnings=(),
                outcome=outcome,
                manual_override=rec,
            )
        )

    if not matched:
        raise ProcessingError(
            f"Column '{original_column}' not found in mapping report.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    # Recompute conflicts; when a conflict clears down to one eligible strong match,
    # promote that sole owner back to AUTO_APPROVED.
    owners: dict[str, list[int]] = {}
    for idx, m in enumerate(new_mappings):
        if m.proposed_canonical_field is not None and m.outcome is not MappingOutcome.UNMAPPED:
            owners.setdefault(m.proposed_canonical_field, []).append(idx)

    strong_methods = {
        MappingMethod.MANUAL_OVERRIDE,
        MappingMethod.EXACT,
        MappingMethod.NORMALISED,
        MappingMethod.CONFIGURED_ALIAS,
    }
    conflicts_list: list[str] = []
    for canonical_name, owner_idxs in sorted(owners.items()):
        if len(owner_idxs) > 1:
            cols_desc = ", ".join(new_mappings[i].original_column for i in owner_idxs)
            conflicts_list.append(
                f"Multiple source columns mapped to '{canonical_name}': {cols_desc}."
            )
        else:
            only_idx = owner_idxs[0]
            only = new_mappings[only_idx]
            if (
                only.outcome is MappingOutcome.REVIEW_REQUIRED
                and only.method in strong_methods
                and only.type_compatible is not False
                and all(
                    w.startswith("Multiple source columns mapped")
                    for w in only.conflict_warnings
                )
            ):
                new_mappings[only_idx] = ColumnMapping(
                    source_file=only.source_file,
                    worksheet_name=only.worksheet_name,
                    original_column=only.original_column,
                    normalised_column=only.normalised_column,
                    proposed_canonical_field=only.proposed_canonical_field,
                    method=only.method,
                    evidence=only.evidence,
                    confidence=only.confidence,
                    type_compatible=only.type_compatible,
                    conflict_warnings=(),
                    outcome=MappingOutcome.AUTO_APPROVED,
                    manual_override=only.manual_override,
                )

    approved_set = {
        m.proposed_canonical_field
        for m in new_mappings
        if m.proposed_canonical_field is not None and m.outcome is MappingOutcome.AUTO_APPROVED
    }
    required_unmapped = tuple(
        sorted(
            spec.name
            for spec in policy.canonical_fields
            if spec.required and spec.name not in approved_set
        )
    )
    return MappingReport(
        source_file=report.source_file,
        worksheet_name=report.worksheet_name,
        schema_version=report.schema_version,
        mappings=tuple(new_mappings),
        required_fields_unmapped=required_unmapped,
        conflicts=tuple(conflicts_list),
        manual_overrides=tuple(new_overrides),
        issues=report.issues,
    )
