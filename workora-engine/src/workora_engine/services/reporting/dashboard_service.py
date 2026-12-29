"""Dashboard dataset preparation, validation & vendor-neutral package service (RBI-9)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from workora_engine.core.security import safe_rmtree_under_root
from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.core.status import ExceptionSeverity
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    PublicationStatus,
)
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.reporting.calc_models import CalculationResult
from workora_engine.services.reporting.dashboard_models import (
    CustomerDashboardConfig,
    DashboardDataset,
    DashboardDatasetId,
    DashboardDefinition,
    DashboardPackageId,
    DashboardPackageResult,
    DashboardValidationIssue,
    DashboardValidationReport,
)
from workora_engine.services.reporting.dashboard_registry import DashboardRegistry
from workora_engine.services.reporting.dashboard_specs import (
    validate_drilldown_against_model,
    validate_visualisation_spec,
)
from workora_engine.services.reporting.modelling_models import AnalyticalModelVersion
from workora_engine.services.reporting.reconciliation_models import (
    ReconciliationExecutionResult,
    ReleaseEligibility,
)
from workora_engine.services.reporting.template_models import (
    TemplateLifecycleStatus,
    TemplateReadinessStatus,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant import assert_registry_context_match
from workora_engine.storage.tenant_local import (
    TenantScopedStorageBackend,
    resolve_tenant_write_target,
)

_logger = get_logger("reporting.dashboard")


def _write_json_file(target: Path, payload: Any) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
    sha = hashlib.sha256(encoded).hexdigest()
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".rbidp_", delete=False
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise InfrastructureError(
            f"Failed writing dashboard package file: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    return sha


class DashboardDataPreparationService:
    """Transforms verified RBI-5/RBI-6 outputs into dashboard datasets (zero KPI math)."""

    def __init__(self, *, max_rows_per_dataset: int = 50_000) -> None:
        self._max_rows = max_rows_per_dataset
        self._cache: dict[str, dict[str, DashboardDataset]] = {}

    def prepare_datasets(
        self,
        definition: DashboardDefinition,
        config: CustomerDashboardConfig,
        *,
        calculation_results: Sequence[CalculationResult] = (),
        reconciliation_result: ReconciliationExecutionResult | None = None,
        extra_datasets: Mapping[str, DashboardDataset] | None = None,
        data_freshness: str = "Not specified",
    ) -> dict[str, DashboardDataset]:
        """Prepare immutable dashboard-ready datasets with exact Decimal & lineage."""
        cfg_ref = f"{config.config_id.value}@cv{config.config_version}"
        cache_key = canonical_sha256(
            {
                "dash": definition.definition_fingerprint(),
                "cfg": config.snapshot_fingerprint(),
                "calcs": sorted(c.result_id.value for c in calculation_results),
                "rec": reconciliation_result.result_id.value if reconciliation_result else None,
                "extra": sorted((extra_datasets or {}).keys()),
            }
        )
        if cache_key in self._cache and not extra_datasets:
            return dict(self._cache[cache_key])

        datasets: dict[str, DashboardDataset] = {}
        quality_status = (
            reconciliation_result.summary.outcome_status.value
            if reconciliation_result is not None
            else "UNASSESSED"
        )
        calc_refs = tuple(c.execution_id.value for c in calculation_results)
        metric_vers = {c.metric_name: c.metric_version for c in calculation_results}
        active_cur = (
            config.display_currency
            or (calculation_results[0].currency if calculation_results else None)
        )

        # 1. KPI summary dataset directly from verified RBI-5 outputs.
        if calculation_results:
            kpi_rows = tuple(
                {
                    "metric_name": c.metric_name,
                    "metric_version": c.metric_version,
                    "value": c.overall_value,
                    "formatted_value": c.overall_formatted,
                    "currency": c.currency or "",
                    "period": (
                        c.reporting_period.label
                        if c.reporting_period
                        else config.reporting_period
                    ),
                    "status": c.status.value,
                }
                for c in calculation_results
            )
            datasets["kpi_summary"] = DashboardDataset(
                dataset_id=DashboardDatasetId.generate(),
                logical_name="kpi_summary",
                dashboard_id=definition.dashboard_id.value,
                dashboard_version=definition.version,
                config_ref=cfg_ref,
                source_dataset_refs=(),
                model_version=calculation_results[0].lineage.model_version,
                metric_versions=metric_vers,
                calculation_execution_refs=calc_refs,
                reporting_period=config.reporting_period,
                dimensions=("metric_name",),
                measures=("value",),
                data_grain="metric_period",
                field_types={
                    "metric_name": "TEXT",
                    "metric_version": "TEXT",
                    "value": "DECIMAL",
                    "formatted_value": "TEXT",
                    "currency": "TEXT",
                    "period": "TEXT",
                    "status": "TEXT",
                },
                rows=kpi_rows,
                row_count=len(kpi_rows),
                data_freshness=data_freshness,
                quality_status=quality_status,
                currency=active_cur,
            )

            # 2. Category breakdown dataset from grouped RBI-5 cells (if present).
            bd_rows: list[dict[str, Any]] = []
            for c in calculation_results:
                if not c.dimensions:
                    continue
                for cell in c.cells[: self._max_rows]:
                    dim_label = " | ".join(
                        str(cell.group_key.get(d, "")) for d in c.dimensions
                    )
                    bd_rows.append(
                        {
                            "metric_name": c.metric_name,
                            "dimension": dim_label,
                            "value": cell.raw_value,
                            "row_count": cell.source_row_count,
                            "status": cell.status.value,
                        }
                    )
            if bd_rows:
                datasets["category_breakdown"] = DashboardDataset(
                    dataset_id=DashboardDatasetId.generate(),
                    logical_name="category_breakdown",
                    dashboard_id=definition.dashboard_id.value,
                    dashboard_version=definition.version,
                    config_ref=cfg_ref,
                    source_dataset_refs=(),
                    model_version=calculation_results[0].lineage.model_version,
                    metric_versions=metric_vers,
                    calculation_execution_refs=calc_refs,
                    reporting_period=config.reporting_period,
                    dimensions=("metric_name", "dimension"),
                    measures=("value",),
                    data_grain="metric_dimension",
                    field_types={
                        "metric_name": "TEXT",
                        "dimension": "TEXT",
                        "value": "DECIMAL",
                        "row_count": "INTEGER",
                        "status": "TEXT",
                    },
                    rows=tuple(bd_rows[: self._max_rows]),
                    row_count=min(len(bd_rows), self._max_rows),
                    data_freshness=data_freshness,
                    quality_status=quality_status,
                    currency=active_cur,
                )

        # 3. Quality, reconciliation & exception datasets from RBI-6.
        if reconciliation_result is not None:
            qscore = reconciliation_result.summary.quality_score
            q_rows: list[dict[str, Any]] = [
                {"metric": "overall_quality_score", "value": qscore.overall_score}
            ]
            for ck, cv in sorted(qscore.component_scores.items()):
                q_rows.append({"metric": ck, "value": cv})
            datasets["quality_summary"] = DashboardDataset(
                dataset_id=DashboardDatasetId.generate(),
                logical_name="quality_summary",
                dashboard_id=definition.dashboard_id.value,
                dashboard_version=definition.version,
                config_ref=cfg_ref,
                source_dataset_refs=(reconciliation_result.lineage.source_dataset_ref,),
                model_version=reconciliation_result.lineage.model_version,
                metric_versions=metric_vers,
                calculation_execution_refs=calc_refs,
                reporting_period=config.reporting_period,
                dimensions=("metric",),
                measures=("value",),
                data_grain="quality_dimension",
                field_types={"metric": "TEXT", "value": "DECIMAL"},
                rows=tuple(q_rows),
                row_count=len(q_rows),
                data_freshness=data_freshness,
                quality_status=quality_status,
            )

            s = reconciliation_result.summary
            r_rows = (
                {
                    "reconciliation_id": reconciliation_result.reconciliation_id.value,
                    "outcome_status": s.outcome_status.value,
                    "release_eligibility": (
                        reconciliation_result.release_assessment.eligibility.value
                    ),
                    "matched_records": s.matched_records,
                    "unmatched_source": s.unmatched_source,
                    "unmatched_target": s.unmatched_target,
                    "conflicting_records": s.conflicting_records,
                },
            )
            datasets["reconciliation_summary"] = DashboardDataset(
                dataset_id=DashboardDatasetId.generate(),
                logical_name="reconciliation_summary",
                dashboard_id=definition.dashboard_id.value,
                dashboard_version=definition.version,
                config_ref=cfg_ref,
                source_dataset_refs=(
                    reconciliation_result.lineage.source_dataset_ref,
                    reconciliation_result.lineage.target_dataset_ref,
                ),
                model_version=reconciliation_result.lineage.model_version,
                metric_versions=metric_vers,
                calculation_execution_refs=calc_refs,
                reporting_period=config.reporting_period,
                dimensions=("reconciliation_id",),
                measures=("matched_records",),
                data_grain="reconciliation_run",
                field_types={
                    "reconciliation_id": "IDENTIFIER",
                    "outcome_status": "TEXT",
                    "release_eligibility": "TEXT",
                    "matched_records": "INTEGER",
                    "unmatched_source": "INTEGER",
                    "unmatched_target": "INTEGER",
                    "conflicting_records": "INTEGER",
                },
                rows=r_rows,
                row_count=1,
                data_freshness=data_freshness,
                quality_status=quality_status,
            )

            exc_rows = tuple(
                {
                    "exception_id": e.exception_id.value,
                    "severity": e.severity.value,
                    "category": e.exception_category,
                    "status": e.status.value,
                    "variance": e.variance or "",
                }
                for e in reconciliation_result.exceptions[: self._max_rows]
            )
            datasets["exceptions"] = DashboardDataset(
                dataset_id=DashboardDatasetId.generate(),
                logical_name="exceptions",
                dashboard_id=definition.dashboard_id.value,
                dashboard_version=definition.version,
                config_ref=cfg_ref,
                source_dataset_refs=(reconciliation_result.lineage.source_dataset_ref,),
                model_version=reconciliation_result.lineage.model_version,
                metric_versions=metric_vers,
                calculation_execution_refs=calc_refs,
                reporting_period=config.reporting_period,
                dimensions=("severity", "category"),
                measures=(),
                data_grain="exception_record",
                field_types={
                    "exception_id": "IDENTIFIER",
                    "severity": "TEXT",
                    "category": "TEXT",
                    "status": "TEXT",
                    "variance": "TEXT",
                },
                rows=exc_rows,
                row_count=len(exc_rows),
                data_freshness=data_freshness,
                quality_status=quality_status,
            )

        if extra_datasets:
            for k, ds in extra_datasets.items():
                datasets[k] = ds
        if not extra_datasets:
            self._cache[cache_key] = dict(datasets)
        return datasets


def validate_dashboard_bundle(
    definition: DashboardDefinition,
    config: CustomerDashboardConfig,
    datasets: Mapping[str, DashboardDataset],
    *,
    model: AnalyticalModelVersion | None = None,
    reconciliation_result: ReconciliationExecutionResult | None = None,
) -> DashboardValidationReport:
    """Validate definition, customer config, datasets, visuals, drill-downs & RBI-6 status."""
    issues: list[DashboardValidationIssue] = []
    fallbacks: dict[str, str] = {}

    if definition.readiness_status is TemplateReadinessStatus.CATALOGUE_ONLY:
        issues.append(
            DashboardValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.CONFIGURATION_ERROR,
                component="readiness",
                message=f"Dashboard '{definition.dashboard_id.value}' is CATALOGUE_ONLY.",
                blocking=True,
            )
        )
    if definition.lifecycle_status in {
        TemplateLifecycleStatus.DEPRECATED,
        TemplateLifecycleStatus.ARCHIVED,
    }:
        issues.append(
            DashboardValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                component="lifecycle",
                message=f"Dashboard version is {definition.lifecycle_status.value}.",
                blocking=True,
            )
        )
    if (
        config.dashboard_id != definition.dashboard_id
        or config.dashboard_version != definition.version
    ):
        issues.append(
            DashboardValidationIssue(
                severity=ExceptionSeverity.ERROR,
                code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                component="config",
                message="Customer configuration dashboard ID/version mismatch.",
                blocking=True,
            )
        )

    hidden = set(config.hidden_component_ids)
    for comp in definition.components:
        if comp.component_id in hidden:
            continue
        c_issues, fb = validate_visualisation_spec(comp, datasets)
        issues.extend(c_issues)
        if fb is not None:
            fallbacks[comp.component_id] = fb.value

    if model is not None:
        for dd in definition.drilldowns:
            issues.extend(
                validate_drilldown_against_model(
                    dd, model, allowed_access_tags=config.allowed_access_tags
                )
            )

    if (
        reconciliation_result is not None
        and reconciliation_result.release_assessment.eligibility is ReleaseEligibility.BLOCKED
    ):
        issues.append(
            DashboardValidationIssue(
                severity=ExceptionSeverity.CRITICAL,
                code=ErrorCode.RECONCILIATION_MISMATCH,
                component="reconciliation",
                message="RBI-6 release eligibility is BLOCKED; dashboard cannot be approved.",
                blocking=True,
            )
        )

    return DashboardValidationReport(
        valid=not any(i.blocking for i in issues),
        issues=tuple(issues),
        fallback_components=fallbacks,
    )


class DashboardPackageService:
    """Packages validated vendor-neutral dashboard bundles with SHA-256 manifest & E9."""

    def __init__(
        self,
        registry: DashboardRegistry,
        storage: LocalStorageBackend | TenantScopedStorageBackend,
        *,
        artifact_registry: ArtifactRegistry | None = None,
    ) -> None:
        if artifact_registry is not None:
            assert_registry_context_match(
                registry.context,
                artifact_registry.context,
                label="DashboardPackagingService",
            )
        self._registry = registry
        self._storage = storage
        self._artifacts = artifact_registry
        self._idempotency: dict[str, DashboardPackageResult] = {}

    def build_package(
        self,
        definition: DashboardDefinition,
        config: CustomerDashboardConfig,
        datasets: Mapping[str, DashboardDataset],
        *,
        model: AnalyticalModelVersion | None = None,
        reconciliation_result: ReconciliationExecutionResult | None = None,
        allow_blocked_diagnostic: bool = False,
        job_id: JobId | None = None,
        execution_id: ExecutionId | None = None,
    ) -> DashboardPackageResult:
        """Validate, atomically stage, verify manifest checksums & register dashboard package."""
        r_job = job_id or JobId.generate()
        r_exec = execution_id or ExecutionId.generate()
        stored_cfg = self._registry.get_config(
            config.config_id,
            tenant_id=config.tenant_id,
            config_version=config.config_version,
        )
        if stored_cfg.tenant_id != config.tenant_id:
            raise SecurityError(
                "Cross-tenant dashboard package request rejected.",
                code=ErrorCode.ACCESS_VIOLATION,
            )

        validation = validate_dashboard_bundle(
            definition,
            stored_cfg,
            datasets,
            model=model,
            reconciliation_result=reconciliation_result,
        )
        eligibility = (
            reconciliation_result.release_assessment.eligibility
            if reconciliation_result is not None
            else ReleaseEligibility.REVIEW_REQUIRED
        )
        if not validation.valid:
            only_recon_blocked = all(
                i.component == "reconciliation" for i in validation.issues if i.blocking
            )
            if not (allow_blocked_diagnostic and only_recon_blocked):
                msgs = "; ".join(i.message for i in validation.issues if i.blocking)
                if only_recon_blocked:
                    raise DataError(
                        f"Dashboard bundle validation failed: {msgs}",
                        code=ErrorCode.RECONCILIATION_MISMATCH,
                    )
                raise ProcessingError(
                    f"Dashboard bundle validation failed: {msgs}",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )

        idem_key = canonical_sha256(
            {
                "dash": definition.definition_fingerprint(),
                "cfg": stored_cfg.snapshot_fingerprint(),
                "ds": sorted((k, d.dataset_id.value) for k, d in datasets.items()),
                "elig": eligibility.value,
                "diag": allow_blocked_diagnostic,
            }
        )
        if idem_key in self._idempotency:
            return replace(self._idempotency[idem_key], cache_hit=True)

        pkg_id = DashboardPackageId.generate()
        stage_rel = f"dashboards/_staging/{pkg_id.value}"
        final_rel = f"dashboards/{stored_cfg.tenant_id}/{pkg_id.value}"
        stage_dir, _stage_key = resolve_tenant_write_target(
            self._storage,
            stage_rel,
            context=self._registry.context,
            label="DashboardPackagingService",
        )
        final_dir, final_key = resolve_tenant_write_target(
            self._storage,
            final_rel,
            context=self._registry.context,
            label="DashboardPackagingService",
        )
        checksums: dict[str, str] = {}
        try:
            checksums["definition.json"] = _write_json_file(
                stage_dir / "definition.json", definition.to_dict()
            )
            checksums["config.json"] = _write_json_file(
                stage_dir / "config.json", stored_cfg.to_dict()
            )
            checksums["visualisations.json"] = _write_json_file(
                stage_dir / "visualisations.json",
                {
                    "components": [c.to_dict() for c in definition.components],
                    "fallback_components": dict(validation.fallback_components),
                },
            )
            checksums["filters.json"] = _write_json_file(
                stage_dir / "filters.json", [f.to_dict() for f in definition.filters]
            )
            checksums["drilldowns.json"] = _write_json_file(
                stage_dir / "drilldowns.json", [d.to_dict() for d in definition.drilldowns]
            )
            checksums["quality_reconciliation.json"] = _write_json_file(
                stage_dir / "quality_reconciliation.json",
                {
                    "release_eligibility": eligibility.value,
                    "validation": validation.to_dict(),
                    "reconciliation": (
                        reconciliation_result.summary.to_dict()
                        if reconciliation_result is not None
                        else None
                    ),
                },
            )
            for ds_name, ds in sorted(datasets.items()):
                rel_ds = f"datasets/{ds_name}.json"
                checksums[rel_ds] = _write_json_file(stage_dir / rel_ds, ds.to_dict())

            manifest_payload = {
                "package_id": pkg_id.value,
                "dashboard_id": definition.dashboard_id.value,
                "dashboard_version": definition.version,
                "config_ref": f"{stored_cfg.config_id.value}@cv{stored_cfg.config_version}",
                "release_eligibility": eligibility.value,
                "vendor_neutral_schema": "workora.dashboard.package.v1",
                "files": dict(sorted(checksums.items())),
                "created_at": utc_now().isoformat(),
            }
            manifest_sha = _write_json_file(stage_dir / "manifest.json", manifest_payload)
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

        art_id: str | None = None
        if self._artifacts is not None:
            art_id = f"art_{pkg_id.value[6:18]}_dpk"
            m_path = final_dir / "manifest.json"
            self._artifacts.register_artifact(
                ArtifactRecord(
                    artifact_id=art_id,
                    execution_id=r_exec.value,
                    job_id=r_job.value,
                    artifact_name=f"{pkg_id.value}_manifest.json",
                    logical_name=f"dashboard_{definition.dashboard_id.value}_manifest.json",
                    artifact_type=ArtifactType.MANIFEST,
                    original_filename="manifest.json",
                    storage_key=f"{final_key}/manifest.json",
                    file_format="json",
                    mime_type="application/json",
                    size_bytes=m_path.stat().st_size,
                    sha256=manifest_sha,
                    created_at=utc_now(),
                    artifact_version=definition.version,
                    source_stage="rbi_dashboard_packaging",
                    lineage_ref=f"{definition.dashboard_id.value}@{definition.version}",
                    validation_status=(
                        ArtifactValidationStatus.VALID
                        if validation.valid
                        else ArtifactValidationStatus.WARNING
                    ),
                    publication_status=(
                        PublicationStatus.PUBLISHED
                        if eligibility
                        in {ReleaseEligibility.ELIGIBLE, ReleaseEligibility.ELIGIBLE_WITH_WARNINGS}
                        else PublicationStatus.STAGED
                    ),
                    record_count=len(datasets),
                    tenant_id=self._artifacts.tenant_id,
                )
            )

        q_status = (
            reconciliation_result.summary.outcome_status.value
            if reconciliation_result is not None
            else "UNASSESSED"
        )
        result = DashboardPackageResult(
            package_id=pkg_id,
            dashboard_id=definition.dashboard_id.value,
            dashboard_version=definition.version,
            config_ref=f"{stored_cfg.config_id.value}@cv{stored_cfg.config_version}",
            release_eligibility=eligibility,
            quality_status=q_status,
            package_dir=final_key,
            file_checksums=checksums,
            manifest_sha256=manifest_sha,
            artifact_id=art_id,
        )
        self._idempotency[idem_key] = result

        ctx = LogContext(
            component="reporting.dashboard",
            job_id=r_job.value,
            execution_id=r_exec.value,
            stage="rbi_dashboard_packaging",
        )
        _logger.info(
            "RBI-9 dashboard package built",
            extra=ctx.to_extra(
                package_id=pkg_id.value,
                dashboard_id=definition.dashboard_id.value,
                release_eligibility=eligibility.value,
                datasets=len(datasets),
            ),
        )
        return result
