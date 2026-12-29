"""Report preparation & generation orchestration service for RBI-8."""

from __future__ import annotations

import hashlib
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from workora_engine.core.security import safe_rmtree_under_root
from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.privacy.models import EffectivePrivacyPolicy, ProcessingMode
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    PublicationStatus,
)
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.reporting.calc_models import CalculationResult
from workora_engine.services.reporting.metric_models import MetricStatus
from workora_engine.services.reporting.metric_registry import MetricRegistry
from workora_engine.services.reporting.modelling_models import AnalyticalModelVersion
from workora_engine.services.reporting.reconciliation_models import (
    ReconciliationExecutionResult,
    ReleaseEligibility,
)
from workora_engine.services.reporting.report_models import (
    DeliveryPolicy,
    GeneratedReportArtifact,
    ReportContent,
    ReportDeliveryStatus,
    ReportGenerationRequest,
    ReportGenerationResult,
    ReportKpiItem,
    ReportMetadata,
    ReportMethodology,
    ReportOutputFormat,
    ReportSection,
    ReportTable,
)
from workora_engine.services.reporting.report_pdf import render_report_pdf
from workora_engine.services.reporting.report_renderers import (
    render_report_csvs,
    render_report_xlsx,
)
from workora_engine.services.reporting.report_validation import (
    validate_csv_file,
    validate_pdf_file,
    validate_xlsx_file,
)
from workora_engine.services.reporting.template_compatibility import (
    validate_customer_configuration,
    validate_model_against_template,
)
from workora_engine.services.reporting.template_models import (
    CustomerTemplateInstance,
    ReportTemplateDefinition,
    TemplateLifecycleStatus,
    TemplateReadinessStatus,
)
from workora_engine.services.reporting.template_registry import TemplateRegistry
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant import assert_registry_context_match
from workora_engine.storage.tenant_local import (
    TenantScopedStorageBackend,
    resolve_tenant_write_target,
)

_logger = get_logger("reporting.export")
_RENDERER_VERSION = "rbi8-1.0.0"


def resolve_rbi_processing_mode(policy: EffectivePrivacyPolicy | None = None) -> ProcessingMode:
    """Resolve effective mode metadata for RBI (defaults to PRIVATE_NO_EXTERNAL_AI).

    NOTE (P14-005): Passive mode helper only — RBI currently performs strictly local/
    deterministic execution. Any future AI-capable RBI step MUST route through the
    central `AiDataGateway` rather than relying on this helper alone.
    """
    if policy is None:
        return ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    return policy.processing_mode


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65_536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _resolve_delivery_status(
    policy: DeliveryPolicy,
    eligibility: ReleaseEligibility,
) -> ReportDeliveryStatus:
    """Enforce RBI-6 release eligibility against requested RBI-8 delivery policy."""
    if eligibility is ReleaseEligibility.ELIGIBLE:
        return ReportDeliveryStatus.APPROVED
    if eligibility is ReleaseEligibility.ELIGIBLE_WITH_WARNINGS:
        if policy is DeliveryPolicy.APPROVED_ONLY:
            raise DataError(
                "Delivery policy APPROVED_ONLY rejects reports with warnings.",
                code=ErrorCode.QUALITY_THRESHOLD_EXCEEDED,
            )
        return ReportDeliveryStatus.APPROVED_WITH_WARNINGS
    if eligibility is ReleaseEligibility.REVIEW_REQUIRED:
        if policy in {DeliveryPolicy.REVIEW_EXPORT, DeliveryPolicy.DIAGNOSTIC_EXPORT}:
            return ReportDeliveryStatus.REVIEW_ONLY
        raise DataError(
            "Reconciliation status REVIEW_REQUIRED blocks approved report publication.",
            code=ErrorCode.QUALITY_THRESHOLD_EXCEEDED,
        )
    # BLOCKED:
    if policy is DeliveryPolicy.DIAGNOSTIC_EXPORT:
        return ReportDeliveryStatus.DIAGNOSTIC
    raise DataError(
        "Reconciliation eligibility BLOCKED prevents report publication under "
        f"policy '{policy.value}'.",
        code=ErrorCode.RECONCILIATION_MISMATCH,
    )


