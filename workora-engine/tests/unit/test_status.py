"""Unit tests for job lifecycle statuses and transition enforcement."""

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.status import (
    ALLOWED_JOB_TRANSITIONS,
    TERMINAL_JOB_STATUSES,
    ExceptionSeverity,
    JobStatus,
    QualityStatus,
    ServiceCode,
    can_transition,
    validate_transition,
)


def test_all_engine_statuses_have_transition_entries() -> None:
    assert set(ALLOWED_JOB_TRANSITIONS.keys()) == set(JobStatus)
    assert len(JobStatus) == 14


def test_terminal_statuses_have_no_outgoing_transitions() -> None:
    for status in TERMINAL_JOB_STATUSES:
        assert ALLOWED_JOB_TRANSITIONS[status] == frozenset()
        for target in JobStatus:
            assert can_transition(status, target) is False


def test_valid_happy_path_lifecycle() -> None:
    sequence = [
        JobStatus.CREATED,
        JobStatus.VALIDATING_INPUT,
        JobStatus.READY,
        JobStatus.QUEUED,
        JobStatus.RUNNING,
        JobStatus.COMPLETED,
    ]
    for current, nxt in zip(sequence, sequence[1:], strict=False):
        assert can_transition(current, nxt) is True
        validate_transition(current, nxt, job_id="job_1", execution_id="exec_1")


def test_partial_completion_cannot_silently_become_completed() -> None:
    assert can_transition(JobStatus.PARTIALLY_COMPLETED, JobStatus.COMPLETED) is False
    assert (
        can_transition(JobStatus.PARTIALLY_COMPLETED, JobStatus.COMPLETED_WITH_WARNINGS) is False
    )
    with pytest.raises(ProcessingError) as exc_info:
        validate_transition(JobStatus.PARTIALLY_COMPLETED, JobStatus.COMPLETED)
    assert exc_info.value.code is ErrorCode.INVALID_STATE_TRANSITION


def test_input_rejected_cannot_start_running() -> None:
    with pytest.raises(ProcessingError) as exc_info:
        validate_transition(JobStatus.INPUT_REJECTED, JobStatus.RUNNING)
    assert exc_info.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert exc_info.value.retryable is False


def test_domain_enums_match_approved_codes() -> None:
    assert {s.value for s in ServiceCode} == {
        "DATA_PROCESSING",
        "DOCUMENT_EXTRACTION",
        "REPORTING_BI",
    }
    assert {q.value for q in QualityStatus} == {
        "PASS",
        "PASS_WITH_WARNINGS",
        "REVIEW_REQUIRED",
        "FAIL",
    }
    assert {s.value for s in ExceptionSeverity} == {
        "INFO",
        "WARNING",
        "ERROR",
        "CRITICAL",
    }
