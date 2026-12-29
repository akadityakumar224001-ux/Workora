"""High-level orchestration & E5 consolidation integration for ISM."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import utc_now
from workora_engine.ingestion.models import FileMetadata
from workora_engine.privacy.gateway import AiDataGateway
from workora_engine.schema.ism.ai_adapter import (
    AiMappingProvider,
    build_ai_request_payload,
    invoke_ai_provider_safely,
)
from workora_engine.schema.ism.drift import assess_profile_drift
from workora_engine.schema.ism.matching import (
    build_discovery_records,
    run_deterministic_and_ai_matching,
)
from workora_engine.schema.ism.models import (
    APPROVED_DECISION_STATUSES,
    ISM_TEMPLATE_VERSION,
    ApprovalActorKind,
    IsmApprovalPolicy,
    IsmDecisionStatus,
    IsmDriftReport,
    IsmMappingEntry,
    MappingAuditEvent,
    MappingProfile,
    MappingRequest,
    ProfileLifecycleStatus,
    WorkbookImportResult,
    new_audit_id,
    new_profile_id,
    new_request_id,
)
from workora_engine.schema.ism.profiles import MappingProfileStore
from workora_engine.schema.ism.workbook import export_mapping_workbook, import_mapping_workbook
from workora_engine.schema.mapping import is_type_compatible
from workora_engine.schema.models import (
    CanonicalFieldSpec,
    ColumnMapping,
    DatasetSchema,
    ManualOverrideRecord,
    MappingConfidence,
    MappingMethod,
    MappingOutcome,
    MappingReport,
    generate_override_id,
)
from workora_engine.services.data_processing.models import ConsolidationSource

_logger = get_logger("schema.ism.service")


def _to_mapping_method(raw: MappingMethod | str) -> MappingMethod:
    if isinstance(raw, MappingMethod):
        return raw
    if raw == "APPROVED_PROFILE":
        return MappingMethod.MANUAL_OVERRIDE
    try:
        return MappingMethod(raw)
    except ValueError:
        return MappingMethod.NONE


class IntelligentSchemaMappingService:
    """Orchestrates discovery, deterministic + AI matching, approval, profiles, drift, and E5."""

    def __init__(
        self,
        *,
        profile_store: MappingProfileStore | None = None,
        ai_provider: AiMappingProvider | None = None,
        is_external_ai_provider: bool = False,
        privacy_gateway: AiDataGateway | None = None,
    ) -> None:
        self._profile_store = profile_store or MappingProfileStore()
        self._ai_provider = ai_provider
        self._is_external_ai = is_external_ai_provider
        self._privacy_gateway = privacy_gateway

    @property
    def profile_store(self) -> MappingProfileStore:
        return self._profile_store

    def build_mapping_request(
        self,
        schema: DatasetSchema,
        canonical_fields: Sequence[CanonicalFieldSpec],
        *,
        tenant_id: str,
        customer_ref: str,
        source_system: str = "",
        policy: IsmApprovalPolicy | None = None,
        business_descriptions: Mapping[str, str] | None = None,
        explicit_profile: MappingProfile | None = None,
        org_id: str | None = None,
        job_id: str | None = None,
    ) -> MappingRequest:
        """Build an explainable MappingRequest (E4, profile reuse, drift, and optional AI)."""
        eff_policy = policy or IsmApprovalPolicy()
        discovery = build_discovery_records(schema, policy=eff_policy)
        req_canon = frozenset(c.name for c in canonical_fields if c.required)
        canon_by_name = {c.name: c for c in canonical_fields}
        source_types = {d.original_name: d.detected_type for d in discovery}

        # Lookup reusable approved profile & evaluate schema drift.
        profile = explicit_profile or self._profile_store.find_compatible_approved_profile(
            tenant_id=tenant_id,
            customer_ref=customer_ref,
            source_schema_fingerprint=schema.fingerprint,
            order_insensitive_fingerprint=schema.order_insensitive_fingerprint,
            worksheet_name=schema.worksheet_name or "",
            source_system=source_system,
        )
        drift_report: IsmDriftReport | None = None
        profile_compatible = False
        if profile is not None:
            drift_report = assess_profile_drift(
                profile,
                schema,
                discovery,
                required_canonical_fields=req_canon,
            )
            profile_compatible = (
                profile.status is ProfileLifecycleStatus.APPROVED
                and drift_report.profile_still_valid
            )

        # Invoke optional AI provider safely with privacy gates & deterministic fallback.
        ai_payload = build_ai_request_payload(
            source_filename=schema.source_filename,
            worksheet_name=schema.worksheet_name or "",
            discovery=discovery,
            canonical_fields=canonical_fields,
            policy=eff_policy,
            business_descriptions=business_descriptions,
            existing_approved_mappings=(
                profile.approved_mappings if profile_compatible and profile else None
            ),
        )
        ai_recs, ai_status, ai_warnings = invoke_ai_provider_safely(
            self._ai_provider,
            ai_payload,
            canonical_specs=canon_by_name,
            source_types=source_types,
            policy=eff_policy,
            is_external_provider=self._is_external_ai,
            privacy_gateway=self._privacy_gateway,
            tenant_id=tenant_id,
            org_id=org_id,
            job_id=job_id,
        )

        entries = run_deterministic_and_ai_matching(
            schema=schema,
            discovery=discovery,
            canonical_fields=canonical_fields,
            policy=eff_policy,
            approved_profile=profile,
            profile_is_compatible=profile_compatible,
            ai_recommendations=ai_recs,
        )

        now = utc_now()
        audit_events = tuple(
            MappingAuditEvent(
                audit_id=new_audit_id(),
                mapping_id=e.mapping_id,
                timestamp=now,
                actor_kind=ApprovalActorKind.SYSTEM,
                actor_ref="ism_engine",
                previous_field=None,
                new_field=e.effective_canonical_field,
                previous_status=None,
                new_status=e.status,
                mapping_version=1,
                reason=e.decision_reason,
            )
            for e in entries
        )
        canon_dicts = tuple(
            {
                "name": c.name,
                "description": c.description,
                "expected_type": c.expected_type.value if c.expected_type else "UNKNOWN",
                "required": c.required,
                "aliases": list(c.aliases),
            }
            for c in canonical_fields
        )
        req = MappingRequest(
            request_id=new_request_id(),
            tenant_id=tenant_id,
            customer_ref=customer_ref,
            source_filename=schema.source_filename,
            worksheet_name=schema.worksheet_name or "",
            schema_fingerprint=schema.fingerprint,
            order_insensitive_fingerprint=schema.order_insensitive_fingerprint,
            template_version=ISM_TEMPLATE_VERSION,
            canonical_fields=canon_dicts,
            entries=entries,
            discovery=discovery,
            drift_report=drift_report,
            applied_profile_id=(profile.profile_id if profile_compatible and profile else None),
            applied_profile_version=(
                profile.mapping_version if profile_compatible and profile else None
            ),
            ai_status=ai_status,
            ai_warnings=ai_warnings,
            audit_log=audit_events,
        )
        _logger.info(
            "ISM mapping request built",
            extra=LogContext(
                component="ism.service",
                event_name="ism.request_built",
            ).to_extra(
                request_id=req.request_id,
                tenant_id=tenant_id,
                ai_status=ai_status,
                total_columns=len(entries),
            ),
        )
        return req

    def export_workbook(self, request: MappingRequest, output_path: Path) -> Path:
        """Export Customer Mapping Workbook (.xlsx)."""
        return export_mapping_workbook(request, output_path)

    def import_workbook(
        self,
        workbook_path: Path,
        original_request: MappingRequest,
        *,
        canonical_fields: Sequence[CanonicalFieldSpec],
        actor_ref: str,
        actor_kind: ApprovalActorKind = ApprovalActorKind.CUSTOMER,
        limits: LimitsConfig | None = None,
    ) -> WorkbookImportResult:
        """Safely validate & apply returned Customer Mapping Workbook decisions."""
        return import_mapping_workbook(
            workbook_path,
            original_request,
            canonical_fields=canonical_fields,
            actor_ref=actor_ref,
            actor_kind=actor_kind,
            limits=limits,
        )

    def record_decision(
        self,
        request: MappingRequest,
        mapping_id: str,
        *,
        actor_kind: ApprovalActorKind,
        actor_ref: str,
        decision: str,  # APPROVE | REJECT | CORRECT
        canonical_fields: Sequence[CanonicalFieldSpec],
        corrected_canonical_field: str | None = None,
        reason: str,
    ) -> MappingRequest:
        """Apply an explicit audited operator or customer decision to a MappingRequest."""
        if actor_kind not in {ApprovalActorKind.CUSTOMER, ApprovalActorKind.OPERATOR}:
            raise ProcessingError(
                "actor_kind must be CUSTOMER or OPERATOR.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not actor_ref.strip() or not reason.strip():
            raise ProcessingError(
                "actor_ref and reason must be non-empty for audit traceability.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        canon_by_name = {c.name: c for c in canonical_fields}
        dec_upper = decision.strip().upper()
        if dec_upper not in {"APPROVE", "REJECT", "CORRECT"}:
            raise ProcessingError(
                f"Unsupported decision '{decision}'. Expected APPROVE, REJECT, or CORRECT.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

        found = False
        new_entries: list[IsmMappingEntry] = []
        audit_log = list(request.audit_log)
        now = utc_now()

        for entry in request.entries:
            if entry.mapping_id != mapping_id:
                new_entries.append(entry)
                continue
            found = True
            new_corrected = entry.corrected_canonical_field
            if dec_upper == "APPROVE":
                target = entry.suggested_canonical_field
                if not target or target not in canon_by_name:
                    raise DataError(
                        f"Cannot APPROVE mapping '{mapping_id}' without a valid suggested field.",
                        code=ErrorCode.REQUIRED_FIELD_UNMAPPED,
                    )
                spec = canon_by_name[target]
                if (
                    spec.expected_type is not None
                    and is_type_compatible(entry.detected_type, spec.expected_type) is False
                ):
                    raise DataError(
                        f"Type mismatch approving '{entry.original_column}' -> '{target}'.",
                        code=ErrorCode.UNEXPECTED_DATA_TYPE,
                    )
                new_status = (
                    IsmDecisionStatus.CUSTOMER_APPROVED
                    if actor_kind is ApprovalActorKind.CUSTOMER
                    else IsmDecisionStatus.OPERATOR_APPROVED
                )
            elif dec_upper == "CORRECT":
                if not corrected_canonical_field or corrected_canonical_field not in canon_by_name:
                    raise DataError(
                        f"Invalid corrected canonical field: {corrected_canonical_field!r}",
                        code=ErrorCode.CONFIGURATION_ERROR,
                    )
                spec = canon_by_name[corrected_canonical_field]
                if (
                    spec.expected_type is not None
                    and is_type_compatible(entry.detected_type, spec.expected_type) is False
                ):
                    raise DataError(
                        f"Type mismatch correcting '{entry.original_column}' -> "
                        f"'{corrected_canonical_field}'.",
                        code=ErrorCode.UNEXPECTED_DATA_TYPE,
                    )
                new_corrected = corrected_canonical_field
                new_status = (
                    IsmDecisionStatus.CUSTOMER_APPROVED
                    if actor_kind is ApprovalActorKind.CUSTOMER
                    else IsmDecisionStatus.OPERATOR_APPROVED
                )
            else:
                new_corrected = None
                new_status = IsmDecisionStatus.REJECTED

            updated = IsmMappingEntry(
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
                status=new_status,
                decision_reason=reason,
                is_required=entry.is_required,
                recommendation_score=entry.recommendation_score,
                ai_recommendation=entry.ai_recommendation,
                customer_decision=entry.customer_decision,
                corrected_canonical_field=new_corrected,
                customer_comments=reason,
                decided_by=actor_ref,
                decided_at=now,
                mapping_version=entry.mapping_version + 1,
                reference_checksum=entry.reference_checksum or entry.compute_reference_checksum(),
            )
            new_entries.append(updated)
            audit_log.append(
                MappingAuditEvent(
                    audit_id=new_audit_id(),
                    mapping_id=entry.mapping_id,
                    timestamp=now,
                    actor_kind=actor_kind,
                    actor_ref=actor_ref,
                    previous_field=entry.effective_canonical_field,
                    new_field=updated.effective_canonical_field,
                    previous_status=entry.status,
                    new_status=new_status,
                    mapping_version=updated.mapping_version,
                    reason=reason,
                )
            )

        if not found:
            raise DataError(
                f"Unknown mapping_id '{mapping_id}'.",
                code=ErrorCode.SOURCE_NOT_FOUND,
            )

        return MappingRequest(
            request_id=request.request_id,
            tenant_id=request.tenant_id,
            customer_ref=request.customer_ref,
            source_filename=request.source_filename,
            worksheet_name=request.worksheet_name,
            schema_fingerprint=request.schema_fingerprint,
            order_insensitive_fingerprint=request.order_insensitive_fingerprint,
            template_version=request.template_version,
            canonical_fields=request.canonical_fields,
            entries=tuple(new_entries),
            discovery=request.discovery,
            drift_report=request.drift_report,
            applied_profile_id=request.applied_profile_id,
            applied_profile_version=request.applied_profile_version,
            ai_status=request.ai_status,
            ai_warnings=request.ai_warnings,
            audit_log=tuple(audit_log),
            created_at=request.created_at,
            mapping_version=request.mapping_version + 1,
        )

    def approve_and_save_profile(
        self,
        request: MappingRequest,
        *,
        approved_by: str,
        source_system: str = "",
        profile_id: str | None = None,
        supersede_previous: bool = True,
    ) -> MappingProfile:
        """Promote a resolved MappingRequest into a reusable, persisted APPROVED MappingProfile."""
        if not request.can_proceed_to_consolidation:
            raise DataError(
                "Cannot save APPROVED mapping profile while review/incompatible/required "
                "items remain.",
                code=ErrorCode.REQUIRED_FIELD_UNMAPPED,
            )
        pid = profile_id or request.applied_profile_id or new_profile_id()
        prev_versions = self._profile_store.list_versions(pid, tenant_id=request.tenant_id)
        next_ver = (prev_versions[-1].mapping_version + 1) if prev_versions else 1
        parent_ver = prev_versions[-1].mapping_version if prev_versions else None

        if supersede_previous and prev_versions:
            for prev in prev_versions:
                if prev.status is ProfileLifecycleStatus.APPROVED:
                    self._profile_store.transition_status(
                        pid,
                        prev.mapping_version,
                        ProfileLifecycleStatus.SUPERSEDED,
                        tenant_id=request.tenant_id,
                        actor=approved_by,
                    )

        approved_map: dict[str, str] = {}
        orig_names: dict[str, str] = {}
        exp_types = {}
        pat_sigs: dict[str, str] = {}
        disc_by_norm = {d.normalised_name: d for d in request.discovery}

        for entry in request.entries:
            target = entry.effective_canonical_field
            if entry.status in APPROVED_DECISION_STATUSES and target is not None:
                approved_map[entry.normalised_column] = target
                orig_names[entry.normalised_column] = entry.original_column
                exp_types[entry.normalised_column] = entry.detected_type
                drec = disc_by_norm.get(entry.normalised_column)
                if drec and drec.value_patterns:
                    pat_sigs[entry.normalised_column] = "|".join(sorted(drec.value_patterns))

        now = utc_now()
        profile = MappingProfile(
            profile_id=pid,
            tenant_id=request.tenant_id,
            customer_ref=request.customer_ref,
            source_system=source_system,
            mapping_version=next_ver,
            status=ProfileLifecycleStatus.APPROVED,
            source_schema_fingerprint=request.schema_fingerprint,
            order_insensitive_fingerprint=request.order_insensitive_fingerprint,
            worksheet_name=request.worksheet_name,
            approved_mappings=approved_map,
            original_column_names=orig_names,
            expected_types=exp_types,
            value_pattern_signatures=pat_sigs,
            created_at=now,
            created_by=approved_by,
            approved_at=now,
            approved_by=approved_by,
            parent_profile_version=parent_ver,
        )
        return self._profile_store.save_profile(profile)

    def to_e4_mapping_report(self, request: MappingRequest) -> MappingReport:
        """Convert a fully approved ISM MappingRequest into an E4 MappingReport for E5."""
        if not request.can_proceed_to_consolidation:
            raise DataError(
                "ISM MappingRequest cannot proceed to consolidation: unresolved reviews "
                "or missing required fields.",
                code=ErrorCode.SCHEMA_INCOMPATIBLE,
                customer_message=(
                    "Complete all column mapping approvals before running consolidation."
                ),
            )

        mappings: list[ColumnMapping] = []
        overrides: list[ManualOverrideRecord] = []
        unmapped_cols: list[str] = []
        seen_targets: dict[str, str] = {}
        conflicts: list[str] = []
        now = utc_now()

        for entry in request.entries:
            target = entry.effective_canonical_field
            is_approved = entry.status in APPROVED_DECISION_STATUSES and target is not None
            if is_approved and target is not None:
                if target in seen_targets:
                    conflicts.append(
                        f"Duplicate target '{target}' claimed by '{seen_targets[target]}' "
                        f"and '{entry.original_column}'."
                    )
                seen_targets[target] = entry.original_column
                outcome = MappingOutcome.AUTO_APPROVED
                conf = MappingConfidence.HIGH
                if entry.status in {
                    IsmDecisionStatus.CUSTOMER_APPROVED,
                    IsmDecisionStatus.OPERATOR_APPROVED,
                }:
                    overrides.append(
                        ManualOverrideRecord(
                            override_id=generate_override_id(),
                            source_file=request.source_filename,
                            worksheet_name=request.worksheet_name or None,
                            original_column=entry.original_column,
                            normalised_column=entry.normalised_column,
                            previous_canonical_field=entry.suggested_canonical_field,
                            override_canonical_field=target,
                            reason=entry.decision_reason,
                            approved_by=entry.decided_by or "approver",
                            recorded_at=entry.decided_at or now,
                        )
                    )
            else:
                outcome = MappingOutcome.UNMAPPED
                conf = MappingConfidence.NONE
                unmapped_cols.append(entry.original_column)

            mappings.append(
                ColumnMapping(
                    source_file=request.source_filename,
                    worksheet_name=request.worksheet_name or None,
                    original_column=entry.original_column,
                    normalised_column=entry.normalised_column,
                    proposed_canonical_field=target if is_approved else None,
                    method=_to_mapping_method(entry.method),
                    evidence=entry.supporting_evidence,
                    confidence=conf,
                    type_compatible=True if is_approved else None,
                    conflict_warnings=entry.conflicts,
                    outcome=outcome,
                    manual_override=(
                        overrides[-1]
                        if (
                            is_approved
                            and entry.status
                            in {
                                IsmDecisionStatus.CUSTOMER_APPROVED,
                                IsmDecisionStatus.OPERATOR_APPROVED,
                            }
                        )
                        else None
                    ),
                )
            )

        if conflicts:
            raise DataError(
                "; ".join(conflicts),
                code=ErrorCode.MAPPING_CONFLICT,
            )

        return MappingReport(
            source_file=request.source_filename,
            worksheet_name=request.worksheet_name or None,
            schema_version=f"ism:{request.template_version}",
            mappings=tuple(mappings),
            required_fields_unmapped=(),
            conflicts=(),
            manual_overrides=tuple(overrides),
            issues=(),
        )

    def prepare_e5_consolidation_source(
        self,
        *,
        file_metadata: FileMetadata,
        schema: DatasetSchema,
        request: MappingRequest,
        priority: int = 100,
    ) -> ConsolidationSource:
        """Build a validated E5 ConsolidationSource directly from an approved ISM request."""
        e4_report = self.to_e4_mapping_report(request)
        return ConsolidationSource(
            file_metadata=file_metadata,
            schema=schema,
            mapping_report=e4_report,
            priority=priority,
            worksheet_name=schema.worksheet_name,
        )
