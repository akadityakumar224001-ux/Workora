"""Provider-independent AI-assisted semantic schema mapping interface & strict validator.

Security & Privacy guarantees:
- External AI is NEVER invoked unless `policy.allow_external_ai=True`.
- Sample values are NEVER transmitted unless `policy.authorize_sample_values_for_ai=True`
  AND the column is not flagged sensitive.
- Free-form AI output is strictly rejected; every recommendation is validated against
  allowed canonical field names, exact types, and schema rules (zero `eval`/`exec`).
- AI failures, timeouts, or invalid responses gracefully fall back to deterministic
  processing without crashing the pipeline or silently approving uncertain mappings.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.privacy.gateway import AiDataGateway
from workora_engine.privacy.models import (
    AiGatewayRequest,
    AiTaskPurpose,
    DataClassification,
    ProcessingMode,
)
from workora_engine.privacy.redaction import scrub_free_text
from workora_engine.schema.ism.models import (
    AiMappingRecommendation,
    ColumnDiscoveryRecord,
    IsmApprovalPolicy,
)
from workora_engine.schema.mapping import is_type_compatible
from workora_engine.schema.models import CanonicalFieldSpec, InferredDataType

_ALLOWED_COMPAT: frozenset[str] = frozenset({"HIGH", "MEDIUM", "LOW", "INCOMPATIBLE", "UNKNOWN"})
_ALLOWED_TYPE_COMPAT: frozenset[str] = frozenset({"COMPATIBLE", "INCOMPATIBLE", "UNKNOWN"})


@dataclass(frozen=True, slots=True)
class AiColumnContext:
    """Sanitised per-column context sent to an AI mapping provider."""

    source_column: str
    detected_type: str
    business_description: str
    value_patterns: tuple[str, ...]
    authorised_samples: tuple[str, ...]
    related_columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AiMappingRequestPayload:
    """Structured prompt/request contract sent to any AiMappingProvider."""

    source_filename: str
    worksheet_name: str
    columns: tuple[AiColumnContext, ...]
    canonical_fields: tuple[dict[str, Any], ...]
    existing_approved_mappings: Mapping[str, str]


class AiMappingProvider(Protocol):
    """Provider-independent semantic mapping adapter."""

    provider_name: str

    def recommend(self, payload: AiMappingRequestPayload) -> Sequence[Mapping[str, Any]]:
        """Return structured mapping recommendation dicts (validated strictly by ISM)."""


class NoOpAiMappingProvider:
    """Default zero-dependency offline provider returning no recommendations."""

    provider_name: str = "noop"

    def recommend(self, payload: AiMappingRequestPayload) -> Sequence[Mapping[str, Any]]:
        return ()


def build_ai_request_payload(
    *,
    source_filename: str,
    worksheet_name: str,
    discovery: Sequence[ColumnDiscoveryRecord],
    canonical_fields: Sequence[CanonicalFieldSpec],
    policy: IsmApprovalPolicy,
    business_descriptions: Mapping[str, str] | None = None,
    existing_approved_mappings: Mapping[str, str] | None = None,
) -> AiMappingRequestPayload:
    """Build a privacy-minimised AI request payload obeying policy authorisation gates."""
    descs = business_descriptions or {}
    all_names = tuple(d.original_name for d in discovery)
    col_contexts: list[AiColumnContext] = []
    for col in discovery:
        # Never transmit sample values unless explicitly authorised AND non-sensitive.
        if (
            policy.authorize_sample_values_for_ai
            and not col.is_sensitive
            and not col.samples_suppressed
        ):
            samples = col.sample_values[: policy.max_sample_values]
        else:
            samples = ()
        raw_desc = descs.get(col.original_name, "")
        clean_desc, _counts, _unc = scrub_free_text(raw_desc) if raw_desc else ("", {}, False)
        related = tuple(n for n in all_names if n != col.original_name)[:20]
        col_contexts.append(
            AiColumnContext(
                source_column=col.original_name,
                detected_type=col.detected_type.value,
                business_description=clean_desc,
                value_patterns=col.value_patterns,
                authorised_samples=samples,
                related_columns=related,
            )
        )
    canon_dicts = tuple(
        {
            "name": c.name,
            "description": c.description,
            "expected_type": c.expected_type.value if c.expected_type else "UNKNOWN",
            "required": c.required,
        }
        for c in canonical_fields
    )
    return AiMappingRequestPayload(
        source_filename=source_filename,
        worksheet_name=worksheet_name,
        columns=tuple(col_contexts),
        canonical_fields=canon_dicts,
        existing_approved_mappings=dict(existing_approved_mappings or {}),
    )


def validate_ai_response(
    raw_items: Any,
    *,
    allowed_source_columns: frozenset[str],
    canonical_specs: Mapping[str, CanonicalFieldSpec],
    source_types: Mapping[str, InferredDataType],
    provider_name: str,
) -> tuple[dict[str, AiMappingRecommendation], tuple[str, ...]]:
    """Strictly validate AI recommendation output; reject malformed or hallucinated fields."""
    if not isinstance(raw_items, (list, tuple)):
        raise ProcessingError(
            "AI mapping provider returned non-list payload.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    validated: dict[str, AiMappingRecommendation] = {}
    warnings: list[str] = []
    seen_targets: dict[str, str] = {}

    for idx, item in enumerate(raw_items):
        if not isinstance(item, Mapping):
            raise ProcessingError(
                f"AI recommendation at index {idx} is not a mapping object.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )
        src = item.get("source_column")
        if not isinstance(src, str) or src not in allowed_source_columns:
            raise ProcessingError(
                f"AI recommendation references unknown source_column: {src!r}",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )
        if src in validated:
            raise ProcessingError(
                f"AI returned duplicate recommendation for source_column: {src!r}",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )

        proposed = item.get("proposed_canonical_field")
        if proposed is not None:
            if not isinstance(proposed, str) or proposed not in canonical_specs:
                raise ProcessingError(
                    f"AI proposed unknown canonical field: {proposed!r}",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )

        alts_raw = item.get("alternative_candidates", ())
        if not isinstance(alts_raw, (list, tuple)) or any(not isinstance(a, str) for a in alts_raw):
            raise ProcessingError(
                f"AI alternative_candidates must be a list of strings for '{src}'.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )
        alts = tuple(a for a in alts_raw if a in canonical_specs and a != proposed)

        evidence_raw = item.get("supporting_evidence", ())
        if not isinstance(evidence_raw, (list, tuple)) or any(
            not isinstance(e, str) for e in evidence_raw
        ):
            raise ProcessingError(
                f"AI supporting_evidence must be a list of strings for '{src}'.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )

        conflicts_raw = item.get("potential_conflicts", ())
        if not isinstance(conflicts_raw, (list, tuple)) or any(
            not isinstance(c, str) for c in conflicts_raw
        ):
            raise ProcessingError(
                f"AI potential_conflicts must be a list of strings for '{src}'.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )

        sem = str(item.get("semantic_compatibility", "UNKNOWN")).upper()
        if sem not in _ALLOWED_COMPAT:
            warnings.append(
                f"Invalid semantic_compatibility '{sem}' for '{src}'; coerced to UNKNOWN."
            )
            sem = "UNKNOWN"
        tcompat = str(item.get("data_type_compatibility", "UNKNOWN")).upper()
        if tcompat not in _ALLOWED_TYPE_COMPAT:
            warnings.append(
                f"Invalid data_type_compatibility '{tcompat}' for '{src}'; coerced to UNKNOWN."
            )
            tcompat = "UNKNOWN"

        score = item.get("recommendation_score", item.get("calibrated_score"))
        if score is not None:
            if isinstance(score, bool) or not isinstance(score, (int, float)):
                raise ProcessingError(
                    f"AI recommendation_score must be numeric or null for '{src}'.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            if not (0.0 <= float(score) <= 1.0):
                raise ProcessingError(
                    f"AI recommendation_score out of range [0, 1] for '{src}'.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            score = round(float(score), 4)

        conflicts = list(conflicts_raw)
        if proposed is not None:
            spec = canonical_specs[proposed]
            src_type = source_types.get(src, InferredDataType.UNKNOWN)
            if spec.expected_type is not None:
                compat = is_type_compatible(src_type, spec.expected_type)
                if compat is False:
                    tcompat = "INCOMPATIBLE"
                    conflicts.append(
                        f"Data type mismatch: source '{src_type.value}' vs "
                        f"expected '{spec.expected_type.value}'."
                    )
            if proposed in seen_targets:
                msg = f"AI mapped both '{seen_targets[proposed]}' and '{src}' to '{proposed}'."
                conflicts.append(msg)
                warnings.append(msg)
            else:
                seen_targets[proposed] = src

        explanation = item.get("explanation", "")
        if not isinstance(explanation, str):
            raise ProcessingError(
                f"AI explanation must be a string for '{src}'.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )

        # AI recommendations ALWAYS require human review.
        validated[src] = AiMappingRecommendation(
            source_column=src,
            proposed_canonical_field=proposed,
            alternative_candidates=alts,
            explanation=explanation[:1000],
            supporting_evidence=tuple(e[:300] for e in evidence_raw[:10]),
            semantic_compatibility=sem,
            data_type_compatibility=tcompat,
            potential_conflicts=tuple(c[:300] for c in conflicts[:10]),
            review_required=True,
            calibrated_score=score,
            provider_name=provider_name,
        )
    return validated, tuple(warnings)


def invoke_ai_provider_safely(
    provider: AiMappingProvider | None,
    payload: AiMappingRequestPayload,
    *,
    canonical_specs: Mapping[str, CanonicalFieldSpec],
    source_types: Mapping[str, InferredDataType],
    policy: IsmApprovalPolicy,
    is_external_provider: bool = False,
    privacy_gateway: AiDataGateway | None = None,
    tenant_id: str = "",
    org_id: str | None = None,
    job_id: str | None = None,
) -> tuple[dict[str, AiMappingRecommendation], str, tuple[str, ...]]:
    """Invoke an AI mapping provider with gateway/policy gate, daemon timeout & fallback."""
    if privacy_gateway is not None:
        provider_name = (
            getattr(provider, "provider_name", "unregistered") if provider is not None else "none"
        )
        gw_resp = privacy_gateway.submit(
            AiGatewayRequest(
                tenant_id=tenant_id or "unknown",
                org_id=org_id,
                service_code="DATA_PROCESSING",
                job_id=job_id,
                correlation_id=f"ism:{payload.source_filename}",
                provider_id=provider_name,
                task_purpose=AiTaskPurpose.SCHEMA_MAPPING_SUGGESTION,
                data_categories=frozenset({"schema_metadata"}),
                classification=DataClassification.INTERNAL,
                payload_data={
                    "source_filename": payload.source_filename,
                    "worksheet_name": payload.worksheet_name,
                    "columns": [
                        {
                            "source_column": c.source_column,
                            "detected_type": c.detected_type,
                            "value_patterns": list(c.value_patterns),
                            "authorised_samples": list(c.authorised_samples),
                            "related_columns": list(c.related_columns),
                        }
                        for c in payload.columns
                    ],
                    "canonical_fields": list(payload.canonical_fields),
                },
                free_text_fields={
                    c.source_column: c.business_description for c in payload.columns
                },
                includes_sample_values=any(bool(c.authorised_samples) for c in payload.columns),
                requested_mode=(
                    ProcessingMode.AI_ASSISTED_OPT_IN
                    if policy.allow_external_ai
                    else ProcessingMode.PRIVATE_NO_EXTERNAL_AI
                ),
                timeout_seconds=policy.ai_timeout_seconds,
            )
        )
        if not gw_resp.allowed:
            return {}, "DISABLED", (f"Blocked by privacy gateway: {gw_resp.reason_code}",)
        if gw_resp.status != "ALLOWED":
            return {}, gw_resp.status, gw_resp.warnings
        allowed_cols = frozenset(c.source_column for c in payload.columns)
        try:
            recs, warnings = validate_ai_response(
                gw_resp.response_payload,
                allowed_source_columns=allowed_cols,
                canonical_specs=canonical_specs,
                source_types=source_types,
                provider_name=provider_name,
            )
        except ProcessingError as exc:
            return (
                {},
                "INVALID_RESPONSE_FALLBACK",
                (f"AI provider '{provider_name}' returned invalid schema: {exc.message}",),
            )
        return recs, "USED", (*gw_resp.warnings, *warnings)

    if provider is None or getattr(provider, "provider_name", "") == "noop":
        return {}, "DISABLED", ()
    # ADV-001: NO non-NoOp AI provider may execute outside the central AiDataGateway!
    # Caller-supplied `is_external_provider=False` can never bypass central enforcement.
    raise SecurityError(
        "Direct AI provider invocation outside the central AiDataGateway is forbidden.",
        code=ErrorCode.UNSAFE_CONFIGURATION,
        customer_message="External AI processing requires the central privacy gateway.",
    )
