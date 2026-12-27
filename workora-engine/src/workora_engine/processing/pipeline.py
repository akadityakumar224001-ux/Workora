"""Declarative 8-stage pipeline definition and DAG dependency validation."""

from __future__ import annotations

from collections import deque

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.processing.models import (
    PipelineConfig,
    PipelineDefinition,
    StageDefinition,
    StageId,
)


def build_default_data_processing_pipeline(config: PipelineConfig) -> PipelineDefinition:
    """Build the canonical 8-stage Workora data processing pipeline definition."""
    overrides = config.enabled_stages

    def _is_enabled(stage_id: StageId, default: bool = True) -> bool:
        return bool(overrides.get(stage_id, default))

    stages = (
        StageDefinition(
            stage_id=StageId.JOB_INIT,
            name="Job Initialisation",
            dependencies=(),
            mandatory=True,
            enabled=_is_enabled(StageId.JOB_INIT, True),
            allow_disable=False,
            checkpointable=False,
            retryable=False,
            description="Validate config, hash inputs, register execution metadata and limits.",
        ),
        StageDefinition(
            stage_id=StageId.FILE_INGESTION,
            name="File Ingestion & Validation",
            dependencies=(StageId.JOB_INIT,),
            mandatory=True,
            enabled=_is_enabled(StageId.FILE_INGESTION, True),
            allow_disable=False,
            checkpointable=True,
            retryable=True,
            description="Run E3 ingestion, signature/format checks, and metadata capture.",
        ),
        StageDefinition(
            stage_id=StageId.SCHEMA_DISCOVERY,
            name="Schema Discovery & Mapping",
            dependencies=(StageId.FILE_INGESTION,),
            mandatory=True,
            enabled=_is_enabled(StageId.SCHEMA_DISCOVERY, True),
            allow_disable=False,
            checkpointable=True,
            retryable=False,
            description="Run E4 profiling, cross-file comparison, drift check, and mapping.",
        ),
        StageDefinition(
            stage_id=StageId.STANDARDISATION_CONSOLIDATION,
            name="Standardisation & Consolidation",
            dependencies=(StageId.SCHEMA_DISCOVERY,),
            mandatory=True,
            enabled=_is_enabled(StageId.STANDARDISATION_CONSOLIDATION, True),
            allow_disable=False,
            checkpointable=True,
            retryable=True,
            description="Run E5 standardisation, alignment, consolidation, and lineage capture.",
        ),
        StageDefinition(
            stage_id=StageId.DEDUPLICATION_RECONCILIATION,
            name="Deduplication & Reconciliation",
            dependencies=(StageId.STANDARDISATION_CONSOLIDATION,),
            mandatory=False,
            enabled=_is_enabled(StageId.DEDUPLICATION_RECONCILIATION, True),
            allow_disable=True,
            checkpointable=True,
            retryable=True,
            description="Run E6 duplicate detection and optional cross-source reconciliation.",
        ),
        StageDefinition(
            stage_id=StageId.DATA_QUALITY_ASSESSMENT,
            name="Data Quality Assessment",
            dependencies=(
                StageId.STANDARDISATION_CONSOLIDATION,
                StageId.DEDUPLICATION_RECONCILIATION,
            ),
            mandatory=True,
            enabled=_is_enabled(StageId.DATA_QUALITY_ASSESSMENT, True),
            allow_disable=False,
            checkpointable=True,
            retryable=False,
            description="Run E7 quality rules, scorecard, and exception reports.",
        ),
        StageDefinition(
            stage_id=StageId.FINAL_VALIDATION,
            name="Final Output Validation",
            dependencies=(StageId.DATA_QUALITY_ASSESSMENT,),
            mandatory=True,
            enabled=_is_enabled(StageId.FINAL_VALIDATION, True),
            allow_disable=False,
            checkpointable=False,
            retryable=False,
            description="Verify hashes, record counts, lineage, quality gates, and outputs.",
        ),
        StageDefinition(
            stage_id=StageId.DELIVERY_PREPARATION,
            name="Delivery Preparation & Manifest",
            dependencies=(StageId.FINAL_VALIDATION,),
            mandatory=True,
            enabled=_is_enabled(StageId.DELIVERY_PREPARATION, True),
            allow_disable=False,
            checkpointable=False,
            retryable=True,
            description="Atomically finalise deliverables and publish pipeline manifest.",
        ),
    )
    return PipelineDefinition(
        pipeline_name=config.pipeline_name,
        pipeline_version=config.pipeline_version,
        config_version=config.config_version,
        stages=stages,
    )


