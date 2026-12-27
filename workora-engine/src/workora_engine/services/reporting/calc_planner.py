"""Calculation planning & pre-execution safety validation for RBI-5."""

from __future__ import annotations

from collections.abc import Mapping

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError
from workora_engine.core.models import canonical_sha256
from workora_engine.services.reporting.calc_models import (
    CalculationPlan,
    CalculationPlanId,
    CalculationRequest,
)
from workora_engine.services.reporting.formula_ast import parse_formula
from workora_engine.services.reporting.metric_models import (
    CurrencyPolicyMode,
    MetricDefinition,
    MetricStatus,
)
from workora_engine.services.reporting.metric_registry import MetricRegistry
from workora_engine.services.reporting.metric_validation import (
    build_dependency_graph,
    detect_metric_cycles,
    validate_metric_definition,
)
from workora_engine.services.reporting.modelling_models import (
    AnalyticalDatasetRecord,
    AnalyticalModelVersion,
    ApprovalStatus,
    ModelStatus,
    RelationshipCardinality,
)


def _topological_order(
    root_key: str,
    graph: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """Return dependencies-first deterministic execution order for `root_key`."""
    visited: set[str] = set()
    order: list[str] = []

    def _visit(node: str) -> None:
        if node in visited:
            return
        visited.add(node)
        for dep in graph.get(node, ()):
            _visit(dep)
        order.append(node)

    _visit(root_key)
    return tuple(order)


def build_calculation_plan(
    request: CalculationRequest,
    metric_registry: MetricRegistry,
    *,
    model: AnalyticalModelVersion | None = None,
    datasets: Mapping[str, AnalyticalDatasetRecord] | None = None,
) -> tuple[CalculationPlan, dict[str, MetricDefinition]]:
    """Resolve approved metric + deps, check safety & emit deterministic CalculationPlan."""
    target = metric_registry.get_metric(request.metric_id, tenant_id=request.tenant_id)
    if target.version != request.metric_version:
        raise DataError(
            f"Requested metric version '{request.metric_version}' does not match "
            f"registered version '{target.version}'; refusing silent substitution.",
            code=ErrorCode.METRIC_FORMULA_INVALID,
            customer_message="Metric version mismatch.",
        )
    if target.status is not MetricStatus.APPROVED:
        raise DataError(
            f"Metric '{target.name}@{target.version}' status is '{target.status.value}'; "
            "only APPROVED metrics can execute.",
            code=ErrorCode.METRIC_FORMULA_INVALID,
            customer_message="Only approved metric definitions can be executed.",
        )

    # Resolve transitive approved dependencies strictly within tenant/global visibility.
    visible = metric_registry.list_metrics(tenant_id=request.tenant_id, include_global=True)
    by_key: dict[str, MetricDefinition] = {f"{m.name}@{m.version}": m for m in visible}
    resolved: dict[str, MetricDefinition] = {}
    stack = [target]
    while stack:
        cur = stack.pop()
        ckey = f"{cur.name}@{cur.version}"
        if ckey in resolved:
            continue
        if cur.status is not MetricStatus.APPROVED:
            raise DataError(
                f"Dependency metric '{ckey}' is not APPROVED (status={cur.status.value}).",
                code=ErrorCode.METRIC_FORMULA_INVALID,
                customer_message="All dependent metrics must be approved before execution.",
            )
        resolved[ckey] = cur
        for dep in cur.dependencies:
            dkey = f"{dep.metric_name}@{dep.version}"
            dep_def = by_key.get(dkey)
            if dep_def is None:
                raise DataError(
                    f"Missing dependency metric '{dkey}'.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                    customer_message="A required dependency metric could not be found.",
                )
            stack.append(dep_def)

    # Cycle detection across resolved subgraph.
    graph = build_dependency_graph(list(resolved.values()))
    cycles = detect_metric_cycles(graph)
    if cycles:
        raise DataError(
            f"Circular metric dependency detected: {' -> '.join(cycles[0])}",
            code=ErrorCode.METRIC_CYCLE_DETECTED,
            customer_message="Calculation blocked due to circular metric dependencies.",
        )

    # Model version & integrity gate.
    required_joins: list[str] = []
    if model is not None:
        if request.model_version is not None and model.model_version != request.model_version:
            raise DataError(
                f"Model version mismatch: requested '{request.model_version}', "
                f"got '{model.model_version}'.",
                code=ErrorCode.MODEL_VALIDATION_FAILED,
            )
        if model.status is not ModelStatus.APPROVED:
            raise DataError(
                f"Model '{model.model_id.value}' must be APPROVED before calculation.",
                code=ErrorCode.MODEL_VALIDATION_FAILED,
            )
        if model.has_blocking_issues():
            raise DataError(
                "Analytical model has unresolved blocking integrity issues.",
                code=ErrorCode.MODEL_VALIDATION_FAILED,
            )
        for rel in model.relationships:
            if not rel.is_active:
                continue
            if rel.approval_status is not ApprovalStatus.APPROVED:
                raise DataError(
                    f"Active relationship '{rel.relationship_id.value}' is unapproved.",
                    code=ErrorCode.UNRESOLVED_RELATIONSHIP,
                )
            if (
                rel.expected_cardinality is RelationshipCardinality.MANY_TO_MANY
                and not rel.allow_many_to_many_bridge
            ):
                raise DataError(
                    f"Unsafe MANY_TO_MANY relationship '{rel.relationship_id.value}' blocked.",
                    code=ErrorCode.JOIN_FANOUT_DETECTED,
                )
            required_joins.append(rel.relationship_id.value)

    # Full definition validation before execution.
    report = validate_metric_definition(
        target,
        model=model,
        datasets=datasets,
        available_metrics=[m for m in resolved.values() if m.metric_id != target.metric_id],
    )
    if not report.is_approvable:
        msgs = [i.message for i in report.issues if i.blocking]
        raise DataError(
            f"Metric validation failed before execution: {'; '.join(msgs)}",
            code=ErrorCode.METRIC_FORMULA_INVALID,
            customer_message="Metric failed pre-execution safety validation.",
        )

    # Currency FX source verification.
    if target.currency_semantics.mode is CurrencyPolicyMode.CONVERT_VIA_FX_SOURCE:
        if not target.currency_semantics.reporting_currency and not request.reporting_currency:
            raise ProcessingError(
                "CONVERT_VIA_FX_SOURCE requires an explicit reporting_currency.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not request.fx_rates:
            raise DataError(
                "CONVERT_VIA_FX_SOURCE requires supplied fx_rates mapping.",
                code=ErrorCode.FX_RATE_MISSING,
                customer_message="Authorised FX rates are required for currency conversion.",
            )

    # Column projection (collect only referenced fields!).
    req_fields: set[str] = set(request.dimensions)
    req_datasets: set[str] = set()
    for m in resolved.values():
        parsed = parse_formula(m.formula_expression)
        for fref in parsed.field_refs:
            req_fields.add(fref.field_name)
            if fref.dataset_name:
                req_datasets.add(fref.dataset_name)
        for b in m.input_bindings:
            req_fields.add(b.field_name)
            req_datasets.add(b.dataset_name)
        if m.time_semantics.date_field:
            req_fields.add(m.time_semantics.date_field)
    if request.currency_column:
        req_fields.add(request.currency_column)

    root_key = f"{target.name}@{target.version}"
    order = _topological_order(root_key, graph)
    warnings: list[str] = []
    if request.reporting_period and request.reporting_period.is_partial:
        warnings.append(
            f"Reporting period '{request.reporting_period.label}' is marked partial/incomplete."
        )
    if request.comparison_period and request.comparison_period.is_partial:
        warnings.append(
            f"Comparison period '{request.comparison_period.label}' is marked partial/incomplete."
        )

    plan_fp = canonical_sha256(
        {
            "metric": root_key,
            "order": list(order),
            "fields": sorted(req_fields),
            "datasets": sorted(req_datasets),
            "joins": sorted(required_joins),
            "dims": list(request.dimensions),
        }
    )
    plan = CalculationPlan(
        plan_id=CalculationPlanId.generate(),
        request_id=request.request_id,
        metric_id=target.metric_id,
        metric_name=target.name,
        metric_version=target.version,
        execution_order=order,
        required_fields=tuple(sorted(req_fields)),
        required_datasets=tuple(sorted(req_datasets)),
        required_joins=tuple(sorted(required_joins)),
        dimensions=request.dimensions,
        estimated_dependency_count=max(0, len(order) - 1),
        warnings=tuple(warnings),
        plan_fingerprint=plan_fp,
    )
    return plan, resolved
