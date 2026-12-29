"""Concrete 8-stage data processing pipeline wiring E1-E7 modules (Milestone E8)."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from workora_engine.core.config import LimitsConfig, RetryConfig
from workora_engine.core.security import safe_rmtree_under_root
from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
)
from workora_engine.core.models import ExecutionId, JobId, OutputArtifactRef, canonical_sha256
from workora_engine.core.status import QualityStatus
from workora_engine.exceptions.reports import publish_quality_reports
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.ingestion.service import ingest_files
from workora_engine.processing.execution import ExecutionContext
from workora_engine.processing.models import (
    PipelineConfig,
    PipelineExecutionManifest,
    PipelineExecutionResult,
    ReexecutionPolicy,
    ResourceLimits,
    StageId,
    StageOutput,
)
from workora_engine.processing.orchestrator import PipelineOrchestrator, StageHandler
from workora_engine.privacy.models import EffectivePrivacyPolicy, ProcessingMode
from workora_engine.schema import (
    ApprovedSchemaDefinition,
    MappingPolicy,
    ProfilingConfig,
    compare_multiple_schemas,
    detect_schema_drift,
    discover_schemas_from_ingestion,
    map_schema_columns,
)
from workora_engine.services.data_processing import (
    ConsolidationConfig,
    ConsolidationResult,
    ConsolidationSource,
    DeduplicationConfig,
    DeduplicationResult,
    ReconciliationConfig,
    ReconciliationResult,
    consolidate_datasets,
    deduplicate_records,
    load_source_records_from_csv,
    publish_deduplication_outputs,
    publish_reconciliation_outputs,
    reconcile_datasets,
)
from workora_engine.storage.interfaces import MetadataStore
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant_local import require_isolated_local_storage
from workora_engine.validation import (
    CustomValidatorRegistry,
    QualityAssessmentConfig,
    QualityAssessmentReport,
    assess_data_quality,
)


@dataclass(frozen=True, slots=True)
class DataProcessingPipelineInputs:
    """Bundled validated sub-configurations for the E1-E7 data processing pipeline."""

    limits: LimitsConfig
    mapping_policy: MappingPolicy
    consolidation_config: ConsolidationConfig
    quality_config: QualityAssessmentConfig
    profiling_config: ProfilingConfig | None = None
    approved_baseline_schema: ApprovedSchemaDefinition | None = None
    deduplication_config: DeduplicationConfig | None = None
    reconciliation_config: ReconciliationConfig | None = None
    reconciliation_source_b_csv: Path | None = None
    validator_registry: CustomValidatorRegistry | None = None
    reference_datasets: dict[str, list[dict[str, str]]] | None = None
    dataset_id: str = "consolidated"
    privacy_policy: EffectivePrivacyPolicy | None = None

    @property
    def effective_processing_mode(self) -> ProcessingMode:
        if self.privacy_policy is None:
            return ProcessingMode.PRIVATE_NO_EXTERNAL_AI
        return self.privacy_policy.processing_mode

    def subconfig_fingerprint(self) -> str:
        return canonical_sha256(
            {
                "limits": self.limits.to_canonical_dict(),
                "mapping_version": self.mapping_policy.schema_version,
                "consolidation": self.consolidation_config.config_fingerprint(),
                "quality": self.quality_config.config_fingerprint(),
                "deduplication": (
                    self.deduplication_config.config_fingerprint()
                    if self.deduplication_config is not None
                    else ""
                ),
                "reconciliation": (
                    self.reconciliation_config.config_fingerprint()
                    if self.reconciliation_config is not None
                    else ""
                ),
                "dataset_id": self.dataset_id,
            }
        )


def _strict_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean.")
    return value


def _strict_int(value: Any, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}.")
    return value


def load_pipeline_config(path: Path) -> PipelineConfig:
    """Load and strictly validate a PipelineConfig JSON configuration file."""
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported pipeline config extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "Pipeline configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse pipeline config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(raw, dict):
        raise ProcessingError(
            "Pipeline config root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    allowed = {
        "pipeline_name",
        "pipeline_version",
        "config_version",
        "enabled_stages",
        "retry",
        "resources",
        "reexecution_policy",
        "reject_on_any_input_rejection",
        "halt_on_mapping_review",
        "halt_on_critical_quality",
        "require_checkpoint_verification",
        "retain_intermediate_on_success",
        "retain_intermediate_on_failure",
        "abandonment_ttl_seconds",
    }
    unknown = sorted(set(raw.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown pipeline config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    try:
        enabled_raw = dict(raw.get("enabled_stages", {}))
        enabled_stages = {
            StageId(str(k).upper()): _strict_bool(v, f"enabled_stages.{k}")
            for k, v in enabled_raw.items()
        }
        retry_raw = dict(raw.get("retry", {}))
        retry_cfg = RetryConfig.from_dict(retry_raw) if retry_raw else PipelineConfig().retry
        res_raw = dict(raw.get("resources", {}))
        default_res = ResourceLimits()
        mem_raw = res_raw.get("max_memory_bytes", default_res.max_memory_bytes)
        resources = ResourceLimits(
            max_file_size_bytes=_strict_int(
                res_raw.get("max_file_size_bytes", default_res.max_file_size_bytes),
                "resources.max_file_size_bytes",
                minimum=1,
            ),
            max_total_input_bytes=_strict_int(
                res_raw.get("max_total_input_bytes", default_res.max_total_input_bytes),
                "resources.max_total_input_bytes",
                minimum=1,
            ),
            max_file_count=_strict_int(
                res_raw.get("max_file_count", default_res.max_file_count),
                "resources.max_file_count",
                minimum=1,
            ),
            max_execution_duration_seconds=_strict_int(
                res_raw.get(
                    "max_execution_duration_seconds", default_res.max_execution_duration_seconds
                ),
                "resources.max_execution_duration_seconds",
                minimum=1,
            ),
            max_memory_bytes=(
                _strict_int(mem_raw, "resources.max_memory_bytes", minimum=1)
                if mem_raw is not None
                else None
            ),
            max_concurrent_jobs=_strict_int(
                res_raw.get("max_concurrent_jobs", default_res.max_concurrent_jobs),
                "resources.max_concurrent_jobs",
                minimum=1,
            ),
            max_concurrent_stages=_strict_int(
                res_raw.get("max_concurrent_stages", default_res.max_concurrent_stages),
                "resources.max_concurrent_stages",
                minimum=1,
            ),
            max_temp_storage_bytes=_strict_int(
                res_raw.get("max_temp_storage_bytes", default_res.max_temp_storage_bytes),
                "resources.max_temp_storage_bytes",
                minimum=1,
            ),
            max_intermediate_bytes=_strict_int(
                res_raw.get("max_intermediate_bytes", default_res.max_intermediate_bytes),
                "resources.max_intermediate_bytes",
                minimum=1,
            ),
            max_retry_attempts=_strict_int(
                res_raw.get("max_retry_attempts", default_res.max_retry_attempts),
                "resources.max_retry_attempts",
                minimum=0,
            ),
        )
        return PipelineConfig(
            pipeline_name=str(raw.get("pipeline_name", "data_processing_pipeline")),
            pipeline_version=str(raw.get("pipeline_version", "0.8.0")),
            config_version=str(raw.get("config_version", "1.0.0")),
            enabled_stages=enabled_stages,
            retry=retry_cfg,
            resources=resources,
            reexecution_policy=ReexecutionPolicy(
                str(raw.get("reexecution_policy", "REJECT_DUPLICATE")).upper()
            ),
            reject_on_any_input_rejection=_strict_bool(
                raw.get("reject_on_any_input_rejection", False),
                "reject_on_any_input_rejection",
            ),
            halt_on_mapping_review=_strict_bool(
                raw.get("halt_on_mapping_review", False),
                "halt_on_mapping_review",
            ),
            halt_on_critical_quality=_strict_bool(
                raw.get("halt_on_critical_quality", True),
                "halt_on_critical_quality",
            ),
            require_checkpoint_verification=_strict_bool(
                raw.get("require_checkpoint_verification", True),
                "require_checkpoint_verification",
            ),
            retain_intermediate_on_success=_strict_bool(
                raw.get("retain_intermediate_on_success", False),
                "retain_intermediate_on_success",
            ),
            retain_intermediate_on_failure=_strict_bool(
                raw.get("retain_intermediate_on_failure", True),
                "retain_intermediate_on_failure",
            ),
            abandonment_ttl_seconds=_strict_int(
                raw.get("abandonment_ttl_seconds", 86_400),
                "abandonment_ttl_seconds",
                minimum=1,
            ),
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise ProcessingError(
            f"Invalid pipeline config value: {exc}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc


def _publish_manifest_local(
    storage: LocalStorageBackend,
    ctx: ExecutionContext,
    manifest: PipelineExecutionManifest,
) -> str:
    root = require_isolated_local_storage(storage, label="data_processing_pipeline")
    staging = (
        root
        / "tmp"
        / ctx.job_id.value
        / ctx.execution_id.value
        / "pipeline_manifest_staging"
    )
    out_dir = root / "outputs" / ctx.job_id.value / ctx.execution_id.value / "pipeline"
    staging.mkdir(parents=True, exist_ok=True)
    os.chmod(staging, 0o700)
    published = False
    try:
        m_bytes = json.dumps(
            manifest.to_dict(), sort_keys=True, indent=2, ensure_ascii=True
        ).encode("utf-8")
        m_tmp = staging / "pipeline_manifest.json"
        m_tmp.write_bytes(m_bytes)
        os.chmod(m_tmp, 0o600)

        s_bytes = json.dumps(
            {
                "job_id": ctx.job_id.value,
                "execution_id": ctx.execution_id.value,
                "status": manifest.execution_status,
                "duration_ms": manifest.duration_ms,
                "stages_completed": len(
                    [
                        s
                        for s in manifest.stages
                        if s["status"] in {"SUCCEEDED", "SUCCEEDED_WITH_WARNINGS"}
                    ]
                ),
                "outputs_count": len(manifest.output_files),
                "finalisation_status": manifest.finalisation_status,
                "warnings_count": len(manifest.warning_summary),
                "errors_count": len(manifest.error_summary),
            },
            sort_keys=True,
            indent=2,
            ensure_ascii=True,
        ).encode("utf-8")
        s_tmp = staging / "execution_summary.json"
        s_tmp.write_bytes(s_bytes)
        os.chmod(s_tmp, 0o600)

        out_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(out_dir, 0o700)
        m_dest = out_dir / "pipeline_manifest.json"
        s_dest = out_dir / "execution_summary.json"
        os.replace(m_tmp, m_dest)
        os.replace(s_tmp, s_dest)
        # Re-read manifest to verify integrity after atomic move.
        json.loads(m_dest.read_text(encoding="utf-8"))
        published = True
        return m_dest.relative_to(root).as_posix()
    except (OSError, ValueError) as exc:
        raise InfrastructureError(
            f"Failed to publish pipeline manifest: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL
            if isinstance(exc, OSError) and exc.errno == 28
            else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    finally:
        if staging.exists():
            safe_rmtree_under_root(root, staging)
        if not published and out_dir.exists():
            safe_rmtree_under_root(root, out_dir)


def build_data_processing_handlers(
    inputs: DataProcessingPipelineInputs,
    storage: LocalStorageBackend,
) -> dict[StageId, StageHandler]:
    """Create the 8 concrete E1-E7 stage adapters sharing zero duplicated engine logic."""

    def _stage_init(ctx: ExecutionContext) -> StageOutput:
        return StageOutput(
            data={"input_count": len(ctx.input_paths)},
            input_refs=tuple(p.name for p in ctx.input_paths),
            metrics={
                "input_files": len(ctx.input_paths),
                "total_input_bytes": sum(p.stat().st_size for p in ctx.input_paths),
                "config_fingerprint": ctx.config.config_fingerprint(),
            },
            lineage_update={"pipeline_version": ctx.config.pipeline_version},
        )

    def _stage_ingest(ctx: ExecutionContext) -> StageOutput:
        ing = ingest_files(
            ctx.input_paths,
            limits=inputs.limits,
            storage=storage,
            job_id=ctx.job_id,
        )
        warnings = tuple(w.message for w in ing.warnings)
        if not ing.accepted_files:
            raise InputError(
                "All submitted files were rejected during E3 ingestion.",
                code=ErrorCode.CORRUPTED_FILE,
                customer_message="None of the submitted files passed validation.",
                stage=StageId.FILE_INGESTION.value,
            )
        if ctx.config.reject_on_any_input_rejection and ing.rejected_files:
            raise InputError(
                f"{len(ing.rejected_files)} file(s) rejected under strict ingestion policy.",
                code=ErrorCode.INVALID_CSV_STRUCTURE,
                customer_message="One or more submitted files failed validation.",
                stage=StageId.FILE_INGESTION.value,
            )
        accepted_keys = tuple(f.storage_key for f in ing.accepted_files if f.storage_key)
        ctx.input_refs = [f.to_input_file_ref() for f in ing.accepted_files]
        return StageOutput(
            data=ing,
            input_refs=tuple(p.name for p in ctx.input_paths),
            output_refs=accepted_keys,
            metrics={
                "accepted_files": len(ing.accepted_files),
                "rejected_files": len(ing.rejected_files),
                "warnings": len(ing.warnings),
            },
            warnings=warnings,
            completed_boundary="ingestion_validated",
            checkpoint_payload={
                "accepted_file_ids": [f.file_id.value for f in ing.accepted_files],
                "accepted_keys": list(accepted_keys),
                "rejected_count": len(ing.rejected_files),
            },
            lineage_update={
                "source_file_ids": [f.file_id.value for f in ing.accepted_files],
                "source_hashes": [f.sha256 for f in ing.accepted_files if f.sha256],
            },
        )

    def _stage_schema(ctx: ExecutionContext) -> StageOutput:
        ing = ctx.stage_outputs[StageId.FILE_INGESTION]
        if not hasattr(ing, "accepted_files"):
            raise ProcessingError(
                "Cannot execute schema discovery from stub checkpoint payload.",
                code=ErrorCode.CHECKPOINT_ERROR,
                stage=StageId.SCHEMA_DISCOVERY.value,
            )
        schemas = discover_schemas_from_ingestion(
            ing,
            storage=storage,
            limits=inputs.limits,
            profiling_config=inputs.profiling_config,
        )
        mapping_reports = tuple(map_schema_columns(s, inputs.mapping_policy) for s in schemas)
        drift_reports = (
            tuple(
                detect_schema_drift(inputs.approved_baseline_schema, s) for s in schemas
            )
            if inputs.approved_baseline_schema is not None
            else ()
        )
        cross_report = (
            compare_multiple_schemas(schemas, mapping_reports=mapping_reports)
            if len(schemas) >= 2
            else None
        )
        warnings: list[str] = []
        for mr in mapping_reports:
            if mr.conflicts:
                raise DataError(
                    f"Mapping conflicts in '{mr.source_file}': {'; '.join(mr.conflicts)}",
                    code=ErrorCode.MAPPING_CONFLICT,
                    stage=StageId.SCHEMA_DISCOVERY.value,
                )
            if mr.required_fields_unmapped:
                raise DataError(
                    f"Required fields unmapped in '{mr.source_file}': "
                    f"{', '.join(mr.required_fields_unmapped)}",
                    code=ErrorCode.REQUIRED_FIELD_UNMAPPED,
                    stage=StageId.SCHEMA_DISCOVERY.value,
                )
            if mr.review_required:
                msg = f"{len(mr.review_required)} mapping(s) in '{mr.source_file}' need review."
                if ctx.config.halt_on_mapping_review:
                    raise DataError(
                        msg,
                        code=ErrorCode.MAPPING_CONFLICT,
                        stage=StageId.SCHEMA_DISCOVERY.value,
                    )
                warnings.append(msg)
        for dr in drift_reports:
            if dr.has_breaking_drift:
                warnings.append(f"Breaking schema drift detected in '{dr.current_source}'.")
        return StageOutput(
            data={
                "schemas": schemas,
                "mapping_reports": mapping_reports,
                "drift_reports": drift_reports,
                "cross_report": cross_report,
            },
            input_refs=tuple(s.source_filename for s in schemas),
            output_refs=tuple(s.schema_id for s in schemas),
            metrics={
                "schemas_discovered": len(schemas),
                "review_required_mappings": sum(len(m.review_required) for m in mapping_reports),
                "breaking_drift_count": sum(1 for d in drift_reports if d.has_breaking_drift),
            },
            warnings=tuple(warnings),
            completed_boundary="schema_mapped",
            checkpoint_payload={
                "schema_fingerprints": [s.fingerprint for s in schemas],
                "schemas_count": len(schemas),
            },
            lineage_update={"schema_fingerprints": [s.fingerprint for s in schemas]},
        )

    def _stage_consolidate(ctx: ExecutionContext) -> StageOutput:
        ing = ctx.stage_outputs[StageId.FILE_INGESTION]
        sch_bundle = ctx.stage_outputs[StageId.SCHEMA_DISCOVERY]
        schemas = sch_bundle["schemas"]
        mapping_reports = sch_bundle["mapping_reports"]
        meta_by_id = {m.file_id.value: m for m in ing.accepted_files}
        sources = tuple(
            ConsolidationSource(
                file_metadata=meta_by_id[s.source_file_id.value],
                schema=s,
                mapping_report=mr,
                worksheet_name=s.worksheet_name,
            )
            for s, mr in zip(schemas, mapping_reports)
            if s.source_file_id is not None and s.source_file_id.value in meta_by_id
        )
        res = consolidate_datasets(
            sources,
            inputs.consolidation_config,
            limits=inputs.limits,
            storage=storage,
            job_id=ctx.job_id,
            execution_id=ctx.execution_id,
            cancellation_check=ctx.is_cancelled,
        )
        if not res.reconciliation_ok:
            raise ProcessingError(
                "E5 consolidation record counts failed reconciliation.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                stage=StageId.STANDARDISATION_CONSOLIDATION.value,
            )
        return StageOutput(
            data=res,
            input_refs=tuple(s.file_metadata.file_id.value for s in sources),
            output_refs=tuple(a.storage_key for a in res.output_artifacts),
            metrics={
                "input_records": res.input_record_count,
                "accepted_records": res.accepted_record_count,
                "warning_records": res.warning_record_count,
                "rejected_records": res.rejected_record_count,
                "output_records": res.output_record_count,
                "reconciliation_ok": res.reconciliation_ok,
            },
            warnings=res.warnings,
            completed_boundary="consolidated",
            checkpoint_payload={
                "output_record_count": res.output_record_count,
                "reconciliation_ok": res.reconciliation_ok,
                "artifact_keys": [a.storage_key for a in res.output_artifacts],
            },
            lineage_update={
                "field_lineage_count": len(res.field_lineage),
                "consolidation_execution_id": res.execution_id.value,
            },
            artifacts=res.output_artifacts,
        )

    def _stage_dedup_recon(ctx: ExecutionContext) -> StageOutput:
        consol: ConsolidationResult = ctx.stage_outputs[StageId.STANDARDISATION_CONSOLIDATION]
        csv_art = next(
            (a for a in consol.output_artifacts if a.artifact_id == "consolidated_csv"),
            None,
        )
        if csv_art is None:
            csv_art = next((a for a in consol.output_artifacts if a.format == "csv"), None)
        if csv_art is None:
            raise ProcessingError(
                "No consolidated CSV artifact available for E6 processing.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                stage=StageId.DEDUPLICATION_RECONCILIATION.value,
            )
        csv_path = storage.resolve_internal_path(csv_art.storage_key)
        records = load_source_records_from_csv(
            csv_path,
            source_dataset_id=inputs.dataset_id,
            source_file_id=consol.execution_id.value,
        )

        dedup_res: DeduplicationResult | None = None
        recon_res: ReconciliationResult | None = None
        artifacts: list[OutputArtifactRef] = []
        warnings: list[str] = []

        if inputs.deduplication_config is not None:
            d_raw = deduplicate_records(
                records,
                inputs.deduplication_config,
                job_id=ctx.job_id,
                execution_id=ctx.execution_id,
            )
            dedup_res = publish_deduplication_outputs(
                d_raw,
                inputs.deduplication_config,
                storage=storage,
                source_file_hashes=(csv_art.sha256,),
            )
            artifacts.extend(dedup_res.output_artifacts)
            if not dedup_res.reconciliation_ok:
                warnings.append("E6 deduplication record reconciliation reported mismatch.")

        if (
            inputs.reconciliation_config is not None
            and inputs.reconciliation_source_b_csv is not None
        ):
            sha_b, _ = compute_sha256_file(inputs.reconciliation_source_b_csv)
            recs_b = load_source_records_from_csv(
                inputs.reconciliation_source_b_csv,
                source_dataset_id=inputs.reconciliation_config.source_b_id,
                source_file_id=sha_b[:16],
                record_id_prefix="srcB",
            )
            r_raw = reconcile_datasets(
                records,
                recs_b,
                inputs.reconciliation_config,
                job_id=ctx.job_id,
                execution_id=ctx.execution_id,
            )
            recon_res = publish_reconciliation_outputs(
                r_raw,
                inputs.reconciliation_config,
                storage=storage,
                source_file_hashes=tuple(sorted({csv_art.sha256, sha_b})),
            )
            artifacts.extend(recon_res.output_artifacts)

        if dedup_res is None and recon_res is None:
            warnings.append(
                "No E6 dedup or reconciliation config supplied; records passed through."
            )

        return StageOutput(
            data={"records": records, "deduplication": dedup_res, "reconciliation": recon_res},
            input_refs=(csv_art.storage_key,),
            output_refs=tuple(a.storage_key for a in artifacts),
            metrics={
                "records_loaded": len(records),
                "duplicate_groups": len(dedup_res.groups) if dedup_res is not None else 0,
                "reconciliation_groups": len(recon_res.groups) if recon_res is not None else 0,
            },
            warnings=tuple(warnings),
            completed_boundary="e6_complete",
            checkpoint_payload={
                "records_loaded": len(records),
                "duplicate_groups": len(dedup_res.groups) if dedup_res is not None else 0,
                "reconciliation_groups": len(recon_res.groups) if recon_res is not None else 0,
            },
            artifacts=tuple(artifacts),
        )

    def _stage_quality(ctx: ExecutionContext) -> StageOutput:
        ing = ctx.stage_outputs[StageId.FILE_INGESTION]
        sch_bundle = ctx.stage_outputs[StageId.SCHEMA_DISCOVERY]
        consol: ConsolidationResult = ctx.stage_outputs[StageId.STANDARDISATION_CONSOLIDATION]
        e6_bundle = ctx.stage_outputs.get(StageId.DEDUPLICATION_RECONCILIATION)
        if e6_bundle is not None:
            records = e6_bundle["records"]
            dedup_res = e6_bundle["deduplication"]
            recon_res = e6_bundle["reconciliation"]
        else:
            csv_art = next(
                (a for a in consol.output_artifacts if a.artifact_id == "consolidated_csv"),
                next((a for a in consol.output_artifacts if a.format == "csv"), None),
            )
            if csv_art is None:
                raise ProcessingError(
                    "No consolidated CSV artifact available for E7 assessment.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                    stage=StageId.DATA_QUALITY_ASSESSMENT.value,
                )
            records = load_source_records_from_csv(
                storage.resolve_internal_path(csv_art.storage_key),
                source_dataset_id=inputs.dataset_id,
                source_file_id=consol.execution_id.value,
            )
            dedup_res = None
            recon_res = None

        q_raw = assess_data_quality(
            records,
            inputs.quality_config,
            dataset_id=inputs.dataset_id,
            job_id=ctx.job_id,
            execution_id=ctx.execution_id,
            reference_datasets=inputs.reference_datasets,
            validator_registry=inputs.validator_registry,
            ingestion_result=ing,
            mapping_reports=sch_bundle["mapping_reports"],
            drift_reports=sch_bundle["drift_reports"],
            consolidation_result=consol,
            deduplication_result=dedup_res,
            reconciliation_result=recon_res,
            cancellation_check=ctx.is_cancelled,
        )
        source_hashes = tuple(sorted({f.sha256 for f in ing.accepted_files if f.sha256}))
        q_pub = publish_quality_reports(
            q_raw,
            inputs.quality_config,
            storage=storage,
            source_file_hashes=source_hashes,
        )
        ctx.job_record = replace(ctx.job_record, quality_status=q_pub.scorecard.quality_status)
        warnings: list[str] = []
        if q_pub.scorecard.quality_status in {
            QualityStatus.PASS_WITH_WARNINGS,
            QualityStatus.REVIEW_REQUIRED,
        }:
            warnings.append(f"Quality status: {q_pub.scorecard.quality_status.value}.")
        if q_pub.scorecard.has_critical_errors and ctx.config.halt_on_critical_quality:
            raise DataError(
                "Critical data quality failures prevent pipeline completion.",
                code=ErrorCode.QUALITY_THRESHOLD_EXCEEDED,
                customer_message="Critical data quality issues were detected; review reports.",
                stage=StageId.DATA_QUALITY_ASSESSMENT.value,
            )
        return StageOutput(
            data=q_pub,
            input_refs=(consol.execution_id.value,),
            output_refs=tuple(a.storage_key for a in q_pub.output_artifacts),
            metrics={
                "total_records_assessed": q_pub.total_records_assessed,
                "total_issues": q_pub.total_issues,
                "overall_score": q_pub.scorecard.overall_score,
                "quality_status": q_pub.scorecard.quality_status.value,
                "has_critical_errors": q_pub.scorecard.has_critical_errors,
                "issues_by_severity": dict(q_pub.issues_by_severity),
            },
            warnings=tuple(warnings),
            completed_boundary="quality_assessed",
            checkpoint_payload={
                "quality_status": q_pub.scorecard.quality_status.value,
                "total_issues": q_pub.total_issues,
                "overall_score": q_pub.scorecard.overall_score,
            },
            artifacts=q_pub.output_artifacts,
        )

    def _stage_final_validation(ctx: ExecutionContext) -> StageOutput:
        consol: ConsolidationResult = ctx.stage_outputs[StageId.STANDARDISATION_CONSOLIDATION]
        q_pub: QualityAssessmentReport = ctx.stage_outputs[StageId.DATA_QUALITY_ASSESSMENT]

        if not consol.reconciliation_ok:
            raise ProcessingError(
                "Consolidation record count reconciliation failed final check.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                stage=StageId.FINAL_VALIDATION.value,
            )
        if not q_pub.integrity.count_reconciled:
            raise ProcessingError(
                "Quality integrity check reported unreconciled record counts.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                stage=StageId.FINAL_VALIDATION.value,
            )
        if not ctx.collected_artifacts:
            raise ProcessingError(
                "No output artifacts produced prior to final validation.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                stage=StageId.FINAL_VALIDATION.value,
            )
        if ctx.lineage_context.get("field_lineage_count", 0) <= 0:
            raise ProcessingError(
                "Missing field lineage records during final validation.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                stage=StageId.FINAL_VALIDATION.value,
            )
        # Re-hash every produced output artifact from disk to prove integrity.
        for art in ctx.collected_artifacts:
            path = storage.resolve_internal_path(art.storage_key)
            actual_sha, actual_size = compute_sha256_file(path)
            if actual_sha != art.sha256 or actual_size != art.size_bytes:
                raise ProcessingError(
                    f"Output artifact integrity mismatch for '{art.artifact_id}'.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                    stage=StageId.FINAL_VALIDATION.value,
                )
        return StageOutput(
            data={"verified_artifacts": len(ctx.collected_artifacts)},
            input_refs=tuple(a.storage_key for a in ctx.collected_artifacts),
            output_refs=tuple(a.storage_key for a in ctx.collected_artifacts),
            metrics={
                "verified_artifacts": len(ctx.collected_artifacts),
                "lineage_verified": True,
                "record_counts_reconciled": True,
            },
        )

    def _stage_delivery_prep(ctx: ExecutionContext) -> StageOutput:
        return StageOutput(
            data={"ready_for_manifest": True, "artifact_count": len(ctx.collected_artifacts)},
            input_refs=tuple(a.storage_key for a in ctx.collected_artifacts),
            metrics={"deliverables_ready": len(ctx.collected_artifacts)},
        )

    return {
        StageId.JOB_INIT: _stage_init,
        StageId.FILE_INGESTION: _stage_ingest,
        StageId.SCHEMA_DISCOVERY: _stage_schema,
        StageId.STANDARDISATION_CONSOLIDATION: _stage_consolidate,
        StageId.DEDUPLICATION_RECONCILIATION: _stage_dedup_recon,
        StageId.DATA_QUALITY_ASSESSMENT: _stage_quality,
        StageId.FINAL_VALIDATION: _stage_final_validation,
        StageId.DELIVERY_PREPARATION: _stage_delivery_prep,
    }


def run_data_processing_pipeline(
    input_paths: Sequence[Path],
    inputs: DataProcessingPipelineInputs,
    pipeline_config: PipelineConfig,
    *,
    storage: LocalStorageBackend,
    metadata_store: MetadataStore | None = None,
    job_id: JobId | None = None,
    execution_id: ExecutionId | None = None,
    cancellation_event: threading.Event | None = None,
    retry_of_execution_id: ExecutionId | None = None,
) -> PipelineExecutionResult:
    """Execute the full E1-E7 data processing pipeline via E8 orchestration."""
    require_isolated_local_storage(storage, label="run_data_processing_pipeline")
    effective_cfg = replace(pipeline_config, subconfig_fingerprint=inputs.subconfig_fingerprint())
    handlers = build_data_processing_handlers(inputs, storage)
    orchestrator = PipelineOrchestrator(
        effective_cfg,
        handlers,
        storage=storage,
        metadata_store=metadata_store,
    )
    return orchestrator.run(
        input_paths,
        job_id=job_id,
        execution_id=execution_id,
        cancellation_event=cancellation_event,
        retry_of_execution_id=retry_of_execution_id,
        manifest_publisher=lambda ctx, manifest: _publish_manifest_local(storage, ctx, manifest),
    )
