"""Validated engine, logging, retry, and resource-limit configuration."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.security import validate_identifier

_MAX_CONFIG_FILE_BYTES: Final[int] = 1_048_576  # 1 MiB
_ALLOWED_ENVIRONMENTS: Final[frozenset[str]] = frozenset({"local", "test", "staging", "production"})
_ALLOWED_LOG_LEVELS: Final[frozenset[str]] = frozenset(
    {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
)
_ALLOWED_LOG_FORMATS: Final[frozenset[str]] = frozenset({"json"})


def _reject_unknown_keys(
    mapping: dict[str, Any], allowed: frozenset[str], *, section: str
) -> None:
    unknown = sorted(set(mapping.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown configuration key(s) in {section}: {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"section": section, "unknown_keys": unknown},
        )


def _require_mapping(value: Any, *, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProcessingError(
            f"Configuration field '{name}' must be an object.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": name},
        )
    return value


def _require_str(mapping: dict[str, Any], key: str, *, section: str) -> str:
    if key not in mapping:
        raise ProcessingError(
            f"Missing required configuration key '{section}.{key}'.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": f"{section}.{key}"},
        )
    value = mapping[key]
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ProcessingError(
            f"Configuration key '{section}.{key}' must be a non-empty string without NUL bytes.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": f"{section}.{key}"},
        )
    return value.strip()


def _require_int(
    mapping: dict[str, Any],
    key: str,
    *,
    section: str,
    minimum: int,
    maximum: int | None = None,
) -> int:
    if key not in mapping:
        raise ProcessingError(
            f"Missing required configuration key '{section}.{key}'.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": f"{section}.{key}"},
        )
    value = mapping[key]
    if not isinstance(value, int) or isinstance(value, bool):
        raise ProcessingError(
            f"Configuration key '{section}.{key}' must be an integer.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": f"{section}.{key}"},
        )
    if value < minimum or (maximum is not None and value > maximum):
        raise ProcessingError(
            f"Configuration key '{section}.{key}' is out of allowed bounds.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": f"{section}.{key}", "minimum": minimum, "maximum": maximum},
        )
    return value


def _require_float(
    mapping: dict[str, Any],
    key: str,
    *,
    section: str,
    minimum: float,
    maximum: float | None = None,
) -> float:
    if key not in mapping:
        raise ProcessingError(
            f"Missing required configuration key '{section}.{key}'.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": f"{section}.{key}"},
        )
    value = mapping[key]
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ProcessingError(
            f"Configuration key '{section}.{key}' must be a number.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": f"{section}.{key}"},
        )
    as_float = float(value)
    if not math.isfinite(as_float):
        raise ProcessingError(
            f"Configuration key '{section}.{key}' must be finite.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": f"{section}.{key}"},
        )
    if as_float < minimum or (maximum is not None and as_float > maximum):
        raise ProcessingError(
            f"Configuration key '{section}.{key}' is out of allowed bounds.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"field": f"{section}.{key}", "minimum": minimum, "maximum": maximum},
        )
    return as_float


def _validate_workspace_dir(raw_path: str) -> str:
    if "\\" in raw_path:
        raise SecurityError(
            "workspace_dir must not contain backslashes.",
            code=ErrorCode.UNSAFE_CONFIGURATION,
        )
    if raw_path == "/":
        raise SecurityError(
            "workspace_dir must not be the filesystem root.",
            code=ErrorCode.UNSAFE_CONFIGURATION,
        )
    pure = PurePosixPath(raw_path)
    if ".." in pure.parts:
        raise SecurityError(
            "workspace_dir must not contain path traversal segments.",
            code=ErrorCode.UNSAFE_CONFIGURATION,
        )
    return raw_path


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """Validated structured-logging settings."""

    level: str
    format: str
    component: str

    def __post_init__(self) -> None:
        if self.level not in _ALLOWED_LOG_LEVELS:
            raise ProcessingError(
                f"Invalid log level: {self.level!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.format not in _ALLOWED_LOG_FORMATS:
            raise ProcessingError(
                f"Unsupported log format: {self.format!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        validate_identifier(self.component, label="logging.component")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LoggingConfig:
        _reject_unknown_keys(data, frozenset({"level", "format", "component"}), section="logging")
        return cls(
            level=_require_str(data, "level", section="logging").upper(),
            format=_require_str(data, "format", section="logging").lower(),
            component=_require_str(data, "component", section="logging"),
        )


@dataclass(frozen=True, slots=True)
class RetryConfig:
    """Validated bounded exponential-backoff retry policy."""

    max_retries: int
    base_delay_seconds: float
    max_delay_seconds: float
    jitter_ratio: float
    retry_window_seconds: float

    def __post_init__(self) -> None:
        if self.max_delay_seconds < self.base_delay_seconds:
            raise ProcessingError(
                "retry.max_delay_seconds must be >= retry.base_delay_seconds.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.retry_window_seconds < self.max_delay_seconds:
            raise ProcessingError(
                "retry.retry_window_seconds must be >= retry.max_delay_seconds.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RetryConfig:
        _reject_unknown_keys(
            data,
            frozenset(
                {
                    "max_retries",
                    "base_delay_seconds",
                    "max_delay_seconds",
                    "jitter_ratio",
                    "retry_window_seconds",
                }
            ),
            section="retry",
        )
        return cls(
            max_retries=_require_int(data, "max_retries", section="retry", minimum=0, maximum=10),
            base_delay_seconds=_require_float(
                data, "base_delay_seconds", section="retry", minimum=0.0, maximum=300.0
            ),
            max_delay_seconds=_require_float(
                data, "max_delay_seconds", section="retry", minimum=0.0, maximum=3600.0
            ),
            jitter_ratio=_require_float(
                data, "jitter_ratio", section="retry", minimum=0.0, maximum=1.0
            ),
            retry_window_seconds=_require_float(
                data, "retry_window_seconds", section="retry", minimum=0.0, maximum=86400.0
            ),
        )


@dataclass(frozen=True, slots=True)
class EngineConfig:
    """Validated engine runtime configuration."""

    config_version: str
    environment: str
    workspace_dir: str
    pipeline_version: str
    logging: LoggingConfig
    retry: RetryConfig

    def __post_init__(self) -> None:
        if self.environment not in _ALLOWED_ENVIRONMENTS:
            raise ProcessingError(
                f"Unsupported environment: {self.environment!r}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        _validate_workspace_dir(self.workspace_dir)

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dictionary for deterministic fingerprinting."""
        return {
            "config_version": self.config_version,
            "environment": self.environment,
            "workspace_dir": self.workspace_dir,
            "pipeline_version": self.pipeline_version,
            "logging": {
                "level": self.logging.level,
                "format": self.logging.format,
                "component": self.logging.component,
            },
            "retry": {
                "max_retries": self.retry.max_retries,
                "base_delay_seconds": self.retry.base_delay_seconds,
                "max_delay_seconds": self.retry.max_delay_seconds,
                "jitter_ratio": self.retry.jitter_ratio,
                "retry_window_seconds": self.retry.retry_window_seconds,
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EngineConfig:
        _reject_unknown_keys(
            data,
            frozenset(
                {
                    "config_version",
                    "environment",
                    "workspace_dir",
                    "pipeline_version",
                    "logging",
                    "retry",
                }
            ),
            section="engine",
        )
        return cls(
            config_version=_require_str(data, "config_version", section="engine"),
            environment=_require_str(data, "environment", section="engine").lower(),
            workspace_dir=_validate_workspace_dir(
                _require_str(data, "workspace_dir", section="engine")
            ),
            pipeline_version=_require_str(data, "pipeline_version", section="engine"),
            logging=LoggingConfig.from_dict(
                _require_mapping(data.get("logging"), name="engine.logging")
            ),
            retry=RetryConfig.from_dict(_require_mapping(data.get("retry"), name="engine.retry")),
        )


@dataclass(frozen=True, slots=True)
class LimitsConfig:
    """Validated file, archive, storage, and execution resource limits."""

    max_file_size_bytes: int
    max_total_input_bytes: int
    max_file_count: int
    max_archive_entries: int
    max_archive_decompressed_bytes: int
    max_archive_compression_ratio: float
    max_archive_nesting_depth: int
    max_temp_storage_bytes: int
    execution_timeout_seconds: int
    max_error_rate_percent: float
    csv_chunk_size_rows: int

    def __post_init__(self) -> None:
        if self.max_total_input_bytes < self.max_file_size_bytes:
            raise ProcessingError(
                "limits.max_total_input_bytes must be >= limits.max_file_size_bytes.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if self.max_temp_storage_bytes < self.max_total_input_bytes:
            raise ProcessingError(
                "limits.max_temp_storage_bytes must be >= limits.max_total_input_bytes.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dictionary for deterministic fingerprinting."""
        return {
            "max_file_size_bytes": self.max_file_size_bytes,
            "max_total_input_bytes": self.max_total_input_bytes,
            "max_file_count": self.max_file_count,
            "max_archive_entries": self.max_archive_entries,
            "max_archive_decompressed_bytes": self.max_archive_decompressed_bytes,
            "max_archive_compression_ratio": self.max_archive_compression_ratio,
            "max_archive_nesting_depth": self.max_archive_nesting_depth,
            "max_temp_storage_bytes": self.max_temp_storage_bytes,
            "execution_timeout_seconds": self.execution_timeout_seconds,
            "max_error_rate_percent": self.max_error_rate_percent,
            "csv_chunk_size_rows": self.csv_chunk_size_rows,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LimitsConfig:
        _reject_unknown_keys(
            data,
            frozenset(
                {
                    "max_file_size_bytes",
                    "max_total_input_bytes",
                    "max_file_count",
                    "max_archive_entries",
                    "max_archive_decompressed_bytes",
                    "max_archive_compression_ratio",
                    "max_archive_nesting_depth",
                    "max_temp_storage_bytes",
                    "execution_timeout_seconds",
                    "max_error_rate_percent",
                    "csv_chunk_size_rows",
                }
            ),
            section="limits",
        )
        return cls(
            max_file_size_bytes=_require_int(
                data, "max_file_size_bytes", section="limits", minimum=1
            ),
            max_total_input_bytes=_require_int(
                data, "max_total_input_bytes", section="limits", minimum=1
            ),
            max_file_count=_require_int(data, "max_file_count", section="limits", minimum=1),
            max_archive_entries=_require_int(
                data, "max_archive_entries", section="limits", minimum=1
            ),
            max_archive_decompressed_bytes=_require_int(
                data, "max_archive_decompressed_bytes", section="limits", minimum=1
            ),
            max_archive_compression_ratio=_require_float(
                data,
                "max_archive_compression_ratio",
                section="limits",
                minimum=1.0,
                maximum=1000.0,
            ),
            max_archive_nesting_depth=_require_int(
                data, "max_archive_nesting_depth", section="limits", minimum=0, maximum=10
            ),
            max_temp_storage_bytes=_require_int(
                data, "max_temp_storage_bytes", section="limits", minimum=1
            ),
            execution_timeout_seconds=_require_int(
                data, "execution_timeout_seconds", section="limits", minimum=1, maximum=86400
            ),
            max_error_rate_percent=_require_float(
                data, "max_error_rate_percent", section="limits", minimum=0.0, maximum=100.0
            ),
            csv_chunk_size_rows=_require_int(
                data, "csv_chunk_size_rows", section="limits", minimum=1
            ),
        )


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Combined validated engine and limits configuration."""

    engine: EngineConfig
    limits: LimitsConfig

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine.to_canonical_dict(),
            "limits": self.limits.to_canonical_dict(),
        }


def _load_json_object(path: Path) -> dict[str, Any]:
    suffix = path.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        raise ProcessingError(
            "YAML configuration requires the optional PyYAML dependency, which is not enabled "
            "in this foundation build. Use a .json configuration file instead.",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"suffix": suffix},
        )
    if suffix != ".json":
        raise ProcessingError(
            f"Unsupported configuration file extension: {suffix or '<none>'}",
            code=ErrorCode.CONFIGURATION_ERROR,
            details={"suffix": suffix},
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "Configuration file does not exist or is not a regular file.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    size = path.stat().st_size
    if size == 0:
        raise ProcessingError(
            "Configuration file is empty.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if size > _MAX_CONFIG_FILE_BYTES:
        raise ProcessingError(
            f"Configuration file exceeds {_MAX_CONFIG_FILE_BYTES} byte limit.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        raw_text = path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to read or parse JSON configuration: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc

    return _require_mapping(parsed, name="root")


def load_engine_config(path: Path) -> EngineConfig:
    """Load and strictly validate an engine JSON configuration file."""
    return EngineConfig.from_dict(_load_json_object(path))


def load_limits_config(path: Path) -> LimitsConfig:
    """Load and strictly validate a limits JSON configuration file."""
    return LimitsConfig.from_dict(_load_json_object(path))


def load_app_config(engine_path: Path, limits_path: Path) -> AppConfig:
    """Load and validate combined engine and limits configuration files."""
    return AppConfig(
        engine=load_engine_config(engine_path),
        limits=load_limits_config(limits_path),
    )
