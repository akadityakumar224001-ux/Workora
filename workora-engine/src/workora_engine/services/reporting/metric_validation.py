"""Comprehensive metric definition validation & dependency graph analysis (RBI-4)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from workora_engine.core.exceptions import ErrorCode, WorkoraError
from workora_engine.core.status import ExceptionSeverity
from workora_engine.schema.models import InferredDataType
from workora_engine.services.reporting.formula_ast import parse_formula
from workora_engine.services.reporting.metric_models import (
    AggregationMethod,
    CurrencyPolicyMode,
    FormulaComplexityLimits,
    MetricDefinition,
    MetricFilterCondition,
    MetricFilterGroup,
    MetricValidationIssue,
    MetricValidationOutcome,
    MetricValidationReport,
    TimePeriodKind,
)
from workora_engine.services.reporting.modelling_models import (
    AdditivityClass,
    AnalyticalDatasetRecord,
    AnalyticalModelVersion,
    ApprovalStatus,
    ModelStatus,
    RelationshipCardinality,
)

_NUMERIC_TYPES = frozenset(
    {
        InferredDataType.INTEGER,
        InferredDataType.DECIMAL,
        InferredDataType.CURRENCY,
        InferredDataType.PERCENTAGE,
    }
)


def _measure_filter_depth(group: MetricFilterGroup) -> int:
    max_d = 1
    for item in group.items:
        if isinstance(item, MetricFilterGroup):
            d = 1 + _measure_filter_depth(item)
            if d > max_d:
                max_d = d
    return max_d


def _collect_filter_fields(group: MetricFilterGroup) -> list[MetricFilterCondition]:
    out: list[MetricFilterCondition] = []
    for item in group.items:
        if isinstance(item, MetricFilterCondition):
            out.append(item)
        else:
            out.extend(_collect_filter_fields(item))
    return out


def build_dependency_graph(
    metrics: Sequence[MetricDefinition],
) -> dict[str, tuple[str, ...]]:
    """Build adjacency map `metric_name@version -> (dep_name@dep_version, ...)`."""
    graph: dict[str, tuple[str, ...]] = {}
    for m in metrics:
        key = f"{m.name}@{m.version}"
        deps = tuple(f"{d.metric_name}@{d.version}" for d in m.dependencies)
        graph[key] = deps
    return graph


def detect_metric_cycles(graph: Mapping[str, tuple[str, ...]]) -> tuple[tuple[str, ...], ...]:
    """Detect all circular metric dependencies via iterative 3-colour DFS."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    cycles: list[tuple[str, ...]] = []
    path: list[str] = []

    def _dfs(node: str) -> None:
        state[node] = 1
        path.append(node)
        for dep in graph.get(node, ()):
            st = state.get(dep, 0)
            if st == 1:
                idx = path.index(dep)
                cycles.append(tuple([*path[idx:], dep]))
            elif st == 0 and dep in graph:
                _dfs(dep)
        path.pop()
        state[node] = 2

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            _dfs(node)
    return tuple(cycles)


def find_affected_dependents(
    target_metric_name: str,
    target_version: str,
    all_metrics: Sequence[MetricDefinition],
) -> tuple[str, ...]:
    """Return all metrics transitively depending on `target_metric_name@target_version`."""
    reverse: dict[str, set[str]] = {}
    for m in all_metrics:
        m_key = f"{m.name}@{m.version}"
        for d in m.dependencies:
            d_key = f"{d.metric_name}@{d.version}"
            reverse.setdefault(d_key, set()).add(m_key)

    start = f"{target_metric_name}@{target_version}"
    visited: set[str] = set()
    stack = list(reverse.get(start, ()))
    while stack:
        cur = stack.pop()
        if cur in visited or cur == start:
            continue
        visited.add(cur)
        stack.extend(reverse.get(cur, ()))
    return tuple(sorted(visited))


