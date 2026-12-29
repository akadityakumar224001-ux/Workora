"""Orchestration service for RBI-5 Business Calculations & Analytical Processing."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    ProcessingError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    PublicationStatus,
)
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.reporting.calc_evaluator import (
    apply_currency_policy,
    evaluate_filter_group,
    evaluate_metric_on_rows,
    round_for_presentation,
)
from workora_engine.services.reporting.calc_models import (
    CalculatedValueCell,
    CalculationLineage,
    CalculationRequest,
    CalculationResult,
    CalculationResultId,
    CalculationResultStatus,
    ValueStatus,
)
from workora_engine.services.reporting.calc_planner import build_calculation_plan
from workora_engine.services.reporting.formula_ast import parse_formula
from workora_engine.services.reporting.metric_models import AggregationMethod, MetricDefinition
from workora_engine.services.reporting.metric_registry import MetricRegistry
from workora_engine.services.reporting.modelling_models import (
    AnalyticalDatasetRecord,
    AnalyticalModelVersion,
)
from workora_engine.services.reporting.time_and_analytics import (
    compute_period_comparison,
    filter_rows_by_period,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    assert_registry_context_match,
)
from workora_engine.storage.tenant_local import (
    TenantScopedStorageBackend,
    resolve_tenant_write_target,
)

_logger = get_logger("reporting.calculation")


def _write_json(
    storage: LocalStorageBackend | TenantScopedStorageBackend,
    rel_key: str,
    payload: Any,
    *,
    context: TenantExecutionContext | None = None,
) -> tuple[str, int, str]:
    target, full_key = resolve_tenant_write_target(
        storage, rel_key, context=context, label="ReportingCalculationService"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
    sha = hashlib.sha256(encoded).hexdigest()
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".rbic_", delete=False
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
            f"Failed to write calculation result artifact: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    return full_key, len(encoded), sha


class ReportingCalculationService:
    """Executes approved RBI-4 metrics over validated RBI-3 models with exact Decimal lineage."""

    def __init__(
        self,
        metric_registry: MetricRegistry,
        *,
        storage: LocalStorageBackend | TenantScopedStorageBackend | None = None,
        artifact_registry: ArtifactRegistry | None = None,
    ) -> None:
        self._metrics = metric_registry
        if storage is not None and isinstance(storage, TenantScopedStorageBackend):
            assert_registry_context_match(
                metric_registry.context,
                storage.context,
                label="ReportingCalculationService",
            )
        if artifact_registry is not None:
            assert_registry_context_match(
                metric_registry.context,
                artifact_registry.context,
                label="ReportingCalculationService",
            )
        self._storage = storage
        self._artifacts = artifact_registry
        self._cache: dict[str, CalculationResult] = {}

    def _compute_group_metrics(
        self,
        order: tuple[str, ...],
        resolved: Mapping[str, MetricDefinition],
        group_rows: Sequence[Mapping[str, Any]],
    ) -> tuple[dict[str, Decimal | None], ValueStatus, list[str], int, int]:
        dep_vals: dict[str, Decimal | None] = {}
        last_status = ValueStatus.VALID
        warnings: list[str] = []
        null_cnt = 0
        inv_cnt = 0
        for key in order:
            mdef = resolved[key]
            # Predicate pushdown per metric definition.
            m_rows = (
                [r for r in group_rows if evaluate_filter_group(mdef.filters, r)]
                if mdef.filters is not None
                else group_rows
            )
            parsed = parse_formula(mdef.formula_expression)
            val, st, counters = evaluate_metric_on_rows(
                parsed.root,
                m_rows,
                metric_def=mdef,
                dep_values=dep_vals,
            )
            dep_vals[key] = val
            last_status = st
            warnings.extend(counters.warnings)
            null_cnt += counters.null_count
            inv_cnt += counters.invalid_count
        return dep_vals, last_status, warnings, null_cnt, inv_cnt

    def execute(
        self,
        request: CalculationRequest,
        rows: Sequence[Mapping[str, Any]],
        *,
        model: AnalyticalModelVersion | None = None,
        datasets: Mapping[str, AnalyticalDatasetRecord] | None = None,
        source_versions: tuple[tuple[str, int, str], ...] = (),
        cancel_check: Callable[[], bool] | None = None,
    ) -> CalculationResult:
        """Plan, filter, execute, validate, cache, and persist an analytical calculation."""
        t0 = time.monotonic()
        if cancel_check is not None and cancel_check():
            target = self._metrics.get_metric(request.metric_id, tenant_id=request.tenant_id)
            return CalculationResult(
                result_id=CalculationResultId.generate(),
                request_id=request.request_id,
                execution_id=request.execution_id,
                metric_id=target.metric_id,
                metric_name=target.name,
                metric_version=target.version,
                status=CalculationResultStatus.CANCELLED,
                cells=(),
                overall_value=None,
                overall_formatted=None,
                currency=None,
                precision_scale=target.precision.presentation_scale,
                dimensions=request.dimensions,
                reporting_period=request.reporting_period,
                comparison_period=request.comparison_period,
                comparison=None,
                reconciliation_passed=None,
                reconciliation_note="Cancelled prior to execution.",
                warnings=(),
                exceptions=(),
                rows_input=len(rows),
                rows_after_filter=0,
                lineage=CalculationLineage(
                    source_versions=source_versions,
                    model_id=model.model_id.value if model else None,
                    model_version=model.model_version if model else None,
                    metric_id=target.metric_id.value,
                    metric_version=target.version,
                    formula_version=target.formula_version,
                    plan_fingerprint="cancelled",
                    config_fingerprint=request.config.fingerprint(),
                    timezone_name=request.timezone_name,
                    reporting_currency=request.reporting_currency,
                ),
            )

        # 1. Plan & validate all references before touching data!
        plan, resolved = build_calculation_plan(
            request, self._metrics, model=model, datasets=datasets
        )
        root_key = f"{plan.metric_name}@{plan.metric_version}"
        target = resolved[root_key]

        # 2. Deterministic cache key covering ALL relevant versions & inputs.
        cache_key = canonical_sha256(
            {
                "source_versions": [list(s) for s in source_versions],
                "model_id": model.model_id.value if model else None,
                "model_version": model.model_version if model else None,
                "metric_id": target.metric_id.value,
                "metric_version": target.version,
                "plan_fp": plan.plan_fingerprint,
                "config_fp": request.config.fingerprint(),
                "dims": list(request.dimensions),
                "period": request.reporting_period.to_dict() if request.reporting_period else None,
                "cmp": request.comparison_period.to_dict() if request.comparison_period else None,
                "extra_filters": request.extra_filters.to_dict() if request.extra_filters else None,
                "rows_len": len(rows),
            }
        )
        if request.config.enable_cache and source_versions and cache_key in self._cache:
            cached = self._cache[cache_key]
            return replace(
                cached,
                result_id=CalculationResultId.generate(),
                request_id=request.request_id,
                execution_id=request.execution_id,
                cache_hit=True,
            )

        warnings: list[str] = list(plan.warnings)
        exceptions: list[str] = []

        # 3. Currency policy validation / conversion.
        cur_rows, active_currency = apply_currency_policy(
            rows,
            metric_def=target,
            currency_column=request.currency_column,
            reporting_currency=request.reporting_currency,
            fx_rates=request.fx_rates,
        )

        # 4. Predicate pushdown: extra request filters & reporting period window.
        filtered_rows: Sequence[Mapping[str, Any]] = cur_rows
        if request.extra_filters is not None:
            filtered_rows = [
                r for r in filtered_rows if evaluate_filter_group(request.extra_filters, r)
            ]

        cmp_value: Decimal | None = None
        if request.reporting_period is not None and target.time_semantics.date_field:
            df = target.time_semantics.date_field
            cur_period_rows = filter_rows_by_period(
                filtered_rows,
                date_field=df,
                window=request.reporting_period,
                timezone_name=request.timezone_name,
            )
            if request.comparison_period is not None:
                cmp_rows = filter_rows_by_period(
                    filtered_rows,
                    date_field=df,
                    window=request.comparison_period,
                    timezone_name=request.timezone_name,
                )
                c_deps, _cst, c_warn, _cn, _ci = self._compute_group_metrics(
                    plan.execution_order, resolved, cmp_rows
                )
                cmp_value = c_deps.get(root_key)
                warnings.extend(c_warn)
            filtered_rows = cur_period_rows

        rows_after_filter = len(filtered_rows)
        deadline = t0 + request.config.timeout_seconds

        # 5. Overall ungrouped control total calculation.
        o_deps, o_status, o_warn, o_null, o_inv = self._compute_group_metrics(
            plan.execution_order, resolved, filtered_rows
        )
        overall_val = o_deps.get(root_key)
        overall_fmt = round_for_presentation(
            overall_val,
            scale=target.precision.presentation_scale,
            mode=target.precision.rounding_mode,
        )
        warnings.extend(o_warn)

        # 6. Optional multi-dimensional grouping with bounded cardinality.
        cells: list[CalculatedValueCell] = []
        if request.dimensions:
            grouped: dict[tuple[str, ...], list[Mapping[str, Any]]] = {}
            for idx, r in enumerate(filtered_rows, start=1):
                if idx % 10_000 == 0 and time.monotonic() > deadline:
                    raise ProcessingError(
                        "Calculation exceeded timeout_seconds during grouping.",
                        code=ErrorCode.TIMEOUT_ERROR,
                    )
                gkey = tuple("" if r.get(d) is None else str(r.get(d)) for d in request.dimensions)
                if gkey not in grouped and len(grouped) >= request.config.max_groups:
                    raise ProcessingError(
                        f"Group count exceeded max_groups ({request.config.max_groups}).",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
                grouped.setdefault(gkey, []).append(r)

            for gkey, g_rows in sorted(grouped.items()):
                if len(cells) >= request.config.max_output_cells:
                    raise ProcessingError(
                        f"Output cell count exceeded max_output_cells "
                        f"({request.config.max_output_cells}).",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
                g_deps, g_status, g_warn, g_null, g_inv = self._compute_group_metrics(
                    plan.execution_order, resolved, g_rows
                )
                gv = g_deps.get(root_key)
                if request.reporting_period and request.reporting_period.is_partial:
                    g_status = ValueStatus.PARTIAL_PERIOD
                cells.append(
                    CalculatedValueCell(
                        group_key={
                            d: kv for d, kv in zip(request.dimensions, gkey, strict=True)
                        },
                        raw_value=gv,
                        formatted_value=round_for_presentation(
                            gv,
                            scale=target.precision.presentation_scale,
                            mode=target.precision.rounding_mode,
                        ),
                        currency=active_currency,
                        status=g_status,
                        source_row_count=len(g_rows),
                        excluded_row_count=0,
                        invalid_value_count=g_inv,
                        null_value_count=g_null,
                    )
                )
                warnings.extend(g_warn[:2])
        else:
            cells.append(
                CalculatedValueCell(
                    group_key={},
                    raw_value=overall_val,
                    formatted_value=overall_fmt,
                    currency=active_currency,
                    status=(
                        ValueStatus.PARTIAL_PERIOD
                        if (request.reporting_period and request.reporting_period.is_partial)
                        else o_status
                    ),
                    source_row_count=rows_after_filter,
                    excluded_row_count=len(rows) - rows_after_filter,
                    invalid_value_count=o_inv,
                    null_value_count=o_null,
                )
            )

        # 7. Independent exhaustive grouped-sum reconciliation (for additive SUM/COUNT!).
        recon_passed: bool | None = None
        recon_note = "Not applicable for non-additive or ungrouped calculation."
        if (
            request.config.verify_grouped_reconciliation
            and request.dimensions
            and target.aggregation_method in {AggregationMethod.SUM, AggregationMethod.COUNT}
            and overall_val is not None
        ):
            grp_sum = sum((c.raw_value for c in cells if c.raw_value is not None), Decimal(0))
            delta = abs(grp_sum - overall_val)
            recon_passed = delta <= request.config.reconciliation_tolerance
            recon_note = (
                f"Grouped sum {grp_sum} reconciled with control total {overall_val} "
                f"(delta={delta})."
                if recon_passed
                else f"Reconciliation mismatch: grouped={grp_sum}, control={overall_val}."
            )
            if not recon_passed:
                exceptions.append(recon_note)

        # 8. Period comparison result.
        comparison = None
        if request.comparison_period is not None:
            comparison = compute_period_comparison(
                f"{request.reporting_period.label if request.reporting_period else 'current'}"
                f"_vs_{request.comparison_period.label}",
                overall_val,
                cmp_value,
                current_partial=bool(
                    request.reporting_period and request.reporting_period.is_partial
                ),
                comparison_partial=request.comparison_period.is_partial,
            )

        # 9. Honest result status.
        if exceptions:
            status = CalculationResultStatus.REVIEW_REQUIRED
        elif o_status is ValueStatus.UNDEFINED_ZERO_DENOM or o_status is ValueStatus.PARTIAL_PERIOD:
            status = CalculationResultStatus.COMPLETED_WITH_WARNINGS
        elif warnings:
            status = CalculationResultStatus.COMPLETED_WITH_WARNINGS
        else:
            status = CalculationResultStatus.COMPLETED

        lineage = CalculationLineage(
            source_versions=source_versions,
            model_id=model.model_id.value if model else None,
            model_version=model.model_version if model else None,
            metric_id=target.metric_id.value,
            metric_version=target.version,
            formula_version=target.formula_version,
            plan_fingerprint=plan.plan_fingerprint,
            config_fingerprint=request.config.fingerprint(),
            timezone_name=request.timezone_name,
            reporting_currency=active_currency,
        )
        result = CalculationResult(
            result_id=CalculationResultId.generate(),
            request_id=request.request_id,
            execution_id=request.execution_id,
            metric_id=target.metric_id,
            metric_name=target.name,
            metric_version=target.version,
            status=status,
            cells=tuple(cells),
            overall_value=overall_val,
            overall_formatted=overall_fmt,
            currency=active_currency,
            precision_scale=target.precision.presentation_scale,
            dimensions=request.dimensions,
            reporting_period=request.reporting_period,
            comparison_period=request.comparison_period,
            comparison=comparison,
            reconciliation_passed=recon_passed,
            reconciliation_note=recon_note,
            warnings=tuple(dict.fromkeys(warnings)),
            exceptions=tuple(exceptions),
            rows_input=len(rows),
            rows_after_filter=rows_after_filter,
            lineage=lineage,
            cache_hit=False,
            duration_ms=int((time.monotonic() - t0) * 1000),
        )
        if request.config.enable_cache and source_versions:
            self._cache[cache_key] = result

        # 10. Optional E9 ArtifactRegistry persistence.
        if self._storage is not None:
            rel = (
                f"calculations/{request.job_id.value}/{request.execution_id.value}/"
                f"{result.result_id.value}.json"
            )
            key, sz, sha = _write_json(self._storage, rel, result.to_dict())
            if self._artifacts is not None:
                self._artifacts.register_artifact(
                    ArtifactRecord(
                        artifact_id=f"art_{result.result_id.value[5:17]}_calc",
                        execution_id=request.execution_id.value,
                        job_id=request.job_id.value,
                        artifact_name=f"{result.result_id.value}.json",
                        logical_name=f"calc_{target.name}_{target.version}.json",
                        artifact_type=ArtifactType.PROCESSED_DATA,
                        original_filename=f"{target.name}.json",
                        storage_key=key,
                        file_format="json",
                        mime_type="application/json",
                        size_bytes=sz,
                        sha256=sha,
                        created_at=utc_now(),
                        artifact_version=target.version,
                        source_stage="rbi_business_calculations",
                        lineage_ref=f"{target.metric_id.value}:{target.version}",
                        validation_status=(
                            ArtifactValidationStatus.WARNING
                            if warnings or exceptions
                            else ArtifactValidationStatus.VALID
                        ),
                        publication_status=PublicationStatus.STAGED,
                        record_count=len(cells),
                        tenant_id=self._artifacts.tenant_id,
                    )
                )

        ctx = LogContext(
            component="reporting.calculation",
            job_id=request.job_id.value,
            execution_id=request.execution_id.value,
            stage="rbi_business_calculations",
        )
        _logger.info(
            "RBI-5 calculation completed",
            extra=ctx.to_extra(
                metric_name=target.name,
                metric_version=target.version,
                status=status.value,
                cells=len(cells),
                rows_in=len(rows),
                reconciliation_passed=recon_passed,
            ),
        )
        return result

    def execute_many(
        self,
        requests: Sequence[CalculationRequest],
        rows: Sequence[Mapping[str, Any]],
        **kwargs: Any,
    ) -> tuple[CalculationResult, ...]:
        return tuple(self.execute(req, rows, **kwargs) for req in requests)
