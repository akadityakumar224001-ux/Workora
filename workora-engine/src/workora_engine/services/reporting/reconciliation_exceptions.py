"""Exception governance, quality scoring & release eligibility for RBI-6."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import utc_now
from workora_engine.core.status import ExceptionSeverity
from workora_engine.exceptions.models import ALLOWED_EXCEPTION_TRANSITIONS, ExceptionStatus
from workora_engine.services.reporting.modelling_models import ApprovalStatus
from workora_engine.services.reporting.reconciliation_models import (
    AggregateCheckResult,
    AnalyticalVerificationResult,
    PeriodCompletenessFinding,
    PeriodCompletenessStatus,
    QualityScoreBreakdown,
    ReconciliationDefinition,
    ReconciliationException,
    ReconciliationExceptionAuditEvent,
    ReconciliationExceptionId,
    ReconciliationExecutionId,
    ReconciliationMatchStatus,
    ReconciliationOutcomeStatus,
    RecordMatchEntry,
    ReleaseEligibility,
    ReleaseEligibilityAssessment,
    ReleasePolicyConfig,
)


def build_exceptions_from_findings(
    definition: ReconciliationDefinition,
    execution_id: ReconciliationExecutionId,
    match_entries: Sequence[RecordMatchEntry],
    aggregate_results: Sequence[AggregateCheckResult],
    analytical_verifications: Sequence[AnalyticalVerificationResult],
    completeness_findings: Sequence[PeriodCompletenessFinding],
) -> tuple[ReconciliationException, ...]:
    """Generate structured, prioritised exceptions from reconciliation findings."""
    out: list[ReconciliationException] = []
    limit = definition.max_exceptions

    def _add(exc: ReconciliationException) -> None:
        if len(out) < limit:
            out.append(exc)

    for m in match_entries:
        if m.status in {
            ReconciliationMatchStatus.EXACT_MATCH,
            ReconciliationMatchStatus.MATCHED_WITH_VARIANCE,
        }:
            continue
        if m.status in {
            ReconciliationMatchStatus.CONFLICTING_RECORD,
            ReconciliationMatchStatus.INVALID_RECORD,
        }:
            sev = ExceptionSeverity.ERROR
        elif m.status in {
            ReconciliationMatchStatus.AMBIGUOUS_MATCH,
            ReconciliationMatchStatus.DUPLICATE_SOURCE,
            ReconciliationMatchStatus.DUPLICATE_TARGET,
        }:
            sev = ExceptionSeverity.WARNING
        else:
            sev = ExceptionSeverity.WARNING
        field_refs = tuple(o.source_field for o in m.field_outcomes if not o.exact_match)
        diff_txt = "; ".join(
            f"{o.source_field}={o.difference}"
            for o in m.field_outcomes
            if not o.exact_match and o.difference
        )
        _add(
            ReconciliationException(
                exception_id=ReconciliationExceptionId.generate(),
                reconciliation_id=definition.reconciliation_id,
                execution_id=execution_id,
                source_ref=definition.source_dataset_ref,
                target_ref=definition.target_dataset_ref,
                record_refs=m.source_refs + m.target_refs + m.candidate_refs,
                field_refs=field_refs,
                exception_category=m.status.value,
                severity=sev,
                description=f"Record reconciliation status: {m.status.value}",
                evidence=m.evidence,
                variance=diff_txt or None,
                applied_tolerance=m.tolerance_applied,
                recommended_investigation=(
                    "Inspect source/target records and resolve duplicate or conflict manually."
                ),
            )
        )

    for ag in aggregate_results:
        if ag.passed:
            continue
        _add(
            ReconciliationException(
                exception_id=ReconciliationExceptionId.generate(),
                reconciliation_id=definition.reconciliation_id,
                execution_id=execution_id,
                source_ref=definition.source_dataset_ref,
                target_ref=definition.target_dataset_ref,
                record_refs=(),
                field_refs=(ag.name,),
                exception_category="AGGREGATE_MISMATCH",
                severity=ExceptionSeverity.CRITICAL,
                description=f"Aggregate control-total mismatch for '{ag.name}'.",
                evidence=ag.note or f"source={ag.source_aggregate}, target={ag.target_aggregate}",
                variance=str(ag.absolute_variance) if ag.absolute_variance is not None else None,
                applied_tolerance=ag.tolerance_applied,
                recommended_investigation="Reconcile missing/duplicate records before release.",
            )
        )

    for av in analytical_verifications:
        if av.passed:
            continue
        _add(
            ReconciliationException(
                exception_id=ReconciliationExceptionId.generate(),
                reconciliation_id=definition.reconciliation_id,
                execution_id=execution_id,
                source_ref=definition.source_dataset_ref,
                target_ref=av.lineage_ref,
                record_refs=(),
                field_refs=(av.check_name,),
                exception_category="ANALYTICAL_VERIFICATION_FAILURE",
                severity=ExceptionSeverity.CRITICAL,
                description=f"Independent verification failed: {av.check_name}.",
                evidence=av.note or f"expected={av.expected_value}, observed={av.observed_value}",
                variance=str(av.difference) if av.difference is not None else None,
                applied_tolerance=None,
                recommended_investigation="Investigate calculation lineage and raw source inputs.",
            )
        )

    for pf in completeness_findings:
        if pf.status in {
            PeriodCompletenessStatus.COMPLETE,
            PeriodCompletenessStatus.ZERO_ACTIVITY,
        }:
            continue
        sev = (
            ExceptionSeverity.CRITICAL
            if pf.status in {
                PeriodCompletenessStatus.MISSING_SOURCE,
                PeriodCompletenessStatus.PROCESSING_FAILURE,
            }
            else ExceptionSeverity.WARNING
        )
        _add(
            ReconciliationException(
                exception_id=ReconciliationExceptionId.generate(),
                reconciliation_id=definition.reconciliation_id,
                execution_id=execution_id,
                source_ref=definition.source_dataset_ref,
                target_ref=pf.period_label,
                record_refs=(),
                field_refs=(),
                exception_category=f"PERIOD_{pf.status.value}",
                severity=sev,
                description=f"Period '{pf.period_label}' completeness: {pf.status.value}.",
                evidence=pf.detail,
                variance=None,
                applied_tolerance=None,
                recommended_investigation="Verify expected period submissions before publication.",
            )
        )

    return tuple(out)


def transition_reconciliation_exception(
    exception: ReconciliationException,
    target_status: ExceptionStatus,
    *,
    actor: str,
    reason: str,
    allow_critical_waiver: bool = False,
) -> ReconciliationException:
    """Controlled lifecycle transition reusing E7 ALLOWED_EXCEPTION_TRANSITIONS."""
    if not actor.strip() or not reason.strip():
        raise ProcessingError(
            "Exception transitions require non-empty actor and reason.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if target_status not in ALLOWED_EXCEPTION_TRANSITIONS[exception.status]:
        raise ProcessingError(
            f"Illegal exception transition: {exception.status.value} -> {target_status.value}.",
            code=ErrorCode.INVALID_STATE_TRANSITION,
        )
    if (
        target_status is ExceptionStatus.WAIVED
        and exception.severity is ExceptionSeverity.CRITICAL
        and not allow_critical_waiver
    ):
        raise ProcessingError(
            "Critical reconciliation exceptions cannot be waived without explicit authorisation.",
            code=ErrorCode.INVALID_STATE_TRANSITION,
        )
    event = ReconciliationExceptionAuditEvent(
        timestamp=utc_now(),
        actor=actor.strip(),
        action=f"TRANSITION_{target_status.value}",
        from_status=exception.status,
        to_status=target_status,
        reason=reason.strip(),
    )
    return replace(
        exception,
        status=target_status,
        waiver_reason=reason.strip() if target_status is ExceptionStatus.WAIVED else None,
        audit_events=exception.audit_events + (event,),
    )


def compute_quality_score(
    match_entries: Sequence[RecordMatchEntry],
    aggregate_results: Sequence[AggregateCheckResult],
    analytical_verifications: Sequence[AnalyticalVerificationResult],
    completeness_findings: Sequence[PeriodCompletenessFinding],
    exceptions: Sequence[ReconciliationException],
) -> QualityScoreBreakdown:
    """Compute transparent weighted score; explicitly tracks unassessed checks & criticals."""
    components: dict[str, Decimal | None] = {}
    unassessed: list[str] = []

    if match_entries:
        ok_m = sum(
            1
            for m in match_entries
            if m.status
            in {
                ReconciliationMatchStatus.EXACT_MATCH,
                ReconciliationMatchStatus.MATCHED_WITH_VARIANCE,
            }
        )
        components["record_match_rate"] = (
            Decimal(ok_m) / Decimal(len(match_entries)) * Decimal(100)
        ).quantize(Decimal("0.01"))
    else:
        components["record_match_rate"] = None
        unassessed.append("record_match_rate")

    if aggregate_results:
        ok_a = sum(1 for a in aggregate_results if a.passed)
        components["aggregate_pass_rate"] = (
            Decimal(ok_a) / Decimal(len(aggregate_results)) * Decimal(100)
        ).quantize(Decimal("0.01"))
    else:
        components["aggregate_pass_rate"] = None
        unassessed.append("aggregate_pass_rate")

    if analytical_verifications:
        ok_v = sum(1 for v in analytical_verifications if v.passed)
        components["analytical_verification_rate"] = (
            Decimal(ok_v) / Decimal(len(analytical_verifications)) * Decimal(100)
        ).quantize(Decimal("0.01"))
    else:
        components["analytical_verification_rate"] = None
        unassessed.append("analytical_verification_rate")

    if completeness_findings:
        ok_p = sum(
            1
            for p in completeness_findings
            if p.status
            in {
                PeriodCompletenessStatus.COMPLETE,
                PeriodCompletenessStatus.ZERO_ACTIVITY,
            }
        )
        components["period_completeness_rate"] = (
            Decimal(ok_p) / Decimal(len(completeness_findings)) * Decimal(100)
        ).quantize(Decimal("0.01"))
    else:
        components["period_completeness_rate"] = None
        unassessed.append("period_completeness_rate")

    present = [v for v in components.values() if v is not None]
    overall = (
        (sum(present, Decimal(0)) / Decimal(len(present))).quantize(Decimal("0.01"))
        if present
        else None
    )
    has_crit = any(
        e.severity is ExceptionSeverity.CRITICAL
        and e.status not in {ExceptionStatus.RESOLVED, ExceptionStatus.WAIVED}
        for e in exceptions
    )
    return QualityScoreBreakdown(
        overall_score=overall,
        formula="equal_weight_mean(assessed_components_only)",
        component_scores=components,
        unassessed_checks=tuple(unassessed),
        has_critical_failures=has_crit,
    )


def determine_outcome_status(
    exceptions: Sequence[ReconciliationException],
    aggregate_results: Sequence[AggregateCheckResult],
    analytical_verifications: Sequence[AnalyticalVerificationResult],
) -> ReconciliationOutcomeStatus:
    active_excs = [
        e for e in exceptions if e.status not in {ExceptionStatus.RESOLVED, ExceptionStatus.WAIVED}
    ]
    if any(not a.passed for a in aggregate_results) or any(
        not v.passed for v in analytical_verifications
    ):
        return ReconciliationOutcomeStatus.NOT_RECONCILED
    if any(e.severity is ExceptionSeverity.CRITICAL for e in active_excs):
        return ReconciliationOutcomeStatus.NOT_RECONCILED
    if any(e.severity is ExceptionSeverity.ERROR for e in active_excs):
        return ReconciliationOutcomeStatus.REVIEW_REQUIRED
    if any(e.severity is ExceptionSeverity.WARNING for e in active_excs):
        return ReconciliationOutcomeStatus.RECONCILED_WITH_WARNINGS
    return ReconciliationOutcomeStatus.RECONCILED


def assess_release_eligibility(
    definition: ReconciliationDefinition,
    exceptions: Sequence[ReconciliationException],
    aggregate_results: Sequence[AggregateCheckResult],
    analytical_verifications: Sequence[AnalyticalVerificationResult],
    completeness_findings: Sequence[PeriodCompletenessFinding],
    policy: ReleasePolicyConfig,
) -> ReleaseEligibilityAssessment:
    """Assess downstream release eligibility; high quality scores NEVER override blockers."""
    blockers: list[str] = []
    warns: list[str] = []

    if policy.block_on_unapproved_config and definition.approval_status is not (
        ApprovalStatus.APPROVED
    ):
        blockers.append(
            f"Reconciliation definition approval_status is '{definition.approval_status.value}'."
        )

    active_excs = [
        e for e in exceptions if e.status not in {ExceptionStatus.RESOLVED, ExceptionStatus.WAIVED}
    ]
    if policy.block_on_critical and any(
        e.severity is ExceptionSeverity.CRITICAL for e in active_excs
    ):
        blockers.append("Unresolved CRITICAL reconciliation exception(s) present.")

    if policy.block_on_failed_checks:
        if any(not a.passed for a in aggregate_results):
            blockers.append("One or more aggregate control-total checks failed.")
        if any(not v.passed for v in analytical_verifications):
            blockers.append("One or more independent analytical verification checks failed.")

    if policy.financial_variance_block_threshold is not None:
        for ag in aggregate_results:
            if (
                not ag.passed
                and ag.absolute_variance is not None
                and abs(ag.absolute_variance) >= policy.financial_variance_block_threshold
            ):
                blockers.append(
                    f"Aggregate '{ag.name}' variance {ag.absolute_variance} >= block threshold "
                    f"{policy.financial_variance_block_threshold}."
                )

    for pf in completeness_findings:
        if policy.block_on_missing_source and pf.status in {
            PeriodCompletenessStatus.MISSING_SOURCE,
            PeriodCompletenessStatus.PROCESSING_FAILURE,
        }:
            blockers.append(f"Period '{pf.period_label}' status is {pf.status.value}.")
        elif policy.block_on_incomplete_period and pf.status in {
            PeriodCompletenessStatus.PARTIAL_PERIOD,
            PeriodCompletenessStatus.INCOMPLETE_SOURCE,
        }:
            blockers.append(f"Period '{pf.period_label}' incomplete ({pf.status.value}).")

    if any(e.severity is ExceptionSeverity.ERROR for e in active_excs) and not blockers:
        return ReleaseEligibilityAssessment(
            eligibility=ReleaseEligibility.REVIEW_REQUIRED,
            blocking_reasons=(),
            warning_reasons=("Unresolved ERROR-level exceptions require review.",),
            policy_fingerprint=policy.fingerprint(),
        )

    if any(e.severity is ExceptionSeverity.WARNING for e in active_excs):
        warns.append("WARNING-level exceptions or tolerance variances observed.")

    if blockers:
        return ReleaseEligibilityAssessment(
            eligibility=ReleaseEligibility.BLOCKED,
            blocking_reasons=tuple(dict.fromkeys(blockers)),
            warning_reasons=tuple(dict.fromkeys(warns)),
            policy_fingerprint=policy.fingerprint(),
        )
    if warns:
        return ReleaseEligibilityAssessment(
            eligibility=ReleaseEligibility.ELIGIBLE_WITH_WARNINGS,
            blocking_reasons=(),
            warning_reasons=tuple(dict.fromkeys(warns)),
            policy_fingerprint=policy.fingerprint(),
        )
    return ReleaseEligibilityAssessment(
        eligibility=ReleaseEligibility.ELIGIBLE,
        blocking_reasons=(),
        warning_reasons=(),
        policy_fingerprint=policy.fingerprint(),
    )


def summarize_severities(exceptions: Sequence[ReconciliationException]) -> dict[str, int]:
    counts = Counter(e.severity.value for e in exceptions)
    return {sev.value: counts.get(sev.value, 0) for sev in ExceptionSeverity}
