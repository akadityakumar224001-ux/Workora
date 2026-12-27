"""Integration, concurrency, idempotency, persistence-failure & audit tests for DEX-7."""

from __future__ import annotations

import threading
from datetime import date
from decimal import Decimal

import pytest

from tests.unit.test_dex6_financial_and_rules import _make_record
from workora_engine.core.exceptions import ProcessingError, SecurityError
from workora_engine.exceptions.models import ExceptionStatus
from workora_engine.services.document_extraction import (
    AuthenticatedReviewer,
    CorrectionType,
    FieldReviewStatus,
    HumanReviewService,
    ReleaseEligibilityStatus,
    ReviewCase,
    ReviewCaseStatus,
    ReviewCompletionOutcome,
    ReviewDecisionKind,
    ReviewRole,
    ValidationOverallStatus,
    validate_invoice_record,
)


class _FailingOnceStore:
    def __init__(self, fail_on_call: int) -> None:
        self.calls = 0
        self.fail_on_call = fail_on_call
        self.saved: list[ReviewCase] = []

    def save_case(self, case: ReviewCase) -> None:
        self.calls += 1
        if self.calls == self.fail_on_call:
            raise OSError("Simulated disk failure")
        self.saved.append(case)


def test_full_correction_revalidation_second_review_and_release_gate() -> None:
    svc = HumanReviewService()
    sup = AuthenticatedReviewer("sup_1", ReviewRole.REVIEW_SUPERVISOR, "t1")
    rev = AuthenticatedReviewer("rev_1", ReviewRole.REVIEWER, "t1")
    sen = AuthenticatedReviewer("sen_1", ReviewRole.SENIOR_REVIEWER, "t1")
    other_tenant = AuthenticatedReviewer("sup_2", ReviewRole.REVIEW_SUPERVISOR, "t2")

    # Original extraction has wrong total (199 vs 120) -> CRITICAL mismatch!
    orig = _make_record(
        subtotal=Decimal("100.00"),
        tax=Decimal("20.00"),
        total=Decimal("199.00"),
        iban="GB29NWBK60161331926819",
    )
    rep = validate_invoice_record(orig, reference_today=date(2026, 3, 1))
    assert rep.final_status is ValidationOverallStatus.FAILED

    case = svc.create_case_from_validation(
        orig, rep, actor=sup, job_id="job_1", execution_id="ex_1"
    )
    # Duplicate active case prevention returns existing case!
    dup_case = svc.create_case_from_validation(orig, rep, actor=sup, job_id="job_1")
    assert dup_case.review_case_id == case.review_case_id

    # Cross-tenant access blocked on case & audit!
    with pytest.raises(SecurityError):
        svc.get_case(case.review_case_id, actor=other_tenant)
    assert len(svc.get_audit_history(actor=other_tenant)) == 0

    # Queue filter, assignment, priority change, open.
    q = svc.list_queue(actor=sup, unassigned_only=True)
    assert q.total_count == 1
    case = svc.assign_case(case.review_case_id, "rev_1", actor=sup, expected_version=case.version)
    case = svc.change_priority(
        case.review_case_id, 120, actor=sup, reason="VIP batch", expected_version=case.version
    )
    case = svc.open_case(case.review_case_id, actor=rev, expected_version=case.version)
    assert case.status is ReviewCaseStatus.IN_PROGRESS

    # Evidence inspection masks sensitive bank details!
    ev_bank = svc.inspect_field_evidence(case.review_case_id, "vendor_bank_details", actor=rev)
    assert "GB29NWBK60161331926819" not in str(ev_bank.to_public_dict())
    assert ev_bank.evidence_available is True

    # Normal approval blocked by unresolved CRITICAL exception!
    with pytest.raises(ProcessingError):
        svc.submit_decision(
            case.review_case_id,
            ReviewDecisionKind.APPROVE,
            actor=rev,
            reason="try approve",
            idempotency_key="dec_blk",
            expected_version=case.version,
        )

    # Confirm field + submit controlled correction (idempotent!).
    case = svc.review_field(
        case.review_case_id,
        "vendor_name",
        FieldReviewStatus.CONFIRMED,
        actor=rev,
        expected_version=case.version,
    )
    case, cor1 = svc.submit_correction(
        case.review_case_id,
        "total_amount",
        "120.00",
        correction_type=CorrectionType.VALUE_CORRECTION,
        actor=rev,
        reason="Verified against page 1 total.",
        idempotency_key="cor_tot_1",
        expected_version=case.version,
    )
    # Duplicate submission with same idempotency_key returns existing correction safely!
    case_idem, cor1_dup = svc.submit_correction(
        case.review_case_id,
        "total_amount",
        "120.00",
        correction_type=CorrectionType.VALUE_CORRECTION,
        actor=rev,
        reason="retry",
        idempotency_key="cor_tot_1",
        expected_version=999,
    )
    assert cor1_dup.correction_id == cor1.correction_id
    assert len(case_idem.corrections) == 1
    assert case.second_review_required is True

    # Approval blocked while revalidation pending!
    with pytest.raises(ProcessingError):
        svc.submit_decision(
            case.review_case_id,
            ReviewDecisionKind.APPROVE,
            actor=rev,
            reason="before reval",
            idempotency_key="dec_prereval",
            expected_version=case.version,
        )

    # Revalidate -> new DEX-6 run passes, prior run preserved, original DEX-5 untouched!
    case, new_rep = svc.run_revalidation(
        case.review_case_id, actor=rev, reference_today=date(2026, 3, 1)
    )
    assert new_rep.final_status is ValidationOverallStatus.PASS
    assert len(svc.get_validation_history(case.review_case_id, actor=sup)) == 2
    assert svc.get_original_record(case.review_case_id, actor=sup).financials.total_amount.value == Decimal("199.00")  # noqa: E501
    assert svc.get_derived_record(case.review_case_id, actor=sup).financials.total_amount.value == Decimal("120.00")  # noqa: E501

    # First reviewer approval routes to PENDING_SECOND_REVIEW (high-risk total edit!).
    case = svc.submit_decision(
        case.review_case_id,
        ReviewDecisionKind.APPROVE,
        actor=rev,
        reason="Total corrected & revalidated.",
        idempotency_key="dec_1",
        expected_version=case.version,
    )
    assert case.status is ReviewCaseStatus.PENDING_SECOND_REVIEW
    assert case.release_eligibility is ReleaseEligibilityStatus.NOT_ELIGIBLE

    # Self second-review blocked even for senior reviewer!
    sen_same = AuthenticatedReviewer("rev_1", ReviewRole.SENIOR_REVIEWER, "t1")
    with pytest.raises(SecurityError):
        svc.submit_decision(
            case.review_case_id,
            ReviewDecisionKind.APPROVE,
            actor=sen_same,
            reason="self approve",
            idempotency_key="dec_self",
            expected_version=case.version,
        )

    # Independent SENIOR_REVIEWER completes approval + supervisor closes case.
    case = svc.submit_decision(
        case.review_case_id,
        ReviewDecisionKind.APPROVE,
        actor=sen,
        reason="Verified correction and revalidation.",
        idempotency_key="dec_2",
        expected_version=case.version,
    )
    assert case.status is ReviewCaseStatus.APPROVED
    assert case.completion_outcome is ReviewCompletionOutcome.REVIEW_COMPLETED_APPROVED
    assert case.release_eligibility is ReleaseEligibilityStatus.ELIGIBLE_FOR_RELEASE_GATE

    case = svc.close_case(
        case.review_case_id, actor=sup, reason="Done", expected_version=case.version
    )
    assert case.status is ReviewCaseStatus.CLOSED

    # Complete, hash-chained audit trail with zero missing links!
    assert svc.audit_log.verify_integrity() is True
    events = svc.get_audit_history(actor=sup, case_id=case.review_case_id)
    assert len(events) >= 9


