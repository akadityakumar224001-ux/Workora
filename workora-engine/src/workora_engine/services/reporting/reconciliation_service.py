"""Versioned reconciliation registry & orchestration service for RBI-6."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256, utc_now
from workora_engine.core.security import resolve_safe_path
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationStatus,
    PublicationStatus,
)
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.reporting._hydration import (
    HydrationStatus,
    log_degraded_hydration,
    reconciliation_definition_from_dict,
)
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    assert_registry_context_match,
    resolve_tenant_registry_root,
)
from workora_engine.exceptions.models import ExceptionStatus
from workora_engine.services.reporting.calc_models import CalculationResult
from workora_engine.services.reporting.modelling_models import ApprovalStatus
from workora_engine.services.reporting.reconciliation_checks import (
    check_period_completeness,
    reconcile_aggregates,
    verify_calculation_result,
)
from workora_engine.services.reporting.reconciliation_exceptions import (
    assess_release_eligibility,
    build_exceptions_from_findings,
    compute_quality_score,
    determine_outcome_status,
    summarize_severities,
    transition_reconciliation_exception,
)
from workora_engine.services.reporting.reconciliation_matching import match_records
from workora_engine.services.reporting.reconciliation_models import (
    AggregateCheckResult,
    AggregateOp,
    AnalyticalVerificationResult,
    PeriodCompletenessFinding,
    ReconciliationConfigId,
    ReconciliationDefinition,
    ReconciliationException,
    ReconciliationExecutionId,
    ReconciliationExecutionResult,
    ReconciliationLineage,
    ReconciliationMatchStatus,
    ReconciliationOutcomeStatus,
    ReconciliationResultId,
    ReconciliationSummary,
    ReleaseEligibility,
    ReleaseEligibilityAssessment,
    ReleasePolicyConfig,
)
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant_local import (
    TenantScopedStorageBackend,
    resolve_tenant_write_target,
)

_logger = get_logger("reporting.reconciliation")


def _write_atomic_json(
    base_dir: Path,
    rel_key: str,
    payload: Any,
) -> tuple[str, int, str]:
    target = resolve_safe_path(base_dir, rel_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
    sha = hashlib.sha256(encoded).hexdigest()
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".rbir_", delete=False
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
            f"Failed to persist reconciliation artifact: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    return rel_key, len(encoded), sha


class ReconciliationDefinitionRegistry:
    """Tenant-isolated, immutable versioned registry for RBI-6 definitions."""

    def __init__(
        self,
        *,
        persist_dir: Path | None = None,
        context: TenantExecutionContext,
    ) -> None:
        import threading as _threading

        self._lock = _threading.RLock()
        self._context, self._persist_dir = resolve_tenant_registry_root(
            persist_dir, context, label="ReconciliationDefinitionRegistry"
        )
        self._defs: dict[tuple[str, str, str], ReconciliationDefinition] = {}
        self._hydration_status = HydrationStatus()
        if self._persist_dir is not None:
            self._load_from_disk()

    @property
    def hydration_status(self) -> HydrationStatus:
        return self._hydration_status

    @property
    def context(self) -> TenantExecutionContext:
        return self._context

    @property
    def tenant_id(self) -> str:
        return self._context.tenant_id

    def _assert_tenant_id(self, supplied_tenant_id: str | None, *, action: str) -> str:
        if supplied_tenant_id is not None and supplied_tenant_id != self._context.tenant_id:
            raise SecurityError(
                f"Cross-tenant {action} denied by ReconciliationDefinitionRegistry.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        return self._context.tenant_id

    def _load_from_disk(self) -> None:
        if self._persist_dir is None:
            return
        loaded = 0
        malformed = 0
        mismatched = 0
        persistence_errors = 0
        sub = self._persist_dir / "registry" / "reporting_reconciliations"
        if not sub.exists() or sub.is_symlink():
            return
        for path in sorted(sub.glob("*.json")):
            if path.is_symlink():
                mismatched += 1
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    malformed += 1
                    continue
                rec = reconciliation_definition_from_dict(raw)
                if rec.tenant_id is not None and rec.tenant_id != self._context.tenant_id:
                    mismatched += 1
                    continue
                key = (self._context.tenant_id, rec.reconciliation_id.value, rec.version)
                self._defs[key] = rec
                loaded += 1
            except OSError:
                persistence_errors += 1
                continue
            except (ValueError, KeyError, TypeError, ProcessingError, SecurityError):
                malformed += 1
                continue
        self._hydration_status = HydrationStatus(
            loaded_count=loaded,
            skipped_malformed_count=malformed,
            quarantined_mismatched_count=mismatched,
            persistence_error_count=persistence_errors,
        )
        log_degraded_hydration("reporting.reconciliation", self._hydration_status)

    def register(self, definition: ReconciliationDefinition) -> ReconciliationDefinition:
        self._assert_tenant_id(definition.tenant_id, action="register")
        with self._lock:
            key = (self._context.tenant_id, definition.reconciliation_id.value, definition.version)
            if key in self._defs:
                existing = self._defs[key]
                if existing.config_fingerprint() != definition.config_fingerprint():
                    raise DataError(
                        f"Reconciliation '{definition.reconciliation_id.value}@"
                        f"{definition.version}' already exists with different content; "
                        "create a new version instead.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                    )
                return existing
            if self._persist_dir is not None:
                rel = (
                    f"registry/reporting_reconciliations/"
                    f"{definition.reconciliation_id.value}_v{definition.version}.json"
                )
                _write_atomic_json(self._persist_dir, rel, definition.to_dict())
            self._defs[key] = definition
            return definition

    def approve(
        self,
        reconciliation_id: ReconciliationConfigId,
        version: str,
        *,
        approved_by: str,
        tenant_id: str | None = None,
        context: TenantExecutionContext | None = None,
    ) -> ReconciliationDefinition:
        assert_registry_context_match(
            self._context, context, label="ReconciliationDefinitionRegistry"
        )
        self._assert_tenant_id(tenant_id, action="approve")
        if not approved_by.strip():
            raise ProcessingError(
                "approved_by must not be empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        with self._lock:
            rec = self.get(reconciliation_id, version, tenant_id=self._context.tenant_id)
            approved = replace(
                rec,
                approval_status=ApprovalStatus.APPROVED,
                approved_by=approved_by.strip(),
            )
            key = (self._context.tenant_id, reconciliation_id.value, version)
            if self._persist_dir is not None:
                rel = (
                    f"registry/reporting_reconciliations/"
                    f"{reconciliation_id.value}_v{version}.json"
                )
                _write_atomic_json(self._persist_dir, rel, approved.to_dict())
            self._defs[key] = approved
            return approved

    def get(
        self,
        reconciliation_id: ReconciliationConfigId,
        version: str,
        *,
        tenant_id: str | None = None,
        context: TenantExecutionContext | None = None,
    ) -> ReconciliationDefinition:
        assert_registry_context_match(
            self._context, context, label="ReconciliationDefinitionRegistry"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="get")
        with self._lock:
            rec = self._defs.get((bound_tid, reconciliation_id.value, version))
            if rec is None:
                raise DataError(
                    f"Reconciliation definition '{reconciliation_id.value}@{version}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                )
            if rec.tenant_id is not None and rec.tenant_id != bound_tid:
                raise SecurityError(
                    "Tenant isolation violation accessing reconciliation definition.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            return rec

    def list_definitions(
        self,
        *,
        tenant_id: str | None = None,
        include_global: bool = True,
        context: TenantExecutionContext | None = None,
    ) -> tuple[ReconciliationDefinition, ...]:
        assert_registry_context_match(
            self._context, context, label="ReconciliationDefinitionRegistry"
        )
        bound_tid = self._assert_tenant_id(tenant_id, action="list_definitions")
        with self._lock:
            out: list[ReconciliationDefinition] = []
            for rec in sorted(
                self._defs.values(),
                key=lambda d: (d.reconciliation_id.value, d.version),
            ):
                if rec.tenant_id == bound_tid or (include_global and rec.tenant_id is None):
                    out.append(rec)
            return tuple(out)


class ReportingReconciliationService:
    """Orchestrates deterministic RBI-6 reconciliation, verification, exceptions & release."""

    def __init__(
        self,
        *,
        registry: ReconciliationDefinitionRegistry | None = None,
        storage: LocalStorageBackend | TenantScopedStorageBackend | None = None,
        artifact_registry: ArtifactRegistry | None = None,
        tenant_context: TenantExecutionContext | None = None,
    ) -> None:
        if registry is not None:
            self._registry = registry
        else:
            derived = (
                tenant_context
                if tenant_context is not None
                else (artifact_registry.context if artifact_registry is not None else None)
            )
            if derived is None:
                raise SecurityError(
                    "Verified TenantExecutionContext is required for reconciliation registry.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            self._registry = ReconciliationDefinitionRegistry(context=derived)
        self._storage = storage
        self._artifacts = artifact_registry
        self._history: list[ReconciliationExecutionResult] = []
        self._idempotency: dict[str, ReconciliationExecutionResult] = {}
        self._version_counter: Counter[str] = Counter()

    def execute(
        self,
        definition: ReconciliationDefinition,
        source_rows: Sequence[Mapping[str, Any]],
        target_rows: Sequence[Mapping[str, Any]],
        *,
        job_id: JobId | None = None,
        core_execution_id: ExecutionId | None = None,
        source_sha256: str | None = None,
        expected_source_sha256: str | None = None,
        target_sha256: str | None = None,
        expected_target_sha256: str | None = None,
        calc_result: CalculationResult | None = None,
        verify_measure_field: str | None = None,
        verify_op: AggregateOp | None = None,
        verify_date_field: str | None = None,
        verify_tolerance: Decimal = Decimal("0"),
        period_observed_source_counts: Mapping[str, int] | None = None,
        period_observed_checksums: Mapping[str, str] | None = None,
        period_failed: Sequence[str] = (),
        period_zero_activity: Sequence[str] = (),
        period_duplicate: Sequence[str] = (),
        period_partial: Sequence[str] = (),
        release_policy: ReleasePolicyConfig | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> ReconciliationExecutionResult:
        """Run full reconciliation, aggregate checks, verification, exceptions & release gating."""
        t_start = time.perf_counter()
        timings: dict[str, float] = {}
        r_job = job_id or JobId.generate()
        r_core_exec = core_execution_id or ExecutionId.generate()
        r_exec = ReconciliationExecutionId.generate()
        policy = release_policy or ReleasePolicyConfig()

        # Checksum integrity checks (fail fast on tampered/changed source inputs).
        if (
            expected_source_sha256 is not None
            and source_sha256 is not None
            and expected_source_sha256 != source_sha256
        ):
            raise SecurityError(
                "Source dataset SHA-256 checksum mismatch.",
                code=ErrorCode.SOURCE_INTEGRITY_FAILED,
            )
        if (
            expected_target_sha256 is not None
            and target_sha256 is not None
            and expected_target_sha256 != target_sha256
        ):
            raise SecurityError(
                "Target dataset SHA-256 checksum mismatch.",
                code=ErrorCode.SOURCE_INTEGRITY_FAILED,
            )

        if cancel_check is not None and cancel_check():
            return self._build_cancelled_result(
                definition,
                r_exec,
                r_job,
                r_core_exec,
                source_sha256,
                target_sha256,
                policy,
            )

        # Deterministic idempotency fingerprint.
        idem_key = canonical_sha256(
            {
                "cfg": definition.config_fingerprint(),
                "src_sha": source_sha256,
                "tgt_sha": target_sha256,
                "src_len": len(source_rows),
                "tgt_len": len(target_rows),
                "policy": policy.fingerprint(),
                "calc_id": calc_result.result_id.value if calc_result else None,
            }
        )
        if source_sha256 and target_sha256 and idem_key in self._idempotency:
            prior = self._idempotency[idem_key]
            return replace(
                prior,
                result_id=ReconciliationResultId.generate(),
                execution_id=r_exec,
                job_id=r_job,
                core_execution_id=r_core_exec,
                cache_hit=True,
            )

        deadline = t_start + definition.timeout_seconds

        # 1. Record-level deterministic matching.
        t0 = time.perf_counter()
        match_entries = match_records(source_rows, target_rows, definition)
        timings["matching_ms"] = (time.perf_counter() - t0) * 1000.0
        if time.perf_counter() > deadline:
            raise ProcessingError(
                "Reconciliation timed out during record matching.",
                code=ErrorCode.TIMEOUT_ERROR,
            )

        # 2. Aggregate & control-total reconciliation.
        t0 = time.perf_counter()
        agg_results: tuple[AggregateCheckResult, ...] = ()
        if definition.aggregate_checks:
            agg_results = reconcile_aggregates(
                source_rows, target_rows, definition.aggregate_checks
            )
        timings["aggregates_ms"] = (time.perf_counter() - t0) * 1000.0

        # 3. Independent RBI-5 analytical verification.
        t0 = time.perf_counter()
        ver_results: tuple[AnalyticalVerificationResult, ...] = ()
        if calc_result is not None:
            ver_results = verify_calculation_result(
                calc_result,
                source_rows,
                measure_field=verify_measure_field,
                op=verify_op,
                date_field=verify_date_field,
                expected_source_sha256=source_sha256,
                tolerance=verify_tolerance,
            )
        timings["verification_ms"] = (time.perf_counter() - t0) * 1000.0

        # 4. Period completeness checks.
        t0 = time.perf_counter()
        period_findings: tuple[PeriodCompletenessFinding, ...] = ()
        if definition.period_rule is not None:
            period_findings = check_period_completeness(
                source_rows,
                definition.period_rule,
                observed_source_counts=period_observed_source_counts,
                observed_period_checksums=period_observed_checksums,
                failed_periods=period_failed,
                zero_activity_periods=period_zero_activity,
                duplicate_periods=period_duplicate,
                partial_periods=period_partial,
            )
        timings["completeness_ms"] = (time.perf_counter() - t0) * 1000.0

        # 5. Exception generation, scoring, outcome & release eligibility.
        t0 = time.perf_counter()
        exceptions = build_exceptions_from_findings(
            definition,
            r_exec,
            match_entries,
            agg_results,
            ver_results,
            period_findings,
        )
        timings["exceptions_ms"] = (time.perf_counter() - t0) * 1000.0

        counts = Counter(m.status for m in match_entries)
        reconciled_totals: dict[str, str] = {}
        unreconciled_totals: dict[str, str] = {}
        for ag in agg_results:
            if ag.group_key:
                continue
            if ag.passed and ag.source_aggregate is not None:
                reconciled_totals[ag.name] = str(ag.source_aggregate)
            elif not ag.passed and ag.absolute_variance is not None:
                unreconciled_totals[ag.name] = str(ag.absolute_variance)

        comp_summary = Counter(p.status.value for p in period_findings)
        qscore = compute_quality_score(
            match_entries, agg_results, ver_results, period_findings, exceptions
        )
        outcome = determine_outcome_status(exceptions, agg_results, ver_results)
        release = assess_release_eligibility(
            definition,
            exceptions,
            agg_results,
            ver_results,
            period_findings,
            policy,
        )
        warnings: list[str] = []
        if counts.get(ReconciliationMatchStatus.MATCHED_WITH_VARIANCE, 0) > 0:
            warnings.append(
                f"{counts[ReconciliationMatchStatus.MATCHED_WITH_VARIANCE]} record(s) matched "
                "within tolerance; actual differences preserved."
            )
        if qscore.unassessed_checks:
            warnings.append(
                f"Unassessed check component(s): {', '.join(qscore.unassessed_checks)}."
            )

        summary = ReconciliationSummary(
            total_source_records=len(source_rows),
            total_target_records=len(target_rows),
            matched_records=(
                counts.get(ReconciliationMatchStatus.EXACT_MATCH, 0)
                + counts.get(ReconciliationMatchStatus.MATCHED_WITH_VARIANCE, 0)
                + counts.get(ReconciliationMatchStatus.PARTIAL_MATCH, 0)
            ),
            exact_matches=counts.get(ReconciliationMatchStatus.EXACT_MATCH, 0),
            variance_matches=counts.get(ReconciliationMatchStatus.MATCHED_WITH_VARIANCE, 0),
            partial_matches=counts.get(ReconciliationMatchStatus.PARTIAL_MATCH, 0),
            unmatched_source=counts.get(ReconciliationMatchStatus.UNMATCHED_SOURCE, 0),
            unmatched_target=counts.get(ReconciliationMatchStatus.UNMATCHED_TARGET, 0),
            duplicate_source=counts.get(ReconciliationMatchStatus.DUPLICATE_SOURCE, 0),
            duplicate_target=counts.get(ReconciliationMatchStatus.DUPLICATE_TARGET, 0),
            conflicting_records=counts.get(ReconciliationMatchStatus.CONFLICTING_RECORD, 0),
            ambiguous_matches=counts.get(ReconciliationMatchStatus.AMBIGUOUS_MATCH, 0),
            invalid_records=counts.get(ReconciliationMatchStatus.INVALID_RECORD, 0),
            exceptions_by_severity=summarize_severities(exceptions),
            reconciled_totals=reconciled_totals,
            unreconciled_totals=unreconciled_totals,
            completeness_summary=dict(comp_summary),
            warnings=tuple(warnings),
            quality_score=qscore,
            outcome_status=outcome,
        )

        self._version_counter[definition.reconciliation_id.value] += 1
        res_ver = self._version_counter[definition.reconciliation_id.value]
        lineage = ReconciliationLineage(
            reconciliation_id=definition.reconciliation_id.value,
            reconciliation_version=definition.version,
            config_fingerprint=definition.config_fingerprint(),
            source_dataset_ref=definition.source_dataset_ref,
            source_version=definition.source_version,
            source_sha256=source_sha256,
            target_dataset_ref=definition.target_dataset_ref,
            target_version=definition.target_version,
            target_sha256=target_sha256,
            model_id=calc_result.lineage.model_id if calc_result else None,
            model_version=calc_result.lineage.model_version if calc_result else None,
            metric_id=calc_result.lineage.metric_id if calc_result else None,
            metric_version=calc_result.lineage.metric_version if calc_result else None,
            calculation_execution_id=(
                calc_result.execution_id.value if calc_result else None
            ),
        )
        timings["total_ms"] = (time.perf_counter() - t_start) * 1000.0
        result = ReconciliationExecutionResult(
            result_id=ReconciliationResultId.generate(),
            reconciliation_id=definition.reconciliation_id,
            execution_id=r_exec,
            job_id=r_job,
            core_execution_id=r_core_exec,
            result_version=res_ver,
            summary=summary,
            release_assessment=release,
            match_entries=match_entries,
            aggregate_results=agg_results,
            analytical_verifications=ver_results,
            completeness_findings=period_findings,
            exceptions=exceptions,
            lineage=lineage,
            timings_ms=timings,
        )
        self._history.append(result)
        if source_sha256 and target_sha256:
            self._idempotency[idem_key] = result

        self._persist_artifacts(result, definition)
        ctx = LogContext(
            component="reporting.reconciliation",
            job_id=r_job.value,
            execution_id=r_core_exec.value,
            stage="rbi_reconciliation_verification",
        )
        _logger.info(
            "RBI-6 reconciliation completed",
            extra=ctx.to_extra(
                reconciliation_id=definition.reconciliation_id.value,
                outcome=outcome.value,
                release_eligibility=release.eligibility.value,
                exceptions=len(exceptions),
                source_rows=len(source_rows),
                target_rows=len(target_rows),
            ),
        )
        return result

    def _build_cancelled_result(
        self,
        definition: ReconciliationDefinition,
        r_exec: ReconciliationExecutionId,
        r_job: JobId,
        r_core_exec: ExecutionId,
        source_sha256: str | None,
        target_sha256: str | None,
        policy: ReleasePolicyConfig,
    ) -> ReconciliationExecutionResult:
        qscore = compute_quality_score((), (), (), (), ())
        summary = ReconciliationSummary(
            total_source_records=0,
            total_target_records=0,
            matched_records=0,
            exact_matches=0,
            variance_matches=0,
            partial_matches=0,
            unmatched_source=0,
            unmatched_target=0,
            duplicate_source=0,
            duplicate_target=0,
            conflicting_records=0,
            ambiguous_matches=0,
            invalid_records=0,
            exceptions_by_severity=summarize_severities(()),
            reconciled_totals={},
            unreconciled_totals={},
            completeness_summary={},
            warnings=("Reconciliation cancelled before execution.",),
            quality_score=qscore,
            outcome_status=ReconciliationOutcomeStatus.FAILED,
        )
        release = ReleaseEligibilityAssessment(
            eligibility=ReleaseEligibility.BLOCKED,
            blocking_reasons=("Reconciliation was cancelled before completion.",),
            warning_reasons=(),
            policy_fingerprint=policy.fingerprint(),
        )
        return ReconciliationExecutionResult(
            result_id=ReconciliationResultId.generate(),
            reconciliation_id=definition.reconciliation_id,
            execution_id=r_exec,
            job_id=r_job,
            core_execution_id=r_core_exec,
            result_version=0,
            summary=summary,
            release_assessment=release,
            match_entries=(),
            aggregate_results=(),
            analytical_verifications=(),
            completeness_findings=(),
            exceptions=(),
            lineage=ReconciliationLineage(
                reconciliation_id=definition.reconciliation_id.value,
                reconciliation_version=definition.version,
                config_fingerprint=definition.config_fingerprint(),
                source_dataset_ref=definition.source_dataset_ref,
                source_version=definition.source_version,
                source_sha256=source_sha256,
                target_dataset_ref=definition.target_dataset_ref,
                target_version=definition.target_version,
                target_sha256=target_sha256,
            ),
        )

    def _persist_artifacts(
        self,
        result: ReconciliationExecutionResult,
        definition: ReconciliationDefinition,
    ) -> None:
        if self._storage is None:
            return
        if self._artifacts is not None:
            assert_registry_context_match(
                self._registry.context,
                self._artifacts.context,
                label="ReportingReconciliationService",
            )
        base_rel = (
            f"reconciliations/{result.job_id.value}/{result.execution_id.value}/"
            f"{result.result_id.value}"
        )
        r_target, r_full_key = resolve_tenant_write_target(
            self._storage,
            f"{base_rel}_report.json",
            context=self._registry.context,
            label="ReportingReconciliationService",
        )
        e_target, e_full_key = resolve_tenant_write_target(
            self._storage,
            f"{base_rel}_exceptions.json",
            context=self._registry.context,
            label="ReportingReconciliationService",
        )
        _, r_sz, r_sha = _write_atomic_json(
            r_target.parent, r_target.name, result.to_dict()
        )
        _, e_sz, e_sha = _write_atomic_json(
            e_target.parent,
            e_target.name,
            [e.to_dict() for e in result.exceptions],
        )
        r_key = r_full_key
        e_key = e_full_key
        if self._artifacts is None:
            return
        val_status = (
            ArtifactValidationStatus.INVALID
            if result.summary.outcome_status is ReconciliationOutcomeStatus.NOT_RECONCILED
            else (
                ArtifactValidationStatus.WARNING
                if result.exceptions
                else ArtifactValidationStatus.VALID
            )
        )
        short = result.result_id.value[6:18]
        self._artifacts.register_artifact(
            ArtifactRecord(
                artifact_id=f"art_{short}_rrec",
                execution_id=result.core_execution_id.value,
                job_id=result.job_id.value,
                artifact_name=f"{result.result_id.value}_report.json",
                logical_name=f"reconciliation_{definition.name}_v{definition.version}.json",
                artifact_type=ArtifactType.RECONCILIATION_REPORT,
                original_filename=f"{definition.name}_reconciliation.json",
                storage_key=r_key,
                file_format="json",
                mime_type="application/json",
                size_bytes=r_sz,
                sha256=r_sha,
                created_at=utc_now(),
                artifact_version=definition.version,
                source_stage="rbi_reconciliation_verification",
                lineage_ref=f"{definition.reconciliation_id.value}:{definition.version}",
                validation_status=val_status,
                publication_status=PublicationStatus.STAGED,
                record_count=len(result.match_entries),
                tenant_id=self._artifacts.tenant_id,
            )
        )
        self._artifacts.register_artifact(
            ArtifactRecord(
                artifact_id=f"art_{short}_rexc",
                execution_id=result.core_execution_id.value,
                job_id=result.job_id.value,
                artifact_name=f"{result.result_id.value}_exceptions.json",
                logical_name=f"reconciliation_{definition.name}_exceptions.json",
                artifact_type=ArtifactType.EXCEPTION_REPORT,
                original_filename=f"{definition.name}_exceptions.json",
                storage_key=e_key,
                file_format="json",
                mime_type="application/json",
                size_bytes=e_sz,
                sha256=e_sha,
                created_at=utc_now(),
                artifact_version=definition.version,
                source_stage="rbi_reconciliation_verification",
                lineage_ref=f"{definition.reconciliation_id.value}:{definition.version}",
                validation_status=val_status,
                publication_status=PublicationStatus.STAGED,
                record_count=len(result.exceptions),
                tenant_id=self._artifacts.tenant_id,
            )
        )

    def transition_exception(
        self,
        exception: ReconciliationException,
        target_status: ExceptionStatus,
        *,
        actor: str,
        reason: str,
        allow_critical_waiver: bool = False,
    ) -> ReconciliationException:
        return transition_reconciliation_exception(
            exception,
            target_status,
            actor=actor,
            reason=reason,
            allow_critical_waiver=allow_critical_waiver,
        )

    def list_results(self) -> tuple[ReconciliationExecutionResult, ...]:
        """Return append-only historical reconciliation results (never overwritten)."""
        return tuple(self._history)
