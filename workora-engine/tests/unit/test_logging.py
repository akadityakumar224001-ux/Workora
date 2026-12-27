"""Unit tests for structured JSON logging and secret redaction."""

import io
import json
from decimal import Decimal
from pathlib import Path

import pytest

from workora_engine.core.logging import (
    REDACTED,
    LogContext,
    configure_logging,
    get_logger,
    redact_sensitive_data,
)


def test_redact_sensitive_data_nested_and_string_patterns() -> None:
    fake_cred = "demo-value-12345"
    payload = {
        "job_id": "job_1",
        "api_key": fake_cred,
        "nested": {"authorization": f"Bearer {fake_cred}", "notes": [f"token={fake_cred}"]},
        "tuple_vals": (f"Bearer {fake_cred}",),
    }
    redacted = redact_sensitive_data(payload)
    serialized = json.dumps(redacted)
    assert fake_cred not in serialized
    assert redacted["api_key"] == REDACTED
    assert redacted["nested"]["authorization"] == REDACTED
    assert redacted["nested"]["notes"] == [f"token={REDACTED}"]
    assert redacted["tuple_vals"] == [f"Bearer {REDACTED}"]


def test_redact_sensitive_data_truncates_deep_nesting() -> None:
    deep: dict[str, object] = {"leaf": "ok"}
    for _ in range(15):
        deep = {"child": deep}
    result = redact_sensitive_data(deep)
    assert "[TRUNCATED]" in json.dumps(result)


def test_configure_logging_emits_structured_json_without_duplicate_handlers() -> None:
    stream = io.StringIO()
    configure_logging(level="INFO", component="unit-test", stream=stream)
    logger = configure_logging(level="INFO", component="unit-test", stream=stream)
    assert len(logger.handlers) == 1

    ctx = LogContext(component="unit-test", job_id="job_abc", execution_id="exec_1", stage="init")
    sub = get_logger("tests.sample")
    sub.info(
        "Started stage with Bearer top-secret-xyz",
        extra=ctx.to_extra(amount=Decimal("10.50"), path=Path("a/b.csv")),
    )

    lines = stream.getvalue().strip().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["level"] == "INFO"
    assert event["job_id"] == "job_abc"
    assert event["execution_id"] == "exec_1"
    assert event["stage"] == "init"
    assert event["amount"] == "10.50"
    assert "top-secret-xyz" not in event["message"]
    assert REDACTED in event["message"]
    assert event["timestamp"].endswith("+00:00")


def test_invalid_log_level_rejected() -> None:
    with pytest.raises(ValueError, match="Unsupported log level"):
        configure_logging(level="VERBOSE")