def test_exception_waiver_reopen_optimistic_concurrency_and_rollback() -> None:
    store = _FailingOnceStore(fail_on_call=3)
    svc = HumanReviewService(state_store=store)
    sup = AuthenticatedReviewer("sup_1", ReviewRole.REVIEW_SUPERVISOR, "t1")
    rev = AuthenticatedReviewer("rev_1", ReviewRole.REVIEWER, "t1")

    orig = _make_record(total=None)  # CRITICAL missing total_amount
    rep = validate_invoice_record(orig, reference_today=date(2026, 3, 1))
    case = svc.create_case_from_validation(orig, rep, actor=sup)  # save #1
    case = svc.assign_case(case.review_case_id, "rev_1", actor=sup, expected_version=case.version)  # save #2  # noqa: E501

    # Persistence failure on save #3 MUST roll back audit log cleanly!
    audit_before = len(svc.get_audit_history(actor=sup))
    with pytest.raises(ProcessingError):
        svc.open_case(case.review_case_id, actor=rev, expected_version=case.version)
    assert len(svc.get_audit_history(actor=sup)) == audit_before
    assert svc.audit_log.verify_integrity() is True

    # Retry succeeds!
    case = svc.open_case(case.review_case_id, actor=rev, expected_version=case.version)

    # CRITICAL waiver denied to REVIEWER, allowed to REVIEW_SUPERVISOR (triggers 2nd review).
    crit_eid = next(
        eid for eid, es in case.exception_states.items() if es.severity == "CRITICAL"
    )
    with pytest.raises(SecurityError):
        svc.transition_exception(
            case.review_case_id,
            crit_eid,
            ExceptionStatus.WAIVED,
            actor=rev,
            reason="unauthorized waiver",
            expected_version=case.version,
        )
    case = svc.transition_exception(
        case.review_case_id,
        crit_eid,
        ExceptionStatus.WAIVED,
        actor=sup,
        reason="Confirmed blanket credit memo outside batch.",
        expected_version=case.version,
    )
    assert case.exception_states[crit_eid].status is ExceptionStatus.WAIVED
    assert case.second_review_required is True

    # Reopen exception resets to OPEN (only authorised role!).
    with pytest.raises(SecurityError):
        svc.transition_exception(
            case.review_case_id,
            crit_eid,
            ExceptionStatus.OPEN,
            actor=rev,
            reason="nope",
            expected_version=case.version,
        )
    case = svc.transition_exception(
        case.review_case_id,
        crit_eid,
        ExceptionStatus.OPEN,
        actor=sup,
        reason="Need fresh verification.",
        expected_version=case.version,
    )
    assert case.exception_states[crit_eid].status is ExceptionStatus.OPEN
    assert len(case.exception_states[crit_eid].history) == 2

    # Concurrent stale-version updates: exactly 1 succeeds, 1 fails with ProcessingError!
    stale_v = case.version
    results: list[str] = []

    def _race(key: str) -> None:
        try:
            svc.review_field(
                case.review_case_id,
                "vendor_name",
                FieldReviewStatus.CONFIRMED,
                actor=rev,
                note=key,
                expected_version=stale_v,
            )
            results.append("ok")
        except ProcessingError:
            results.append("stale")

    t1 = threading.Thread(target=_race, args=("a",))
    t2 = threading.Thread(target=_race, args=("b",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert sorted(results) == ["ok", "stale"]
    assert svc.audit_log.verify_integrity() is True
