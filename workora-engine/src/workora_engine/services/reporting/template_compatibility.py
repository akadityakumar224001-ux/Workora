"""Template validation, RBI-3/4/5/6 integration checks & compatibility assessment (RBI-7)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from workora_engine.core.exceptions import ErrorCode
from workora_engine.core.status import ExceptionSeverity
from workora_engine.services.reporting.calc_models import CalculationResult
from workora_engine.services.reporting.metric_models import (
    MetricDefinition,
    MetricId,
    MetricStatus,
)
from workora_engine.services.reporting.metric_registry import MetricRegistry
from workora_engine.services.reporting.modelling_models import (
    AnalyticalModelVersion,
    ApprovalStatus,
    ModelStatus,
    RelationshipCardinality,
)
from workora_engine.services.reporting.reconciliation_models import (
    ReconciliationExecutionResult,
    ReleaseEligibility,
)
from workora_engine.services.reporting.template_models import (
    AssessmentId,
    CompatibilityOutcome,
    CustomerTemplateInstance,
    MetricReferenceStatus,
    ReportTemplateDefinition,
    TemplateCompatibilityReport,
    TemplateLifecycleStatus,
    TemplateReadinessStatus,
    TemplateValidationIssue,
    TemplateValidationReport,
)


def validate_template_definition(
    template: ReportTemplateDefinition,
) -> TemplateValidationReport:
    """Validate structural integrity of a master ReportTemplateDefinition."""
    issues: list[TemplateValidationIssue] = []

    if template.readiness_status in {
        TemplateReadinessStatus.BLUEPRINT_DEFINED,
        TemplateReadinessStatus.IMPLEMENTATION_IN_PROGRESS,
        TemplateReadinessStatus.VALIDATION_REQUIRED,
        TemplateReadinessStatus.PILOT_READY,
        TemplateReadinessStatus.PRODUCTION_READY,
    } and not template.sections:
        issues.append(
            TemplateValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.CONFIGURATION_ERROR,
                component="sections",
                message="Non-catalogue template must define at least one report section.",
                blocking=True,
            )
        )

    section_ids: set[str] = set()
    for sec in template.sections:
        if sec.section_id in section_ids:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.DUPLICATE_COLUMN,
                    component=f"section:{sec.section_id}",
                    message=f"Duplicate section_id '{sec.section_id}'.",
                    blocking=True,
                )
            )
        section_ids.add(sec.section_id)

    known_metrics = {m.metric_name for m in template.metric_references}
    known_datasets = {d.dataset_role for d in template.dataset_requirements}
    for sec in template.sections:
        for md in sec.metric_dependencies:
            if md not in known_metrics:
                issues.append(
                    TemplateValidationIssue(
                        severity=ExceptionSeverity.ERROR,
                        code=ErrorCode.CONFIGURATION_ERROR,
                        component=f"section:{sec.section_id}",
                        message=f"Section references unknown metric '{md}'.",
                        blocking=True,
                    )
                )
        for dd in sec.dataset_dependencies:
            if dd not in known_datasets:
                issues.append(
                    TemplateValidationIssue(
                        severity=ExceptionSeverity.ERROR,
                        code=ErrorCode.CONFIGURATION_ERROR,
                        component=f"section:{sec.section_id}",
                        message=f"Section references unknown dataset role '{dd}'.",
                        blocking=True,
                    )
                )

    param_names: set[str] = set()
    for p in template.parameters:
        if p.name in param_names:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.CONFIGURATION_ERROR,
                    component=f"parameter:{p.name}",
                    message=f"Duplicate parameter name '{p.name}'.",
                    blocking=True,
                )
            )
        param_names.add(p.name)

    if template.output_requirement.require_methodology_section and template.sections:
        has_meth = any(s.section_type.value == "METHODOLOGY" for s in template.sections)
        if not has_meth:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.CONFIGURATION_ERROR,
                    component="output_requirement",
                    message="Template requires METHODOLOGY section but none is defined.",
                    blocking=True,
                )
            )

    valid = not any(i.blocking for i in issues)
    return TemplateValidationReport(valid=valid, issues=tuple(issues))


def validate_model_against_template(
    template: ReportTemplateDefinition,
    model: AnalyticalModelVersion,
) -> list[TemplateValidationIssue]:
    """Validate an RBI-3 AnalyticalModelVersion against template model requirements."""
    issues: list[TemplateValidationIssue] = []
    req = template.model_requirement

    if model.status is not ModelStatus.APPROVED:
        issues.append(
            TemplateValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.MODEL_VALIDATION_FAILED,
                component="model.status",
                message=f"Analytical model status is '{model.status.value}'; must be APPROVED.",
                blocking=True,
            )
        )
    if model.has_blocking_issues():
        issues.append(
            TemplateValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.MODEL_VALIDATION_FAILED,
                component="model.validation",
                message="Analytical model contains unresolved blocking integrity issues.",
                blocking=True,
            )
        )

    present_entities = {d.entity_type for d in model.dimensions}
    for e in req.required_entities:
        if e not in present_entities:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.MODEL_VALIDATION_FAILED,
                    component=f"model.entity:{e.value}",
                    message=f"Required entity type '{e.value}' missing from analytical model.",
                    blocking=True,
                )
            )

    fact_names = {f.name for f in model.facts}
    for fname in req.required_fact_names:
        if fname not in fact_names:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.MODEL_VALIDATION_FAILED,
                    component=f"model.fact:{fname}",
                    message=f"Required fact table '{fname}' missing from analytical model.",
                    blocking=True,
                )
            )

    dim_names = {d.name for d in model.dimensions}
    for dname in req.required_dimension_names:
        if dname not in dim_names:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.MODEL_VALIDATION_FAILED,
                    component=f"model.dimension:{dname}",
                    message=f"Required dimension table '{dname}' missing from analytical model.",
                    blocking=True,
                )
            )

    if req.require_date_dimension and model.date_dim_config is None:
        issues.append(
            TemplateValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.MODEL_VALIDATION_FAILED,
                component="model.date_dim",
                message="Template requires a configured date dimension.",
                blocking=True,
            )
        )

    for rel in model.relationships:
        if not rel.is_active:
            continue
        if rel.approval_status is not ApprovalStatus.APPROVED:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.UNRESOLVED_RELATIONSHIP,
                    component=f"model.rel:{rel.relationship_id.value}",
                    message="Active relationship in model is not approved.",
                    blocking=True,
                )
            )
        if (
            rel.expected_cardinality is RelationshipCardinality.MANY_TO_MANY
            and not rel.allow_many_to_many_bridge
        ):
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.JOIN_FANOUT_DETECTED,
                    component=f"model.rel:{rel.relationship_id.value}",
                    message="Unsafe MANY_TO_MANY relationship cannot be approved for template.",
                    blocking=True,
                )
            )

    for rreq in req.required_relationships:
        if not rreq.mandatory:
            continue
        matched = any(
            r.is_active
            and r.expected_cardinality is rreq.expected_cardinality
            and r.approval_status is ApprovalStatus.APPROVED
            for r in model.relationships
        )
        if not matched:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.UNRESOLVED_RELATIONSHIP,
                    component=f"model.rel_req:{rreq.left_entity}->{rreq.right_entity}",
                    message=(
                        f"Missing approved {rreq.expected_cardinality.value} relationship "
                        f"between '{rreq.left_entity}' and '{rreq.right_entity}'."
                    ),
                    blocking=True,
                )
            )

    return issues


def validate_metrics_against_template(
    template: ReportTemplateDefinition,
    instance: CustomerTemplateInstance,
    metric_registry: MetricRegistry,
) -> tuple[list[TemplateValidationIssue], list[str]]:
    """Validate RBI-4 metric bindings (never auto-approves uncertain definitions)."""
    issues: list[TemplateValidationIssue] = []
    clarifications: list[str] = []

    for mref in template.metric_references:
        binding = instance.metric_bindings.get(mref.metric_name)
        if binding is None:
            if mref.mandatory:
                issues.append(
                    TemplateValidationIssue(
                        severity=ExceptionSeverity.ERROR,
                        code=ErrorCode.METRIC_FORMULA_INVALID,
                        component=f"metric:{mref.metric_name}",
                        message=f"Mandatory metric '{mref.metric_name}' is not bound.",
                        blocking=True,
                    )
                )
                clarifications.append(
                    mref.clarification_note
                    or f"Provide approved RBI-4 definition for metric '{mref.metric_name}'."
                )
            elif mref.status in {
                MetricReferenceStatus.SUGGESTED,
                MetricReferenceStatus.CUSTOMER_REQUESTED,
                MetricReferenceStatus.REQUIRES_CLARIFICATION,
            }:
                clarifications.append(
                    mref.clarification_note
                    or f"Clarify whether optional metric '{mref.metric_name}' should be included."
                )
            continue

        mid_str, expected_ver = binding
        try:
            mdef: MetricDefinition = metric_registry.get_metric(
                MetricId(mid_str), tenant_id=instance.tenant_id
            )
        except Exception:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.SOURCE_NOT_FOUND,
                    component=f"metric:{mref.metric_name}",
                    message=f"Bound metric '{mid_str}' not found or inaccessible to tenant.",
                    blocking=True,
                )
            )
            continue

        if mdef.version != expected_ver:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.METRIC_FORMULA_INVALID,
                    component=f"metric:{mref.metric_name}",
                    message=(
                        f"Metric version mismatch for '{mref.metric_name}': "
                        f"expected '{expected_ver}', found '{mdef.version}'."
                    ),
                    blocking=True,
                )
            )
        if mdef.status is not MetricStatus.APPROVED:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.METRIC_FORMULA_INVALID,
                    component=f"metric:{mref.metric_name}",
                    message=(
                        f"Metric '{mref.metric_name}' status is '{mdef.status.value}'; "
                        "only APPROVED metrics may be bound to a report template."
                    ),
                    blocking=True,
                )
            )
        if (
            mref.required_currency_mode is not None
            and mdef.currency_semantics.mode is not mref.required_currency_mode
        ):
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.WARNING,
                    code=ErrorCode.CURRENCY_MISMATCH,
                    component=f"metric:{mref.metric_name}",
                    message=(
                        f"Currency mode '{mdef.currency_semantics.mode.value}' differs from "
                        f"template expectation '{mref.required_currency_mode.value}'."
                    ),
                    blocking=False,
                )
            )
    return issues, clarifications


def validate_customer_configuration(
    template: ReportTemplateDefinition,
    instance: CustomerTemplateInstance,
) -> TemplateValidationReport:
    """Validate customer template configuration against exact pinned master template."""
    issues: list[TemplateValidationIssue] = []

    if instance.template_id != template.template_id:
        issues.append(
            TemplateValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.CONFIGURATION_ERROR,
                component="template_id",
                message="Instance template_id does not match master template.",
                blocking=True,
            )
        )
    if instance.template_version != template.version:
        issues.append(
            TemplateValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                component="template_version",
                message=(
                    f"Instance pinned to '{instance.template_version}', "
                    f"but validating against '{template.version}'."
                ),
                blocking=True,
            )
        )
    if template.lifecycle_status in {
        TemplateLifecycleStatus.DEPRECATED,
        TemplateLifecycleStatus.ARCHIVED,
    }:
        issues.append(
            TemplateValidationIssue(
                severity=ExceptionSeverity.WARNING,
                code=None,
                component="lifecycle_status",
                message=f"Template version is {template.lifecycle_status.value}.",
                blocking=False,
            )
        )

    param_specs = {p.name: p for p in template.parameters}
    for pname in sorted(instance.parameters):
        if pname not in param_specs:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.UNSAFE_CONFIGURATION
                    if pname.startswith("__")
                    else ErrorCode.CONFIGURATION_ERROR,
                    component=f"parameter:{pname}",
                    message=f"Unsupported configuration parameter '{pname}'.",
                    blocking=True,
                )
            )
            continue
        spec = param_specs[pname]
        val = instance.parameters[pname]
        if spec.allowed_values and str(val) not in spec.allowed_values:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.CONFIGURATION_ERROR,
                    component=f"parameter:{pname}",
                    message=(
                        f"Value {val!r} not in allowed values {list(spec.allowed_values)}."
                    ),
                    blocking=True,
                )
            )

    for p in template.parameters:
        if p.mandatory and p.name not in instance.parameters:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.MISSING_MANDATORY_FIELD,
                    component=f"parameter:{p.name}",
                    message=f"Mandatory template parameter '{p.name}' is missing.",
                    blocking=True,
                )
            )

    opt_ids = {s.section_id for s in template.sections if not s.mandatory}
    for sec_id in instance.enabled_optional_sections:
        if sec_id not in opt_ids:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.CONFIGURATION_ERROR,
                    component=f"section:{sec_id}",
                    message=f"Unknown or non-optional section '{sec_id}'.",
                    blocking=True,
                )
            )

    for dreq in template.dataset_requirements:
        if dreq.mandatory and dreq.dataset_role not in instance.selected_datasets:
            issues.append(
                TemplateValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    code=ErrorCode.MISSING_REQUIRED_COLUMNS,
                    component=f"dataset:{dreq.dataset_role}",
                    message=f"Mandatory dataset role '{dreq.dataset_role}' is missing.",
                    blocking=True,
                )
            )

    return TemplateValidationReport(
        valid=not any(i.blocking for i in issues), issues=tuple(issues)
    )


def assess_template_compatibility(
    template: ReportTemplateDefinition,
    instance: CustomerTemplateInstance,
    *,
    dataset_schemas: Mapping[str, Mapping[str, str]] | None = None,
    model: AnalyticalModelVersion | None = None,
    metric_registry: MetricRegistry | None = None,
    calculation_results: Sequence[CalculationResult] = (),
    reconciliation_result: ReconciliationExecutionResult | None = None,
    period_complete: bool | None = None,
) -> TemplateCompatibilityReport:
    """Evaluate full compatibility across datasets, RBI-3 model, RBI-4 metrics & RBI-5/6."""
    checks_performed: list[str] = []
    passed: list[str] = []
    failed: list[str] = []
    warnings: list[str] = []
    missing: list[str] = []
    unsupported: list[str] = []
    clarifications: list[str] = []
    actions: list[str] = []
    review_needed = False

    # 1. Master template readiness check.
    checks_performed.append("template_readiness")
    if template.readiness_status is TemplateReadinessStatus.CATALOGUE_ONLY:
        failed.append("template_readiness")
        unsupported.append(
            f"Template '{template.template_id.value}' is CATALOGUE_ONLY and cannot be executed."
        )
        actions.append("Complete blueprint definition before customer engagement.")
    else:
        passed.append("template_readiness")

    # 2. Customer configuration validation.
    checks_performed.append("customer_configuration")
    cfg_report = validate_customer_configuration(template, instance)
    if cfg_report.valid:
        passed.append("customer_configuration")
    else:
        failed.append("customer_configuration")
        for iss in cfg_report.issues:
            if iss.blocking:
                missing.append(iss.message)
            else:
                warnings.append(iss.message)

    # 3. Dataset column & type compatibility.
    if dataset_schemas is not None:
        checks_performed.append("dataset_schemas")
        ds_ok = True
        for dreq in template.dataset_requirements:
            ds_ref = instance.selected_datasets.get(dreq.dataset_role)
            if ds_ref is None:
                if dreq.mandatory:
                    ds_ok = False
                    missing.append(f"Dataset role '{dreq.dataset_role}' not supplied.")
                continue
            schema = dataset_schemas.get(ds_ref, {})
            mappings = instance.approved_field_mappings.get(dreq.dataset_role, {})
            for freq in dreq.fields:
                mapped_col = mappings.get(freq.field_name, freq.field_name)
                if mapped_col not in schema:
                    if freq.mandatory:
                        ds_ok = False
                        missing.append(
                            f"Required field '{freq.field_name}' missing in '{ds_ref}'."
                        )
                    else:
                        warnings.append(
                            f"Optional field '{freq.field_name}' absent in '{ds_ref}'."
                        )
        if ds_ok:
            passed.append("dataset_schemas")
        else:
            failed.append("dataset_schemas")
            actions.append("Supply missing required datasets/columns or approve mappings.")

    # 4. Unresolved / ambiguous mappings require human review.
    if instance.unresolved_mappings:
        checks_performed.append("field_mappings")
        review_needed = True
        clarifications.extend(
            f"Resolve ambiguous field mapping: {m}" for m in instance.unresolved_mappings
        )
        actions.append("Approve ambiguous field mappings before proceeding.")

    # 5. RBI-3 analytical model check.
    if model is not None:
        checks_performed.append("rbi3_model")
        m_issues = validate_model_against_template(template, model)
        if any(i.blocking for i in m_issues):
            failed.append("rbi3_model")
            missing.extend(i.message for i in m_issues if i.blocking)
            actions.append("Fix or approve analytical model issues in RBI-3.")
        else:
            passed.append("rbi3_model")

    # 6. RBI-4 metric registry check.
    if metric_registry is not None:
        checks_performed.append("rbi4_metrics")
        met_issues, met_clar = validate_metrics_against_template(
            template, instance, metric_registry
        )
        clarifications.extend(met_clar)
        if any(i.blocking for i in met_issues):
            failed.append("rbi4_metrics")
            missing.extend(i.message for i in met_issues if i.blocking)
            actions.append("Approve required metric definitions in RBI-4.")
        else:
            passed.append("rbi4_metrics")
            warnings.extend(i.message for i in met_issues if not i.blocking)

    # 7. RBI-5 calculation reference check.
    if template.requires_rbi5_calculations:
        checks_performed.append("rbi5_calculations")
        if calculation_results:
            passed.append("rbi5_calculations")
        else:
            review_needed = True
            warnings.append("Template requires RBI-5 calculation outputs; none attached yet.")

    # 8. RBI-6 reconciliation & release eligibility check.
    if reconciliation_result is not None:
        checks_performed.append("rbi6_reconciliation")
        elig = reconciliation_result.release_assessment.eligibility
        if elig is ReleaseEligibility.BLOCKED:
            failed.append("rbi6_reconciliation")
            missing.extend(reconciliation_result.release_assessment.blocking_reasons)
            actions.append("Resolve blocking RBI-6 reconciliation exceptions.")
        elif elig is ReleaseEligibility.REVIEW_REQUIRED:
            review_needed = True
            warnings.append("RBI-6 release eligibility is REVIEW_REQUIRED.")
        elif elig is ReleaseEligibility.ELIGIBLE_WITH_WARNINGS:
            passed.append("rbi6_reconciliation")
            warnings.extend(reconciliation_result.release_assessment.warning_reasons)
        else:
            passed.append("rbi6_reconciliation")

    # 9. Period completeness check.
    if period_complete is not None:
        checks_performed.append("period_completeness")
        if period_complete:
            passed.append("period_completeness")
        else:
            review_needed = True
            warnings.append("Reporting period is incomplete or partial.")

    if failed:
        outcome = CompatibilityOutcome.INCOMPATIBLE
    elif review_needed:
        outcome = CompatibilityOutcome.REVIEW_REQUIRED
    elif warnings:
        outcome = CompatibilityOutcome.COMPATIBLE_WITH_WARNINGS
    else:
        outcome = CompatibilityOutcome.COMPATIBLE

    return TemplateCompatibilityReport(
        assessment_id=AssessmentId.generate(),
        template_id=template.template_id.value,
        template_version=template.version,
        configuration_ref=f"{instance.instance_id.value}@cv{instance.config_version}",
        dataset_refs=tuple(sorted(instance.selected_datasets.values())),
        outcome=outcome,
        checks_performed=tuple(checks_performed),
        passed_checks=tuple(passed),
        failed_checks=tuple(failed),
        warnings=tuple(dict.fromkeys(warnings)),
        missing_requirements=tuple(dict.fromkeys(missing)),
        unsupported_requirements=tuple(dict.fromkeys(unsupported)),
        required_clarifications=tuple(dict.fromkeys(clarifications)),
        suggested_next_actions=tuple(dict.fromkeys(actions)),
    )