def validate_metric_definition(
    metric: MetricDefinition,
    *,
    model: AnalyticalModelVersion | None = None,
    datasets: Mapping[str, AnalyticalDatasetRecord] | None = None,
    available_metrics: Sequence[MetricDefinition] = (),
    limits: FormulaComplexityLimits | None = None,
) -> MetricValidationReport:
    """Validate formula AST, security, model fields, grain, joins, currency, time & deps."""
    lim = limits if limits is not None else FormulaComplexityLimits()
    issues: list[MetricValidationIssue] = []

    def _add(
        severity: ExceptionSeverity,
        code: ErrorCode | None,
        comp: str,
        msg: str,
        blocking: bool,
    ) -> None:
        issues.append(MetricValidationIssue(severity, code, comp, msg, blocking))

    # 1. Required descriptive metadata.
    if not metric.business_definition.strip():
        _add(
            ExceptionSeverity.ERROR,
            ErrorCode.CONFIGURATION_ERROR,
            "business_definition",
            "Explicit business_definition is required.",
            True,
        )
    if not metric.calculation_grain.strip():
        _add(
            ExceptionSeverity.ERROR,
            ErrorCode.MODEL_GRAIN_VIOLATION,
            "calculation_grain",
            "Explicit calculation_grain must be declared.",
            True,
        )

    # 2. Safe FormulaAST parse & complexity check.
    parsed = None
    try:
        parsed = parse_formula(metric.formula_expression, limits=lim)
    except WorkoraError as exc:
        _add(
            (
                ExceptionSeverity.CRITICAL
                if exc.code is ErrorCode.UNSAFE_EXPRESSION_REJECTED
                else ExceptionSeverity.ERROR
            ),
            exc.code,
            "formula_expression",
            exc.message,
            True,
        )

    # 3. Aggregation vs Additivity safety checks.
    if (
        metric.aggregation_method is AggregationMethod.SUM
        and metric.additivity is AdditivityClass.NON_ADDITIVE
    ):
        _add(
            ExceptionSeverity.ERROR,
            ErrorCode.METRIC_FORMULA_INVALID,
            "additivity",
            "Cannot apply SUM aggregation to a NON_ADDITIVE metric "
            "(recompute from numerator/denominator).",
            True,
        )
    if (
        metric.aggregation_method is AggregationMethod.AVERAGE
        and metric.additivity is AdditivityClass.NON_ADDITIVE
    ):
        _add(
            ExceptionSeverity.WARNING,
            ErrorCode.METRIC_FORMULA_INVALID,
            "additivity",
            "Averaging a NON_ADDITIVE ratio/rate may distort weighted results.",
            False,
        )

    # 4. Currency semantics checks (never silently blend currencies!).
    cur = metric.currency_semantics
    if cur.mode is CurrencyPolicyMode.CONVERT_VIA_FX_SOURCE and not cur.fx_source_ref:
        _add(
            ExceptionSeverity.ERROR,
            ErrorCode.FX_RATE_MISSING,
            "currency_semantics.fx_source_ref",
            "CONVERT_VIA_FX_SOURCE requires an explicit authorised fx_source_ref.",
            True,
        )
    if cur.mode is CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED and not cur.source_currency:
        _add(
            ExceptionSeverity.ERROR,
            ErrorCode.CURRENCY_MISMATCH,
            "currency_semantics.source_currency",
            "SINGLE_CURRENCY_ASSERTED requires explicit ISO-4217 source_currency.",
            True,
        )

    # 5. Time semantics checks.
    if metric.time_semantics.period_kind is not TimePeriodKind.ALL_TIME:
        if not metric.time_semantics.date_field:
            _add(
                ExceptionSeverity.WARNING,
                ErrorCode.CONFIGURATION_ERROR,
                "time_semantics.date_field",
                "Period-bounded metric should declare an explicit date_field.",
                False,
            )

    # 6. Filter complexity & field validation.
    filter_conds: list[MetricFilterCondition] = []
    if metric.filters is not None:
        f_depth = _measure_filter_depth(metric.filters)
        if f_depth > lim.max_filter_depth:
            _add(
                ExceptionSeverity.ERROR,
                ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                "filters",
                f"Filter nesting depth {f_depth} exceeds max_filter_depth "
                f"({lim.max_filter_depth}).",
                True,
            )
        filter_conds = _collect_filter_fields(metric.filters)

    # 7. Model-bound field, type, grain & RBI-3 join-safety validation.
    if model is not None:
        if model.status not in {ModelStatus.APPROVED, ModelStatus.DRAFT}:
            _add(
                ExceptionSeverity.ERROR,
                ErrorCode.MODEL_VALIDATION_FAILED,
                "model",
                f"Model '{model.model_id.value}' status '{model.status.value}' "
                "is not valid for metrics.",
                True,
            )
        if model.has_blocking_issues():
            _add(
                ExceptionSeverity.CRITICAL,
                ErrorCode.MODEL_VALIDATION_FAILED,
                "model",
                "Analytical model has unresolved blocking integrity issues.",
                True,
            )
        # Flag unsafe/unapproved relationships on the bound model.
        for rel in model.relationships:
            if not rel.is_active:
                continue
            if rel.approval_status is not ApprovalStatus.APPROVED:
                _add(
                    ExceptionSeverity.ERROR,
                    ErrorCode.UNRESOLVED_RELATIONSHIP,
                    f"rel:{rel.relationship_id.value}",
                    "Metric relies on a model containing an unapproved active relationship.",
                    True,
                )
            if (
                rel.expected_cardinality is RelationshipCardinality.MANY_TO_MANY
                and not rel.allow_many_to_many_bridge
            ):
                _add(
                    ExceptionSeverity.CRITICAL,
                    ErrorCode.JOIN_FANOUT_DETECTED,
                    f"rel:{rel.relationship_id.value}",
                    "Metric model contains an unsafe MANY_TO_MANY relationship without bridge.",
                    True,
                )

    if datasets is not None and metric.input_bindings:
        # Build lookup by dataset name & analytical_dataset_id.
        by_name: dict[str, AnalyticalDatasetRecord] = {
            ds.dataset_name.casefold(): ds for ds in datasets.values()
        }
        col_types_by_ds: dict[str, dict[str, InferredDataType]] = {
            ds.dataset_name.casefold(): {
                c.original_name.casefold(): c.inferred_type for c in ds.columns
            }
            for ds in datasets.values()
        }
        for binding in metric.input_bindings:
            ds_key = binding.dataset_name.casefold()
            if ds_key not in by_name:
                _add(
                    ExceptionSeverity.ERROR,
                    ErrorCode.SOURCE_NOT_FOUND,
                    f"input:{binding.dataset_name}.{binding.field_name}",
                    f"Referenced dataset '{binding.dataset_name}' not found in model datasets.",
                    True,
                )
                continue
            cmap = col_types_by_ds[ds_key]
            f_key = binding.field_name.casefold()
            if f_key not in cmap:
                _add(
                    ExceptionSeverity.ERROR,
                    ErrorCode.MISSING_MANDATORY_FIELD,
                    f"input:{binding.dataset_name}.{binding.field_name}",
                    f"Field '{binding.field_name}' not found in dataset '{binding.dataset_name}'.",
                    True,
                )
                continue
            actual_t = cmap[f_key]
            if (
                metric.aggregation_method is AggregationMethod.SUM
                and binding.role == "MEASURE"
                and actual_t not in _NUMERIC_TYPES
                and actual_t is not InferredDataType.UNKNOWN
            ):
                _add(
                    ExceptionSeverity.ERROR,
                    ErrorCode.UNEXPECTED_DATA_TYPE,
                    f"input:{binding.dataset_name}.{binding.field_name}",
                    f"Cannot SUM non-numeric field '{binding.field_name}' (type={actual_t.value}).",
                    True,
                )

        # Validate filter field references exist in bound datasets.
        all_fields_lower = {
            c.original_name.casefold() for ds in datasets.values() for c in ds.columns
        }
        for cond in filter_conds:
            if cond.field_name.casefold() not in all_fields_lower:
                _add(
                    ExceptionSeverity.ERROR,
                    ErrorCode.MISSING_MANDATORY_FIELD,
                    f"filter:{cond.field_name}",
                    f"Filter field '{cond.field_name}' does not exist in bound datasets.",
                    True,
                )

    # 8. Dependency existence, version check & circular dependency detection.
    known_keys = {f"{m.name}@{m.version}": m for m in available_metrics}
    known_keys[f"{metric.name}@{metric.version}"] = metric

    for dep in metric.dependencies:
        d_key = f"{dep.metric_name}@{dep.version}"
        if d_key not in known_keys and available_metrics:
            _add(
                ExceptionSeverity.ERROR,
                ErrorCode.SOURCE_NOT_FOUND,
                f"dependency:{d_key}",
                f"Referenced dependency '{d_key}' not found in registry.",
                True,
            )

    if parsed is not None:
        declared_dep_names = {d.metric_name.casefold() for d in metric.dependencies}
        for mref in parsed.metric_refs:
            if mref.metric_name.casefold() not in declared_dep_names:
                _add(
                    ExceptionSeverity.WARNING,
                    ErrorCode.CONFIGURATION_ERROR,
                    f"formula_ref:{mref.metric_name}",
                    f"Formula calls METRIC('{mref.metric_name}') not listed in dependencies.",
                    False,
                )

    combined = [*available_metrics, metric]
    graph = build_dependency_graph(combined)
    cycles = detect_metric_cycles(graph)
    if cycles:
        cyc_str = " -> ".join(cycles[0])
        _add(
            ExceptionSeverity.CRITICAL,
            ErrorCode.METRIC_CYCLE_DETECTED,
            "dependencies",
            f"Circular metric dependency detected: {cyc_str}",
            True,
        )

    # Check dependency depth bound iteratively (prevents RecursionError on deep chains).
    def _dep_depth(start: str) -> int:
        max_d = 0
        stack: list[tuple[str, int, frozenset[str]]] = [(start, 0, frozenset({start}))]
        visited_depth: dict[str, int] = {start: 0}
        while stack:
            cur_k, cur_d, seen = stack.pop()
            if cur_d > max_d:
                max_d = cur_d
            if max_d > lim.max_dependency_depth:
                return max_d
            for dep in graph.get(cur_k, ()):
                if dep in seen:
                    continue
                next_d = cur_d + 1
                if next_d > visited_depth.get(dep, -1):
                    visited_depth[dep] = next_d
                    stack.append((dep, next_d, seen | {dep}))
        return max_d

    d_depth = _dep_depth(f"{metric.name}@{metric.version}")
    if d_depth > lim.max_dependency_depth:
        _add(
            ExceptionSeverity.ERROR,
            ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            "dependencies",
            f"Dependency depth {d_depth} exceeds max_dependency_depth "
            f"({lim.max_dependency_depth}).",
            True,
        )

    # Determine overall outcome.
    if any(
        i.blocking or i.severity in {ExceptionSeverity.ERROR, ExceptionSeverity.CRITICAL}
        for i in issues
    ):
        outcome = MetricValidationOutcome.INVALID
    elif any(i.severity is ExceptionSeverity.WARNING for i in issues):
        outcome = MetricValidationOutcome.WARNING
    else:
        outcome = MetricValidationOutcome.VALID
    return MetricValidationReport(outcome=outcome, issues=tuple(issues))
