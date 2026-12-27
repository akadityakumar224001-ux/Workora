"""Error classification and bounded exponential-backoff retry execution (Milestone E8 §7)."""

from __future__ import annotations

import hashlib
import random
import time
from collections.abc import Callable
from typing import TypeVar

from workora_engine.core.config import RetryConfig
from workora_engine.core.exceptions import (
    DataError,
    ErrorCategory,
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
    SecurityError,
    WorkoraError,
)
from workora_engine.processing.models import ErrorClassification, RetryAttemptRecord, StageId

T = TypeVar("T")

_CONFIG_CODES = frozenset(
    {ErrorCode.CONFIGURATION_ERROR, ErrorCode.INVALID_QUALITY_RULE, ErrorCode.UNSAFE_CONFIGURATION}
)
_RESOURCE_CODES = frozenset(
    {
        ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        ErrorCode.PROFILING_RESOURCE_LIMIT,
        ErrorCode.DISK_FULL,
        ErrorCode.FILE_TOO_LARGE,
        ErrorCode.FILE_LIMIT_EXCEEDED,
    }
)
_OUTPUT_CODES = frozenset({ErrorCode.OUTPUT_VALIDATION_ERROR})
_QUALITY_CODES = frozenset(
    {
        ErrorCode.QUALITY_THRESHOLD_EXCEEDED,
        ErrorCode.REFERENTIAL_INTEGRITY_FAILURE,
        ErrorCode.CONFLICTING_RECORDS,
        ErrorCode.RECONCILIATION_MISMATCH,
        ErrorCode.CURRENCY_MISMATCH,
    }
)


def classify_error(exc: BaseException) -> tuple[ErrorClassification, ErrorCode, bool]:
    """Classify an exception into E8 failure taxonomy and retry eligibility."""
    if isinstance(exc, WorkoraError):
        code = exc.code
        retryable = exc.retryable
        if code in _CONFIG_CODES:
            return ErrorClassification.CONFIGURATION, code, False
        if code in _RESOURCE_CODES:
            return ErrorClassification.RESOURCE_LIMIT, code, False
        if code in _OUTPUT_CODES:
            return ErrorClassification.OUTPUT_DELIVERY, code, False
        if code in _QUALITY_CODES:
            return ErrorClassification.DATA_QUALITY, code, False
        if isinstance(exc, SecurityError) or exc.category is ErrorCategory.SECURITY:
            return ErrorClassification.SECURITY, code, False
        if isinstance(exc, InputError) or exc.category is ErrorCategory.INPUT:
            return ErrorClassification.PERMANENT_VALIDATION, code, False
        if isinstance(exc, DataError) or exc.category is ErrorCategory.DATA:
            return ErrorClassification.PERMANENT_VALIDATION, code, False
        if isinstance(exc, InfrastructureError) or exc.category is ErrorCategory.INFRASTRUCTURE:
            cls = (
                ErrorClassification.TRANSIENT_INFRASTRUCTURE
                if retryable
                else ErrorClassification.OUTPUT_DELIVERY
            )
            return cls, code, retryable
        return ErrorClassification.PROCESSING, code, retryable

    # Unexpected non-Workora errors are non-retryable processing failures.
    return ErrorClassification.PROCESSING, ErrorCode.UNEXPECTED_ERROR, False


def compute_backoff_delay(
    attempt: int,
    retry_cfg: RetryConfig,
    *,
    rng_seed: int | None = None,
) -> float:
    """Compute bounded exponential backoff with symmetric jitter."""
    exponent = max(0, attempt - 1)
    raw_delay = float(
        min(retry_cfg.base_delay_seconds * (2**exponent), retry_cfg.max_delay_seconds)
    )
    if retry_cfg.jitter_ratio <= 0.0 or raw_delay <= 0.0:
        return raw_delay
    if rng_seed is not None:
        digest = hashlib.sha256(f"{rng_seed}:{attempt}".encode()).digest()
        unit = (int.from_bytes(digest[:8], "big") / float(2**64 - 1)) * 2.0 - 1.0
        jitter = unit * retry_cfg.jitter_ratio
    else:
        jitter = random.SystemRandom().uniform(-retry_cfg.jitter_ratio, retry_cfg.jitter_ratio)
    return float(max(0.0, min(retry_cfg.max_delay_seconds, raw_delay * (1.0 + jitter))))


def execute_with_retry(
    stage_id: StageId,
    fn: Callable[[], T],
    *,
    stage_retryable: bool,
    retry_cfg: RetryConfig,
    max_attempts_cap: int,
    deadline_monotonic: float,
    cancellation_check: Callable[[], bool] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    rng_seed: int | None = None,
    on_retry_pending: Callable[[RetryAttemptRecord], None] | None = None,
) -> tuple[T, int, tuple[RetryAttemptRecord, ...]]:
    """Execute a stage callable with selective bounded retries and full attempt history."""
    effective_max_retries = min(retry_cfg.max_retries, max_attempts_cap) if stage_retryable else 0
    retry_window_end = time.monotonic() + retry_cfg.retry_window_seconds
    history: list[RetryAttemptRecord] = []
    attempt = 0

    while True:
        if cancellation_check is not None and cancellation_check():
            raise InfrastructureError(
                f"Execution cancelled before stage '{stage_id.value}' attempt {attempt + 1}.",
                code=ErrorCode.PROCESS_INTERRUPTED,
                stage=stage_id.value,
            )
        if time.monotonic() > deadline_monotonic:
            raise ProcessingError(
                f"Execution deadline exceeded before stage '{stage_id.value}'.",
                code=ErrorCode.TIMEOUT_ERROR,
                stage=stage_id.value,
            )

        attempt += 1
        try:
            return fn(), attempt, tuple(history)
        except Exception as exc:
            classification, code, is_retryable = classify_error(exc)
            now = time.monotonic()
            can_retry = (
                stage_retryable
                and is_retryable
                and attempt <= effective_max_retries
                and now < retry_window_end
                and now < deadline_monotonic
            )
            delay = (
                compute_backoff_delay(attempt, retry_cfg, rng_seed=rng_seed)
                if can_retry
                else 0.0
            )
            if can_retry and now + delay > min(retry_window_end, deadline_monotonic):
                can_retry = False
                delay = 0.0

            reason = (
                f"Retrying {classification.value} ({code.value}) after {delay:.3f}s."
                if can_retry
                else f"Not retrying {classification.value} ({code.value}); "
                f"attempt={attempt}, max_retries={effective_max_retries}."
            )
            record = RetryAttemptRecord(
                attempt_number=attempt,
                error_code=code.value,
                classification=classification,
                retryable=is_retryable,
                backoff_seconds=delay,
                reason=reason,
            )
            history.append(record)
            if not can_retry:
                setattr(exc, "_workora_retry_history", tuple(history))
                setattr(exc, "_workora_attempt_count", attempt)
                raise

            if on_retry_pending is not None:
                on_retry_pending(record)
            if delay > 0.0:
                sleep_fn(delay)
