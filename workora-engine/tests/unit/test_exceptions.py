"""Unit tests for the centralised error taxonomy."""

import pytest

from workora_engine.core.exceptions import (
    ERROR_CODE_CATEGORY_MAP,
    PLATFORM_ERROR_CODE_MAP,
    RETRYABLE_ERROR_CODES,
    DataError,
    ErrorCategory,
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.logging import REDACTED


def test_every_error_code_is_mapped_to_category_and_platform_code() -> None:
    all_codes = set(ErrorCode)
    assert set(ERROR_CODE_CATEGORY_MAP.keys()) == all_codes
    assert set(PLATFORM_ERROR_CODE_MAP.keys()) == all_codes


def test_non_transient_categories_are_never_retryable() -> None:
    for code in RETRYABLE_ERROR_CODES:
        category = ERROR_CODE_CATEGORY_MAP[code]
        assert category in {ErrorCategory.INFRASTRUCTURE, ErrorCategory.PROCESSING}
        assert category not in {
            ErrorCategory.INPUT,
            ErrorCategory.DATA,
            ErrorCategory.SECURITY,
        }


def test_subclasses_reject_mismatched_error_codes() -> None:
    with pytest.raises(ValueError, match="belongs to category"):
        InputError("wrong code", code=ErrorCode.STORAGE_UNAVAILABLE)
    with pytest.raises(ValueError, match="belongs to category"):
        DataError("wrong code", code=ErrorCode.PATH_TRAVERSAL_DETECTED)


def test_retryable_flag_follows_central_policy() -> None:
    transient = InfrastructureError("temp storage down", code=ErrorCode.STORAGE_UNAVAILABLE)
    assert transient.retryable is True

    perm = InfrastructureError("chmod denied", code=ErrorCode.PERMISSION_DENIED)
    assert perm.retryable is False

    bad_input = InputError("bad csv", code=ErrorCode.INVALID_CSV_STRUCTURE)
    assert bad_input.retryable is False

    sec = SecurityError("traversal", code=ErrorCode.PATH_TRAVERSAL_DETECTED)
    assert sec.retryable is False

    timeout = ProcessingError("timed out", code=ErrorCode.TIMEOUT_ERROR)
    assert timeout.retryable is True


def test_safe_vs_diagnostic_serialization_hides_internal_info() -> None:
    sample_key = "sk-internal-test-value"
    err = SecurityError(
        f"Path /internal/secret/file failed with token={sample_key}",
        code=ErrorCode.INVALID_FILE_SIGNATURE,
        stage="file_validation",
        job_id="job_" + "a" * 32,
        execution_id="exec_" + "b" * 32,
        details={"internal_path": "/srv/workora/x", "api_key": sample_key},
    )

    safe = err.to_safe_dict()
    assert set(safe.keys()) == {
        "category",
        "code",
        "message",
        "retryable",
        "job_id",
        "execution_id",
    }
    assert "/internal/secret" not in safe["message"]
    assert sample_key not in str(safe)

    diag = err.to_diagnostic_dict()
    assert diag["platform_code"] == "FILE_SECURITY_ERROR"
    assert diag["details"]["api_key"] == REDACTED
    assert sample_key not in diag["message"]
    assert REDACTED in diag["message"]