class ReportPreparationService:
    """Separates business data assembly from format rendering (zero KPI math in renderers)."""

    def __init__(
        self,
        template_registry: TemplateRegistry,
        metric_registry: MetricRegistry | None = None,
    ) -> None:
        self._templates = template_registry
        self._metrics = metric_registry

    def prepare_content(
        self,
        request: ReportGenerationRequest,
        *,
        model: AnalyticalModelVersion | None = None,
        calculation_results: Sequence[CalculationResult] = (),
        reconciliation_result: ReconciliationExecutionResult | None = None,
        detail_tables: Sequence[ReportTable] = (),
        approved_commentary: Sequence[str] = (),
        data_freshness: str = "Not specified",
    ) -> tuple[ReportContent, ReportTemplateDefinition, CustomerTemplateInstance]:
        """Validate all exact-version dependencies and build format-independent ReportContent."""
        template = self._templates.get_template(
            request.template_id, version=request.template_version
        )
        if template.lifecycle_status in {
            TemplateLifecycleStatus.DEPRECATED,
            TemplateLifecycleStatus.ARCHIVED,
        }:
            raise DataError(
                f"Template '{template.template_id.value}@{template.version}' is "
                f"{template.lifecycle_status.value} and cannot generate new reports.",
                code=ErrorCode.CONFLICTING_SOURCE_VERSION,
            )
        if template.readiness_status is TemplateReadinessStatus.CATALOGUE_ONLY:
            raise ProcessingError(
                f"Template '{template.template_id.value}' is CATALOGUE_ONLY.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

        instance = self._templates.get_instance(
            request.instance_id,
            tenant_id=request.tenant_id,
            config_version=request.config_version,
        )
        if instance.tenant_id != request.tenant_id:
            raise SecurityError(
                "Cross-tenant access denied for report generation.",
                code=ErrorCode.ACCESS_VIOLATION,
            )
        cfg_rep = validate_customer_configuration(template, instance)
        if not cfg_rep.valid:
            msgs = "; ".join(i.message for i in cfg_rep.issues if i.blocking)
            raise ProcessingError(
                f"Invalid customer template configuration: {msgs}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

        if model is not None:
            if request.model_version is not None and model.model_version != request.model_version:
                raise DataError(
                    f"Model version mismatch: requested '{request.model_version}', "
                    f"got '{model.model_version}'.",
                    code=ErrorCode.MODEL_VALIDATION_FAILED,
                )
            m_issues = validate_model_against_template(template, model)
            if any(i.blocking for i in m_issues):
                raise DataError(
                    "Analytical model failed template compatibility validation.",
                    code=ErrorCode.MODEL_VALIDATION_FAILED,
                )

        # Verify RBI-4 metric approvals if registry supplied.
        if self._metrics is not None:
            for m_name, (mid_str, m_ver) in instance.metric_bindings.items():
                from workora_engine.services.reporting.metric_models import MetricId

                mdef = self._metrics.get_metric(MetricId(mid_str), tenant_id=request.tenant_id)
                if mdef.version != m_ver or mdef.status is not MetricStatus.APPROVED:
                    raise DataError(
                        f"Metric '{m_name}' must be APPROVED at exact version '{m_ver}'.",
                        code=ErrorCode.METRIC_FORMULA_INVALID,
                    )

        if template.requires_rbi5_calculations and not calculation_results:
            raise DataError(
                "Template requires verified RBI-5 calculation results; none supplied.",
                code=ErrorCode.MISSING_MANDATORY_FIELD,
            )

        # Evaluate RBI-6 release eligibility against requested DeliveryPolicy.
        if reconciliation_result is not None:
            eligibility = reconciliation_result.release_assessment.eligibility
            recon_status = reconciliation_result.summary.outcome_status.value
            rec_warnings = list(reconciliation_result.summary.warnings)
        elif template.requires_rbi6_reconciliation:
            raise DataError(
                "Template requires RBI-6 reconciliation result; none supplied.",
                code=ErrorCode.MISSING_MANDATORY_FIELD,
            )
        else:
            eligibility = ReleaseEligibility.ELIGIBLE
            recon_status = "NOT_REQUIRED"
            rec_warnings = []

        delivery_status = _resolve_delivery_status(request.delivery_policy, eligibility)

        # Build KPI items directly from verified RBI-5 results (NO recalculation!).
        kpis: list[ReportKpiItem] = []
        for cres in calculation_results:
            cmp_lbl = cres.comparison_period.label if cres.comparison_period else ""
            var_txt = (
                ""
                if (cres.comparison is None or cres.comparison.absolute_change is None)
                else format(cres.comparison.absolute_change, "f")
            )
            kpis.append(
                ReportKpiItem(
                    metric_name=cres.metric_name,
                    display_name=cres.metric_name.replace("_", " ").title(),
                    metric_id=cres.metric_id.value,
                    metric_version=cres.metric_version,
                    raw_value=cres.overall_value,
                    formatted_value=(
                        cres.overall_formatted
                        if cres.overall_formatted is not None
                        else "N/A"
                    ),
                    currency_or_unit=cres.currency or "",
                    reporting_period=(
                        cres.reporting_period.label
                        if cres.reporting_period
                        else request.reporting_period
                    ),
                    comparison_period=cmp_lbl,
                    variance_value=var_txt,
                    quality_status=cres.status.value,
                    lineage_ref=f"{cres.metric_id.value}@{cres.metric_version}",
                )
            )

        # Quality, reconciliation & exception tables directly from RBI-6.
        q_rows: list[dict[str, str]] = []
        r_rows: list[dict[str, str]] = []
        e_rows: list[dict[str, str]] = []
        if reconciliation_result is not None:
            qscore = reconciliation_result.summary.quality_score
            q_rows.append(
                {
                    "metric": "overall_quality_score",
                    "value": (
                        str(qscore.overall_score)
                        if qscore.overall_score is not None
                        else "N/A"
                    ),
                    "note": qscore.formula,
                }
            )
            for comp_k, comp_v in sorted(qscore.component_scores.items()):
                q_rows.append(
                    {
                        "metric": comp_k,
                        "value": str(comp_v) if comp_v is not None else "UNASSESSED",
                        "note": "",
                    }
                )
            r_rows.append(
                {
                    "reconciliation_id": reconciliation_result.reconciliation_id.value,
                    "outcome": reconciliation_result.summary.outcome_status.value,
                    "release_eligibility": eligibility.value,
                    "matched": str(reconciliation_result.summary.matched_records),
                    "unmatched_source": str(reconciliation_result.summary.unmatched_source),
                    "unmatched_target": str(reconciliation_result.summary.unmatched_target),
                }
            )
            for exc in reconciliation_result.exceptions:
                e_rows.append(
                    {
                        "exception_id": exc.exception_id.value,
                        "severity": exc.severity.value,
                        "category": exc.exception_category,
                        "status": exc.status.value,
                        "variance": exc.variance or "",
                        "description": exc.description,
                    }
                )

        # Build verified findings without inventing narratives.
        findings: list[str] = list(approved_commentary)
        if not findings:
            findings.append(
                f"Report delivery status: {delivery_status.value} "
                f"(reconciliation: {recon_status})."
            )
            if kpis:
                findings.append(
                    f"Includes {len(kpis)} verified KPI result(s) for {request.reporting_period}."
                )

        sections = tuple(
            ReportSection(
                section_id=s.section_id,
                section_type=s.section_type,
                title=s.title,
                summary_lines=(s.description,),
                tables=(
                    tuple(t for t in detail_tables if t.dataset_kind != "kpi")
                    if s.section_type.value
                    in {"FINANCIAL_SUMMARY", "DATA_QUALITY", "RECONCILIATION_SUMMARY"}
                    else ()
                ),
                notes=(s.validation_notes,) if s.validation_notes else (),
            )
            for s in sorted(template.sections, key=lambda x: x.order)
            if s.mandatory or s.section_id in request.optional_sections
        )

        methodology = ReportMethodology(
            metric_definitions=tuple(
                f"{k.metric_name}@{k.metric_version} ({k.metric_id})" for k in kpis
            ),
            filters=tuple(f"{k}={v}" for k, v in sorted(instance.filters.items())),
            reporting_period=request.reporting_period,
            currency_rules=tuple(
                filter(
                    None,
                    [str(instance.parameters.get("reporting_currency", ""))],
                )
            ),
            rounding_rules=("Deferred to presentation scale per RBI-5 metric definition.",),
            source_datasets=tuple(sorted(instance.selected_datasets.values())),
            known_limitations=template.known_limitations,
        )

        lineage: dict[str, Any] = {
            "report_id": request.report_id.value,
            "report_version": request.report_version,
            "parent_report_id": request.parent_report_id,
            "template_id": template.template_id.value,
            "template_version": template.version,
            "instance_id": instance.instance_id.value,
            "config_version": instance.config_version,
            "model_id": model.model_id.value if model else None,
            "model_version": model.model_version if model else None,
            "calculation_execution_ids": [c.execution_id.value for c in calculation_results],
            "reconciliation_result_id": (
                reconciliation_result.result_id.value if reconciliation_result else None
            ),
            "renderer_version": _RENDERER_VERSION,
        }

        metadata = ReportMetadata(
            report_id=request.report_id.value,
            report_version=request.report_version,
            title=template.name,
            subtitle=f"{request.customer_ref}  |  {request.reporting_period}",
            customer_ref=request.customer_ref,
            reporting_period=request.reporting_period,
            generated_at=utc_now().isoformat(),
            template_id=template.template_id.value,
            template_name=template.name,
            template_version=template.version,
            data_freshness=data_freshness,
            delivery_status=delivery_status,
            reconciliation_status=recon_status,
            release_eligibility=eligibility,
            warnings=tuple(dict.fromkeys(rec_warnings)),
            parent_report_id=request.parent_report_id,
        )

        content = ReportContent(
            metadata=metadata,
            executive_findings=tuple(findings),
            kpis=tuple(kpis),
            sections=sections,
            quality_rows=tuple(q_rows),
            exception_rows=tuple(e_rows),
            reconciliation_rows=tuple(r_rows),
            methodology=methodology,
            lineage=lineage,
        )
        return content, template, instance


class ReportGenerationService:
    """Orchestrates validated rendering, post-render verification, staging & E9 registration."""

    def __init__(
        self,
        preparation_service: ReportPreparationService,
        storage: LocalStorageBackend | TenantScopedStorageBackend,
        *,
        artifact_registry: ArtifactRegistry | None = None,
    ) -> None:
        if artifact_registry is not None:
            assert_registry_context_match(
                preparation_service._templates.context,
                artifact_registry.context,
                label="ReportGenerationService",
            )
        self._prep = preparation_service
        self._storage = storage
        self._artifacts = artifact_registry
        self._idempotency: dict[str, ReportGenerationResult] = {}

    def generate(
        self,
        request: ReportGenerationRequest,
        *,
        model: AnalyticalModelVersion | None = None,
        calculation_results: Sequence[CalculationResult] = (),
        reconciliation_result: ReconciliationExecutionResult | None = None,
        detail_tables: Sequence[ReportTable] = (),
        approved_commentary: Sequence[str] = (),
        data_freshness: str = "Not specified",
        cancel_check: Callable[[], bool] | None = None,
    ) -> ReportGenerationResult:
        """Prepare, render, independently validate, publish & register requested formats."""
        t0 = time.monotonic()
        if cancel_check is not None and cancel_check():
            return ReportGenerationResult(
                report_id=request.report_id,
                report_version=request.report_version,
                parent_report_id=request.parent_report_id,
                job_id=request.job_id,
                execution_id=request.execution_id,
                delivery_status=ReportDeliveryStatus.CANCELLED,
                release_eligibility=ReleaseEligibility.BLOCKED,
                artifacts=(),
                warnings=("Report generation cancelled prior to execution.",),
                errors=(),
                lineage={"report_id": request.report_id.value},
            )

        idem_key = canonical_sha256(
            {
                "tenant": request.tenant_id,
                "template": f"{request.template_id.value}@{request.template_version}",
                "instance": f"{request.instance_id.value}@cv{request.config_version}",
                "period": request.reporting_period,
                "formats": sorted(f.value for f in request.requested_formats),
                "policy": request.delivery_policy.value,
                "export_cfg": request.export_config.fingerprint(),
                "calcs": sorted(c.result_id.value for c in calculation_results),
                "rec": reconciliation_result.result_id.value if reconciliation_result else None,
                "report_version": request.report_version,
            }
        )
        if idem_key in self._idempotency:
            prior = self._idempotency[idem_key]
            return replace(prior, cache_hit=True)

        content, _template, _instance = self._prep.prepare_content(
            request,
            model=model,
            calculation_results=calculation_results,
            reconciliation_result=reconciliation_result,
            detail_tables=detail_tables,
            approved_commentary=approved_commentary,
            data_freshness=data_freshness,
        )

        # Render inside isolated staging directory first; never publish partial outputs!
        stage_rel = f"reports/_staging/{request.report_id.value}"
        final_rel = (
            f"reports/{request.tenant_id}/{request.report_id.value}_v{request.report_version}"
        )
        stage_dir, _stage_key = resolve_tenant_write_target(
            self._storage,
            stage_rel,
            context=self._prep._templates.context,
            label="ReportGenerationService",
        )
        final_dir, final_key = resolve_tenant_write_target(
            self._storage,
            final_rel,
            context=self._prep._templates.context,
            label="ReportGenerationService",
        )
        if final_dir.exists():
            raise DataError(
                f"Report version '{request.report_id.value}_v{request.report_version}' already "
                "published; increment report_version instead of overwriting.",
                code=ErrorCode.CONFLICTING_SOURCE_VERSION,
            )

        staged_items: list[tuple[GeneratedReportArtifact, Path]] = []
        stage_dir.mkdir(parents=True, exist_ok=True)
        try:
            deadline = t0 + request.export_config.timeout_seconds
            for fmt in request.requested_formats:
                if time.monotonic() > deadline:
                    raise ProcessingError(
                        "Report generation timed out.",
                        code=ErrorCode.TIMEOUT_ERROR,
                    )
                if fmt is ReportOutputFormat.XLSX:
                    rel_name = f"{request.template_id.value}_v{request.report_version}.xlsx"
                    out_p = stage_dir / rel_name
                    written, sheet_names = render_report_xlsx(
                        out_p, rel_name, content, config=request.export_config
                    )
                    note = validate_xlsx_file(out_p, expected_sheet_names=sheet_names)
                    staged_items.append(
                        (
                            GeneratedReportArtifact(
                                output_format=ReportOutputFormat.XLSX,
                                relative_name=rel_name,
                                file_format="xlsx",
                                mime_type=written.mime_type,
                                size_bytes=written.size_bytes,
                                sha256=written.sha256,
                                record_count=written.record_count,
                                validated=True,
                                validation_notes=note,
                            ),
                            out_p,
                        )
                    )
                elif fmt is ReportOutputFormat.CSV:
                    csv_dir = stage_dir / "csv"
                    csv_files = render_report_csvs(
                        csv_dir, content, config=request.export_config
                    )
                    for wf in csv_files:
                        note = validate_csv_file(
                            wf.path,
                            expected_row_count=wf.record_count,
                            delimiter=request.export_config.csv_delimiter,
                            include_bom=request.export_config.csv_include_bom,
                        )
                        staged_items.append(
                            (
                                GeneratedReportArtifact(
                                    output_format=ReportOutputFormat.CSV,
                                    relative_name=f"csv/{wf.relative_name}",
                                    file_format="csv",
                                    mime_type=wf.mime_type,
                                    size_bytes=wf.size_bytes,
                                    sha256=wf.sha256,
                                    record_count=wf.record_count,
                                    validated=True,
                                    validation_notes=note,
                                ),
                                wf.path,
                            )
                        )
                elif fmt is ReportOutputFormat.PDF:
                    rel_name = f"{request.template_id.value}_v{request.report_version}.pdf"
                    out_p = stage_dir / rel_name
                    sz, pages = render_report_pdf(
                        out_p, content, config=request.export_config
                    )
                    note = validate_pdf_file(
                        out_p,
                        required_text_markers=("Report Metadata", "Methodology"),
                    )
                    staged_items.append(
                        (
                            GeneratedReportArtifact(
                                output_format=ReportOutputFormat.PDF,
                                relative_name=rel_name,
                                file_format="pdf",
                                mime_type="application/pdf",
                                size_bytes=sz,
                                sha256=_sha256_file(out_p),
                                record_count=pages,
                                validated=True,
                                validation_notes=note,
                            ),
                            out_p,
                        )
                    )

            # Promote entire validated staging directory atomically.
            final_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(stage_dir), str(final_dir))
        except Exception:
            if stage_dir.exists():
                storage_root = (
                    self._storage.tenant_root_dir
                    if isinstance(self._storage, TenantScopedStorageBackend)
                    else self._storage.root_dir
                )
                safe_rmtree_under_root(storage_root, stage_dir)
            raise

        # Register validated artifacts in shared E9 ArtifactRegistry.
        registered: list[GeneratedReportArtifact] = []
        pub_status = (
            PublicationStatus.PUBLISHED
            if content.metadata.delivery_status
            in {ReportDeliveryStatus.APPROVED, ReportDeliveryStatus.APPROVED_WITH_WARNINGS}
            else PublicationStatus.STAGED
        )
        val_status = (
            ArtifactValidationStatus.WARNING
            if content.metadata.warnings
            else ArtifactValidationStatus.VALID
        )
        for idx, (art, _staged_path) in enumerate(staged_items, start=1):
            art_id: str | None = None
            if self._artifacts is not None:
                art_id = f"art_{request.report_id.value[5:17]}_{idx:02d}"
                self._artifacts.register_artifact(
                    ArtifactRecord(
                        artifact_id=art_id,
                        execution_id=request.execution_id.value,
                        job_id=request.job_id.value,
                        artifact_name=art.relative_name.replace("/", "_"),
                        logical_name=art.relative_name,
                        artifact_type=ArtifactType.EXECUTION_SUMMARY
                        if art.output_format is ReportOutputFormat.PDF
                        else ArtifactType.PROCESSED_DATA,
                        original_filename=Path(art.relative_name).name,
                        storage_key=f"{final_key}/{art.relative_name}",
                        file_format=art.file_format,
                        mime_type=art.mime_type,
                        size_bytes=art.size_bytes,
                        sha256=art.sha256,
                        created_at=utc_now(),
                        artifact_version=str(request.report_version),
                        source_stage="rbi_report_generation",
                        lineage_ref=(
                            f"{request.template_id.value}@{request.template_version}"
                            f":{content.metadata.delivery_status.value}"
                        ),
                        validation_status=val_status,
                        publication_status=pub_status,
                        record_count=art.record_count,
                        tenant_id=self._artifacts.tenant_id,
                    )
                )
            registered.append(replace(art, artifact_id=art_id))

        result = ReportGenerationResult(
            report_id=request.report_id,
            report_version=request.report_version,
            parent_report_id=request.parent_report_id,
            job_id=request.job_id,
            execution_id=request.execution_id,
            delivery_status=content.metadata.delivery_status,
            release_eligibility=content.metadata.release_eligibility,
            artifacts=tuple(registered),
            warnings=content.metadata.warnings,
            errors=(),
            lineage=content.lineage,
        )
        self._idempotency[idem_key] = result

        ctx = LogContext(
            component="reporting.export",
            job_id=request.job_id.value,
            execution_id=request.execution_id.value,
            stage="rbi_report_generation",
        )
        _logger.info(
            "RBI-8 report generation completed",
            extra=ctx.to_extra(
                report_id=request.report_id.value,
                template_id=request.template_id.value,
                delivery_status=result.delivery_status.value,
                artifact_count=len(registered),
            ),
        )
        return result
