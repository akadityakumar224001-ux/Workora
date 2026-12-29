"""Orchestration service for RBI-3 analytical data modelling & relationship management."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, InfrastructureError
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
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    require_verified_tenant_context,
)
from workora_engine.storage.tenant_local import (
    TenantScopedStorageBackend,
    resolve_tenant_write_target,
)
from workora_engine.schema.normalisation import normalise_column_name
from workora_engine.schema.type_inference import column_name_hints_identifier
from workora_engine.services.reporting.date_and_hierarchies import (
    validate_hierarchy,
    validate_scd_history,
)
from workora_engine.services.reporting.key_analysis import (
    analyse_candidate_keys,
    evaluate_key_columns,
    identify_business_entity,
    validate_grain,
)
from workora_engine.services.reporting.model_registry import AnalyticalModelRegistry
from workora_engine.services.reporting.modelling_models import (
    AnalyticalDatasetId,
    AnalyticalDatasetRecord,
    AnalyticalModelVersion,
    ApprovalStatus,
    ColumnSchemaSpec,
    DimensionTableSpec,
    FactTableSpec,
    GrainDeclaration,
    JoinValidationOutcome,
    KeyClassification,
    ModelId,
    ModelStatus,
    ModelTopology,
    ModelValidationIssue,
    RelationshipDefinition,
)
from workora_engine.services.reporting.profiling_models import ProfilingExecutionBundle
from workora_engine.services.reporting.relationships import validate_join_safety
from workora_engine.storage.local import LocalStorageBackend

_logger = get_logger("reporting.modelling")


def _write_json(
    storage: LocalStorageBackend | TenantScopedStorageBackend,
    rel_key: str,
    payload: Any,
    *,
    context: TenantExecutionContext | None = None,
) -> tuple[str, int, str]:
    target, full_key = resolve_tenant_write_target(
        storage, rel_key, context=context, label="ReportingModellingService"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
    sha = hashlib.sha256(encoded).hexdigest()
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".rbim_", delete=False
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
            f"Failed to write RBI-3 model artifact: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    return full_key, len(encoded), sha


class ReportingModellingService:
    """High-level RBI-3 analytical modelling, validation & versioning service."""

    def __init__(
        self,
        storage: LocalStorageBackend | TenantScopedStorageBackend,
        *,
        registry: AnalyticalModelRegistry | None = None,
        artifact_registry: ArtifactRegistry | None = None,
        tenant_context: TenantExecutionContext | None = None,
    ) -> None:
        self._storage = storage
        if registry is not None:
            self._registry = registry
        else:
            derived = (
                tenant_context
                if tenant_context is not None
                else (
                    artifact_registry.context
                    if artifact_registry is not None
                    else (
                        storage.context
                        if isinstance(storage, TenantScopedStorageBackend)
                        else None
                    )
                )
            )
            self._registry = AnalyticalModelRegistry(
                persist_dir=storage.root_dir,
                context=require_verified_tenant_context(derived),
            )
        self._artifacts = artifact_registry

    @property
    def registry(self) -> AnalyticalModelRegistry:
        return self._registry

    def register_analytical_dataset(
        self,
        *,
        dataset_name: str,
        profiling_bundle: ProfilingExecutionBundle,
        rows: Sequence[Mapping[str, Any]],
        business_description: str | None = None,
        grain: GrainDeclaration | None = None,
        approval_status: ApprovalStatus = ApprovalStatus.PENDING_REVIEW,
    ) -> AnalyticalDatasetRecord:
        """Register a logical analytical dataset directly from an RBI-2 profiling bundle."""
        prof = profiling_bundle.profile
        prep = profiling_bundle.prepared
        cols = tuple(
            ColumnSchemaSpec(
                name=c.normalised_name,
                original_name=c.original_name,
                inferred_type=c.type_inference.inferred_type,
                nullable=(c.null_token_count > 0),
            )
            for c in prof.columns
        )
        col_names = [c.original_name for c in prof.columns]
        entity = identify_business_entity(dataset_name, col_names)
        cand_keys = analyse_candidate_keys(rows, col_names)
        cand_fks = tuple(
            c.original_name
            for c in prof.columns
            if column_name_hints_identifier(normalise_column_name(c.original_name))
        )
        now = utc_now()
        record = AnalyticalDatasetRecord(
            analytical_dataset_id=AnalyticalDatasetId.generate(),
            dataset_name=dataset_name,
            business_description=business_description,
            logical_dataset_id=prof.dataset_id,
            source_ids=(prof.source_id,),
            source_versions=(prof.source_version,),
            source_sha256s=(prof.source_sha256,),
            prepared_dataset_id=prep.prepared_id if prep else None,
            schema_version=prof.config_version,
            schema_fingerprint=prof.schema_fingerprint,
            profile_id=prof.profile_id,
            record_count=len(rows),
            columns=cols,
            candidate_entity=entity,
            grain=grain,
            candidate_keys=cand_keys,
            candidate_foreign_keys=cand_fks,
            quality_indicators={
                "observations_count": len(prof.quality_observations),
                "blank_row_count": prof.blank_row_count,
                "blank_column_count": prof.blank_column_count,
                "row_measurement_basis": prof.row_measurement_basis.value,
            },
            approval_status=approval_status,
            created_at=now,
            updated_at=now,
            compatible_for_modelling=True,
        )
        return self._registry.save_dataset(record)

    def build_and_validate_model(
        self,
        *,
        model_name: str,
        model_version: str,
        topology: ModelTopology,
        datasets: Mapping[AnalyticalDatasetId, Sequence[Mapping[str, Any]]],
        facts: Sequence[FactTableSpec] = (),
        dimensions: Sequence[DimensionTableSpec] = (),
        relationships: Sequence[RelationshipDefinition] = (),
        flat_dataset_id: AnalyticalDatasetId | None = None,
        date_dim_config: dict[str, Any] | None = None,
        parent_model_version: str | None = None,
        job_id: JobId | None = None,
    ) -> AnalyticalModelVersion:
        """Validate keys, grains, relationships, hierarchies, SCDs & register immutable version."""
        resolved_job = job_id if job_id is not None else JobId.generate()
        execution_id = ExecutionId.generate()
        issues: list[ModelValidationIssue] = []

        # Collect dataset records & verify all referenced datasets exist.
        ds_records: dict[str, AnalyticalDatasetRecord] = {}
        source_versions: list[tuple[str, int, str]] = []
        profile_ids = []
        for ad_id in datasets:
            rec = self._registry.get_dataset(ad_id)
            ds_records[ad_id.value] = rec
            for sid, ver, sha in zip(
                rec.source_ids, rec.source_versions, rec.source_sha256s, strict=True
            ):
                source_versions.append((sid.value, ver, sha))
            if rec.profile_id is not None:
                profile_ids.append(rec.profile_id)

        # 1. Validate flat dataset declaration.
        if topology is ModelTopology.FLAT and flat_dataset_id is None:
            issues.append(
                ModelValidationIssue(
                    severity=ExceptionSeverity.ERROR,
                    error_code=ErrorCode.MODEL_VALIDATION_FAILED,
                    component="topology",
                    message="FLAT model requires flat_dataset_id.",
                    blocking=True,
                )
            )

        # 2. Validate facts & grains.
        for fact in facts:
            f_rows = datasets.get(fact.analytical_dataset_id)
            if f_rows is None:
                issues.append(
                    ModelValidationIssue(
                        severity=ExceptionSeverity.CRITICAL,
                        error_code=ErrorCode.SOURCE_NOT_FOUND,
                        component=f"fact:{fact.name}",
                        message=f"Fact dataset '{fact.analytical_dataset_id.value}' not supplied.",
                        blocking=True,
                    )
                )
                continue
            grain_res = validate_grain(f_rows, fact.grain)
            if grain_res.classification not in {
                KeyClassification.VERIFIED_UNIQUE,
                KeyClassification.CANDIDATE_UNIQUE,
            }:
                issues.append(
                    ModelValidationIssue(
                        severity=ExceptionSeverity.CRITICAL,
                        error_code=ErrorCode.MODEL_GRAIN_VIOLATION,
                        component=f"fact:{fact.name}",
                        message=f"Fact grain violated ({grain_res.classification.value}): "
                        f"{grain_res.evidence}",
                        blocking=True,
                    )
                )

        # 3. Validate dimensions, primary keys, hierarchies & SCD history.
        for dim in dimensions:
            d_rows = datasets.get(dim.analytical_dataset_id)
            if d_rows is None:
                issues.append(
                    ModelValidationIssue(
                        severity=ExceptionSeverity.CRITICAL,
                        error_code=ErrorCode.SOURCE_NOT_FOUND,
                        component=f"dim:{dim.name}",
                        message=f"Dimension dataset '{dim.analytical_dataset_id.value}' missing.",
                        blocking=True,
                    )
                )
                continue
            pk_res = evaluate_key_columns(d_rows, dim.primary_key)
            if pk_res.classification not in {
                KeyClassification.VERIFIED_UNIQUE,
                KeyClassification.CANDIDATE_UNIQUE,
            }:
                issues.append(
                    ModelValidationIssue(
                        severity=ExceptionSeverity.CRITICAL,
                        error_code=ErrorCode.MODEL_GRAIN_VIOLATION,
                        component=f"dim:{dim.name}",
                        message=f"Dimension PK invalid ({pk_res.classification.value}): "
                        f"{pk_res.evidence}",
                        blocking=True,
                    )
                )
            for hier in dim.hierarchies:
                h_res = validate_hierarchy(d_rows, hier)
                if not h_res.valid:
                    issues.append(
                        ModelValidationIssue(
                            severity=ExceptionSeverity.ERROR,
                            error_code=ErrorCode.MODEL_VALIDATION_FAILED,
                            component=f"hierarchy:{dim.name}.{hier.hierarchy_id}",
                            message="; ".join(h_res.issues) or "Invalid hierarchy.",
                            blocking=True,
                        )
                    )
            if dim.scd is not None:
                s_res = validate_scd_history(d_rows, dim.scd)
                if not s_res.valid:
                    issues.append(
                        ModelValidationIssue(
                            severity=ExceptionSeverity.CRITICAL,
                            error_code=ErrorCode.MODEL_GRAIN_VIOLATION,
                            component=f"scd:{dim.name}",
                            message="; ".join(s_res.issues) or "Broken SCD history intervals.",
                            blocking=True,
                        )
                    )

        # 4. Validate all relationships & join safety (fan-out, cardinality, types, approval).
        for rel in relationships:
            if not rel.is_active:
                continue
            if rel.approval_status is not ApprovalStatus.APPROVED:
                issues.append(
                    ModelValidationIssue(
                        severity=ExceptionSeverity.WARNING,
                        error_code=ErrorCode.UNRESOLVED_RELATIONSHIP,
                        component=f"rel:{rel.relationship_id.value}",
                        message="Active relationship is not yet APPROVED.",
                        blocking=True,
                    )
                )
            l_rows = datasets.get(rel.left_dataset_id)
            r_rows = datasets.get(rel.right_dataset_id)
            if l_rows is None or r_rows is None:
                issues.append(
                    ModelValidationIssue(
                        severity=ExceptionSeverity.CRITICAL,
                        error_code=ErrorCode.UNRESOLVED_RELATIONSHIP,
                        component=f"rel:{rel.relationship_id.value}",
                        message="Relationship endpoint dataset missing from model.",
                        blocking=True,
                    )
                )
                continue
            l_rec = ds_records.get(rel.left_dataset_id.value)
            r_rec = ds_records.get(rel.right_dataset_id.value)
            l_types = {c.original_name: c.inferred_type for c in l_rec.columns} if l_rec else None
            r_types = {c.original_name: c.inferred_type for c in r_rec.columns} if r_rec else None
            jrep = validate_join_safety(
                rel, l_rows, r_rows, left_types=l_types, right_types=r_types
            )
            if jrep.outcome is JoinValidationOutcome.BLOCKED_FANOUT:
                issues.append(
                    ModelValidationIssue(
                        severity=ExceptionSeverity.CRITICAL,
                        error_code=ErrorCode.JOIN_FANOUT_DETECTED,
                        component=f"rel:{rel.relationship_id.value}",
                        message="; ".join(jrep.messages),
                        blocking=True,
                    )
                )
            elif jrep.outcome in {
                JoinValidationOutcome.BLOCKED_CARDINALITY,
                JoinValidationOutcome.BLOCKED_INCOMPATIBLE_TYPES,
            }:
                issues.append(
                    ModelValidationIssue(
                        severity=ExceptionSeverity.CRITICAL,
                        error_code=ErrorCode.JOIN_CARDINALITY_VIOLATION,
                        component=f"rel:{rel.relationship_id.value}",
                        message="; ".join(jrep.messages),
                        blocking=True,
                    )
                )
            elif jrep.outcome is JoinValidationOutcome.REVIEW_REQUIRED:
                issues.append(
                    ModelValidationIssue(
                        severity=ExceptionSeverity.WARNING,
                        error_code=ErrorCode.JOIN_CARDINALITY_VIOLATION,
                        component=f"rel:{rel.relationship_id.value}",
                        message="; ".join(jrep.messages),
                        blocking=True,
                    )
                )
            elif jrep.outcome is JoinValidationOutcome.SAFE_WITH_WARNINGS:
                issues.append(
                    ModelValidationIssue(
                        severity=ExceptionSeverity.WARNING,
                        error_code=None,
                        component=f"rel:{rel.relationship_id.value}",
                        message="; ".join(jrep.messages),
                        blocking=False,
                    )
                )

        has_blocking = any(
            i.blocking or i.severity in {ExceptionSeverity.ERROR, ExceptionSeverity.CRITICAL}
            for i in issues
        )
        status = ModelStatus.REVIEW_REQUIRED if has_blocking else ModelStatus.DRAFT
        cfg_fp = canonical_sha256(
            {
                "topology": topology.value,
                "facts": [f.to_dict() for f in facts],
                "dimensions": [d.to_dict() for d in dimensions],
                "relationships": [r.to_dict() for r in relationships],
                "date_dim_config": date_dim_config,
            }
        )
        model = AnalyticalModelVersion(
            model_id=ModelId.generate(),
            model_name=model_name,
            model_version=model_version,
            topology=topology,
            dataset_ids=tuple(datasets.keys()),
            source_versions=tuple(source_versions),
            profile_ids=tuple(profile_ids),
            facts=tuple(facts),
            dimensions=tuple(dimensions),
            relationships=tuple(relationships),
            flat_dataset_id=flat_dataset_id,
            date_dim_config=date_dim_config,
            config_fingerprint=cfg_fp,
            validation_issues=tuple(issues),
            status=status,
            approval_status=ApprovalStatus.PENDING_REVIEW,
            approved_by=None,
            parent_model_version=parent_model_version,
            execution_id=execution_id,
            job_id=resolved_job,
        )
        self._registry.save_model(model)

        if self._artifacts is not None:
            key, sz, sha = _write_json(
                self._storage,
                f"models/{resolved_job.value}/{execution_id.value}/model_manifest.json",
                model.to_dict(),
            )
            self._artifacts.register_artifact(
                ArtifactRecord(
                    artifact_id=f"art_{execution_id.value[5:17]}_model_manifest",
                    execution_id=execution_id.value,
                    job_id=resolved_job.value,
                    artifact_name="model_manifest.json",
                    logical_name="model_manifest.json",
                    artifact_type=ArtifactType.MANIFEST,
                    original_filename="model_manifest.json",
                    storage_key=key,
                    file_format="json",
                    mime_type="application/json",
                    size_bytes=sz,
                    sha256=sha,
                    created_at=utc_now(),
                    artifact_version=model_version,
                    source_stage="rbi_analytical_modelling",
                    lineage_ref=f"{model.model_id.value}:{model.model_version}",
                    validation_status=(
                        ArtifactValidationStatus.WARNING
                        if has_blocking
                        else ArtifactValidationStatus.VALID
                    ),
                    publication_status=PublicationStatus.STAGED,
                    tenant_id=self._artifacts.tenant_id,
                )
            )

        ctx = LogContext(
            component="reporting.modelling",
            job_id=resolved_job.value,
            execution_id=execution_id.value,
            stage="rbi_analytical_modelling",
        )
        _logger.info(
            "RBI-3 analytical model validated",
            extra=ctx.to_extra(
                model_id=model.model_id.value,
                model_version=model_version,
                topology=topology.value,
                status=status.value,
                issues_count=len(issues),
            ),
        )
        return model

    def approve_model(self, model_id: ModelId, *, approved_by: str) -> AnalyticalModelVersion:
        return self._registry.approve_model(model_id, approved_by=approved_by)
