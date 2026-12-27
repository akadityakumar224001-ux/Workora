"""Unit tests for strict JSON configuration validation."""

import json
from pathlib import Path
from typing import Any

import pytest

from workora_engine.core.config import (
    load_app_config,
    load_engine_config,
    load_limits_config,
)
from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _write_json(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _valid_engine_dict() -> dict[str, Any]:
    return {
        "config_version": "1.0.0",
        "environment": "local",
        "workspace_dir": "./workspace",
        "pipeline_version": "0.1.0",
        "logging": {"level": "INFO", "format": "json", "component": "workora-engine"},
        "retry": {
            "max_retries": 3,
            "base_delay_seconds": 1.0,
            "max_delay_seconds": 10.0,
            "jitter_ratio": 0.2,
            "retry_window_seconds": 60.0,
        },
    }


def _valid_limits_dict() -> dict[str, Any]:
    return {
        "max_file_size_bytes": 1024,
        "max_total_input_bytes": 4096,
        "max_file_count": 5,
        "max_archive_entries": 20,
        "max_archive_decompressed_bytes": 4096,
        "max_archive_compression_ratio": 10.0,
        "max_archive_nesting_depth": 1,
        "max_temp_storage_bytes": 8192,
        "execution_timeout_seconds": 60,
        "max_error_rate_percent": 5.0,
        "csv_chunk_size_rows": 100,
    }


def test_default_repo_configs_are_valid() -> None:
    app_config = load_app_config(
        _PROJECT_ROOT / "config" / "engine.json",
        _PROJECT_ROOT / "config" / "limits.json",
    )
    assert app_config.engine.environment == "local"
    assert app_config.limits.max_file_count == 50


def test_unknown_and_missing_keys_fail_fast(tmp_path: Path) -> None:
    extra = _valid_engine_dict()
    extra["unexpected_flag"] = True
    with pytest.raises(ProcessingError) as exc_info:
        load_engine_config(_write_json(tmp_path / "extra.json", extra))
    assert exc_info.value.code is ErrorCode.CONFIGURATION_ERROR

    missing = _valid_engine_dict()
    del missing["pipeline_version"]
    with pytest.raises(ProcessingError):
        load_engine_config(_write_json(tmp_path / "missing.json", missing))


def test_boolean_and_bound_violations_are_rejected(tmp_path: Path) -> None:
    bool_int = _valid_limits_dict()
    bool_int["max_file_count"] = True
    with pytest.raises(ProcessingError):
        load_limits_config(_write_json(tmp_path / "bool.json", bool_int))

    inverted = _valid_limits_dict()
    inverted["max_total_input_bytes"] = 512
    with pytest.raises(ProcessingError):
        load_limits_config(_write_json(tmp_path / "inv.json", inverted))

    bad_retry = _valid_engine_dict()
    bad_retry["retry"]["max_delay_seconds"] = 0.5
    with pytest.raises(ProcessingError):
        load_engine_config(_write_json(tmp_path / "retry.json", bad_retry))


def test_unsafe_workspace_dir_raises_security_error(tmp_path: Path) -> None:
    for unsafe_dir in ("../outside", "/", "dir\\sub"):
        payload = _valid_engine_dict()
        payload["workspace_dir"] = unsafe_dir
        with pytest.raises(SecurityError) as exc_info:
            load_engine_config(_write_json(tmp_path / "unsafe.json", payload))
        assert exc_info.value.code is ErrorCode.UNSAFE_CONFIGURATION


def test_yaml_empty_missing_and_invalid_json_files(tmp_path: Path) -> None:
    yaml_file = tmp_path / "engine.yaml"
    yaml_file.write_text("config_version: '1.0.0'\n", encoding="utf-8")
    with pytest.raises(ProcessingError, match="PyYAML"):
        load_engine_config(yaml_file)

    empty_file = tmp_path / "empty.json"
    empty_file.write_text("", encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_engine_config(empty_file)

    with pytest.raises(ProcessingError):
        load_engine_config(tmp_path / "does_not_exist.json")

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ProcessingError):
        load_engine_config(bad_json)
