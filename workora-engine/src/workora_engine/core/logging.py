"""Structured JSON logging with correlation context and secret redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, TextIO

REDACTED: Final[str] = "[REDACTED]"

_SENSITIVE_KEY_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(password|passwd|secret|token|api[_-]?key|authorization|credential|"
    r"private[_-]?key|access[_-]?key|session|cookie|dsn|connection[_-]?string|"
    r"ssn|card[_-]?number|cvv|iban|account[_-]?number|routing[_-]?number|"
    r"bank[_-]?account|auth[_-]?header|raw[_-]?record|customer[_-]?data|"
    r"invoice[_-]?content|email[_-]?body)",
    re.IGNORECASE,
)

_SENSITIVE_VALUE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"(Bearer\s+)[^\s,;\"']+", re.IGNORECASE),
    re.compile(
        r"((?:password|passwd|secret|token|api[_-]?key|access[_-]?key|secret[_-]?key)"
        r"\s*[:=]\s*)([^\s,;\"']+)",
        re.IGNORECASE,
    ),
)

# P14-002: High-confidence structured PII patterns redacted from free-text diagnostic logs.
# IBAN keeps uppercase prefix to avoid mangling lowercase hex digests / generated IDs.
_LOG_PII_VALUE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    re.compile(r"\b\d{2}[A-Za-z]{5}\d{4}[A-Za-z][1-9A-Za-z]Z[0-9A-Za-z]\b", re.IGNORECASE),
    re.compile(r"\b[A-Za-z]{5}\d{4}[A-Za-z]\b", re.IGNORECASE),
    re.compile(r"\b[A-Z]{2}\d{2}(?:[\s-]?[A-Z0-9]){11,30}\b"),
)

_MAX_REDACTION_DEPTH: Final[int] = 10
_CORRELATION_FIELDS: Final[tuple[str, ...]] = (
    "event_name",
    "job_id",
    "execution_id",
    "stage",
    "stage_id",
    "artifact_id",
    "component",
    "error_code",
    "retry_attempt",
    "duration_ms",
    "correlation_id",
)


def _redact_string(value: str) -> str:
    masked = value
    for pattern in _SENSITIVE_VALUE_PATTERNS:
        masked = pattern.sub(rf"\1{REDACTED}", masked)
    for pii_pattern in _LOG_PII_VALUE_PATTERNS:
        masked = pii_pattern.sub(REDACTED, masked)
    return masked


def redact_sensitive_data(value: Any, *, _depth: int = 0) -> Any:
    """Recursively redact sensitive dictionary keys and credential-like strings."""
    if _depth >= _MAX_REDACTION_DEPTH:
        return "[TRUNCATED]"
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, dict):
        sanitised: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if _SENSITIVE_KEY_PATTERN.search(key_str):
                sanitised[key_str] = REDACTED
            else:
                sanitised[key_str] = redact_sensitive_data(item, _depth=_depth + 1)
        return sanitised
    if isinstance(value, list):
        return [redact_sensitive_data(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return [redact_sensitive_data(item, _depth=_depth + 1) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class LogContext:
    """Correlation metadata attached to structured engine logs."""

    component: str = "workora-engine"
    job_id: str | None = None
    execution_id: str | None = None
    stage: str | None = None
    stage_id: str | None = None
    artifact_id: str | None = None
    event_name: str | None = None
    retry_attempt: int | None = None
    correlation_id: str | None = None

    def to_extra(self, **overrides: Any) -> dict[str, Any]:
        """Build a logging `extra` mapping with non-null context fields."""
        payload: dict[str, Any] = {"component": self.component}
        for key, value in (
            ("job_id", self.job_id),
            ("execution_id", self.execution_id),
            ("stage", self.stage),
            ("stage_id", self.stage_id),
            ("artifact_id", self.artifact_id),
            ("event_name", self.event_name),
            ("retry_attempt", self.retry_attempt),
            ("correlation_id", self.correlation_id),
        ):
            if value is not None:
                payload[key] = value
        for key, value in overrides.items():
            if value is not None:
                payload[key] = value
        return {"context": payload}


class JsonLogFormatter(logging.Formatter):
    """Render log records as single-line UTC JSON with secret redaction."""

    def __init__(self, default_component: str = "workora-engine") -> None:
        super().__init__()
        self._default_component = default_component

    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, tz=UTC).isoformat()
        event: dict[str, Any] = {
            "timestamp": timestamp,
            "level": record.levelname,
            "logger": record.name,
            "component": self._default_component,
            "message": _redact_string(record.getMessage()),
        }

        context = getattr(record, "context", None)
        if isinstance(context, dict):
            redacted_context = redact_sensitive_data(context)
            if isinstance(redacted_context, dict):
                event.update(redacted_context)

        for field_name in _CORRELATION_FIELDS:
            if field_name not in event:
                field_value = getattr(record, field_name, None)
                if field_value is not None:
                    event[field_name] = redact_sensitive_data(field_value)

        if record.exc_info:
            event["exception"] = _redact_string(self.formatException(record.exc_info))

        return json.dumps(event, sort_keys=True, separators=(",", ":"), default=str)


class _SafeStreamHandler(logging.StreamHandler[TextIO]):
    """Stream handler that prevents logging I/O failures from corrupting job execution."""

    def __init__(self, stream: TextIO) -> None:
        super().__init__(stream)
        self.dropped_records: int = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.stream.write(msg + self.terminator)
            self.flush()
        except Exception:
            self.dropped_records += 1


def configure_logging(
    *,
    level: str = "INFO",
    component: str = "workora-engine",
    stream: TextIO | None = None,
) -> logging.Logger:
    """Configure the `workora_engine` logger namespace without mutating root handlers."""
    normalized_level = level.upper()
    valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    if normalized_level not in valid_levels:
        raise ValueError(f"Unsupported log level: {level!r}")

    logger = logging.getLogger("workora_engine")
    logger.setLevel(normalized_level)
    logger.propagate = False

    handler = _SafeStreamHandler(stream if stream is not None else sys.stderr)
    handler.setLevel(normalized_level)
    handler.setFormatter(JsonLogFormatter(default_component=component))

    for existing in list(logger.handlers):
        logger.removeHandler(existing)
    logger.addHandler(handler)
    return logger


def get_logger(name: str) -> logging.Logger:
    """Return a namespaced logger under `workora_engine`."""
    if name == "workora_engine" or name.startswith("workora_engine."):
        return logging.getLogger(name)
    return logging.getLogger(f"workora_engine.{name}")