def validate_pipeline_definition(
    definition: PipelineDefinition, config: PipelineConfig
) -> tuple[StageDefinition, ...]:
    """Validate DAG integrity, mandatory stage enforcement, and resource config bounds."""
    if config.resources.max_file_count < 1 or config.resources.max_file_size_bytes < 1:
        raise ProcessingError(
            "Pipeline resource limits must be positive.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.resources.max_total_input_bytes < config.resources.max_file_size_bytes:
        raise ProcessingError(
            "max_total_input_bytes must be >= max_file_size_bytes.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.resources.max_concurrent_jobs < 1 or config.resources.max_concurrent_stages < 1:
        raise ProcessingError(
            "Concurrency limits must be >= 1.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.resources.max_retry_attempts < 0 or config.retry.max_retries < 0:
        raise ProcessingError(
            "Retry attempt limits must be non-negative.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.abandonment_ttl_seconds < 1:
        raise ProcessingError(
            "abandonment_ttl_seconds must be >= 1.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not definition.stages:
        raise ProcessingError(
            "Pipeline definition must contain at least one stage.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    stage_by_id: dict[StageId, StageDefinition] = {}
    for stage in definition.stages:
        if stage.stage_id in stage_by_id:
            raise ProcessingError(
                f"Duplicate stage definition: {stage.stage_id.value}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not stage.enabled and (stage.mandatory or not stage.allow_disable):
            raise ProcessingError(
                f"Mandatory stage '{stage.stage_id.value}' cannot be disabled.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        stage_by_id[stage.stage_id] = stage

    # Reject unknown dependencies and check enabled-vs-disabled mandatory dependency rules.
    for stage in definition.stages:
        for dep in stage.dependencies:
            if dep not in stage_by_id:
                raise ProcessingError(
                    f"Stage '{stage.stage_id.value}' depends on unknown stage '{dep.value}'.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
            if stage.enabled and not stage_by_id[dep].enabled and stage_by_id[dep].mandatory:
                raise ProcessingError(
                    f"Stage '{stage.stage_id.value}' requires disabled mandatory stage "
                    f"'{dep.value}'.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )

    return topological_stage_order(definition)


def topological_stage_order(definition: PipelineDefinition) -> tuple[StageDefinition, ...]:
    """Return stages in deterministic dependency-respecting topological order (reject cycles)."""
    stage_by_id = definition.stage_map()
    in_degree: dict[StageId, int] = {s.stage_id: 0 for s in definition.stages}
    dependents: dict[StageId, list[StageId]] = {s.stage_id: [] for s in definition.stages}
    order_index = {s.stage_id: idx for idx, s in enumerate(definition.stages)}

    for stage in definition.stages:
        for dep in stage.dependencies:
            in_degree[stage.stage_id] += 1
            dependents[dep].append(stage.stage_id)

    ready = deque(
        sorted(
            (sid for sid, deg in in_degree.items() if deg == 0),
            key=lambda sid: order_index[sid],
        )
    )
    ordered: list[StageDefinition] = []
    while ready:
        current = ready.popleft()
        ordered.append(stage_by_id[current])
        next_items: list[StageId] = []
        for child in dependents[current]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                next_items.append(child)
        for item in sorted(next_items, key=lambda sid: order_index[sid]):
            ready.append(item)

    if len(ordered) != len(definition.stages):
        raise ProcessingError(
            "Pipeline definition contains a circular stage dependency.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return tuple(ordered)
