"""Strict JSON configuration loaders for E4 profiling and mapping policies."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.schema.mapping import validate_mapping_policy
from workora_engine.schema.models import (
    DEFAULT_NULL_TOKENS,
    DEFAULT_SENSITIVE_COLUMN_PATTERNS,
    CanonicalFieldSpec,
    InferredDataType,
    MappingPolicy,
    ProfilingConfig,
    ProfilingDepth,
)


def _read_json_dict(path: Path) -> dict[str, Any]:
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported schema configuration extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "Schema configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse schema configuration JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(parsed, dict):
        raise ProcessingError(
            "Schema configuration root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return parsed


def _require_bool(mapping: dict[str, Any], key: str, default: bool) -> bool:
    val = mapping.get(key, default)
    if not isinstance(val, bool):
        raise ProcessingError(
            f"Configuration key '{key}' must be a boolean.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return val


def _require_int(mapping: dict[str, Any], key: str, default: int, *, minimum: int) -> int:
    val = mapping.get(key, default)
    if not isinstance(val, int) or isinstance(val, bool) or val < minimum:
        raise ProcessingError(
            f"Configuration key '{key}' must be an integer >= {minimum}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return val


def _require_float(mapping: dict[str, Any], key: str, default: float) -> float:
    val = mapping.get(key, default)
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        raise ProcessingError(
            f"Configuration key '{key}' must be a number.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    num = float(val)
    if not math.isfinite(num) or not (0.0 <= num <= 1.0):
        raise ProcessingError(
            f"Configuration key '{key}' must be a finite number in [0.0, 1.0].",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return num


def _require_str_tuple(
    mapping: dict[str, Any], key: str, default: tuple[str, ...]
) -> tuple[str, ...]:
    if key not in mapping:
        return default
    raw = mapping[key]
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ProcessingError(
            f"Configuration key '{key}' must be a list of strings.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return tuple(raw)


def load_profiling_config(path: Path) -> ProfilingConfig:
    """Load and strictly validate a ProfilingConfig JSON file."""
    data = _read_json_dict(path)
    allowed = {
        "depth",
        "sample_row_limit",
        "max_distinct_tracked",
        "max_columns",
        "max_sample_values",
        "max_common_values",
        "expose_sample_values",
        "redact_sample_patterns",
        "min_evidence_rows",
        "max_profiling_seconds",
        "null_tokens",
        "schema_version",
        "sensitive_column_patterns",
    }
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown profiling configuration key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    raw_depth = data.get("depth", ProfilingDepth.SAMPLE.value)
    try:
        depth = ProfilingDepth(str(raw_depth).upper())
    except ValueError as exc:
        raise ProcessingError(
            f"Unsupported profiling depth: {raw_depth!r}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc

    return ProfilingConfig(
        depth=depth,
        sample_row_limit=_require_int(data, "sample_row_limit", 10_000, minimum=1),
        max_distinct_tracked=_require_int(data, "max_distinct_tracked", 50_000, minimum=1),
        max_columns=_require_int(data, "max_columns", 500, minimum=1),
        max_sample_values=_require_int(data, "max_sample_values", 5, minimum=0),
        max_common_values=_require_int(data, "max_common_values", 5, minimum=0),
        expose_sample_values=_require_bool(data, "expose_sample_values", False),
        redact_sample_patterns=_require_bool(data, "redact_sample_patterns", True),
        min_evidence_rows=_require_int(data, "min_evidence_rows", 5, minimum=1),
        max_profiling_seconds=_require_int(data, "max_profiling_seconds", 300, minimum=1),
        null_tokens=_require_str_tuple(data, "null_tokens", DEFAULT_NULL_TOKENS),
        schema_version=str(data.get("schema_version", "1.0.0")),
        sensitive_column_patterns=_require_str_tuple(
            data, "sensitive_column_patterns", DEFAULT_SENSITIVE_COLUMN_PATTERNS
        ),
    )


def load_mapping_policy(path: Path) -> MappingPolicy:
    """Load and strictly validate a MappingPolicy JSON file."""
    data = _read_json_dict(path)
    allowed = {
        "schema_version",
        "canonical_fields",
        "auto_approve_exact",
        "auto_approve_normalised",
        "auto_approve_configured_alias",
        "review_token_similarity_threshold",
        "min_semantic_similarity_threshold",
        "allow_auto_approve_with_type_mismatch",
        "manual_overrides",
    }
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown mapping policy key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    raw_fields = data.get("canonical_fields")
    if not isinstance(raw_fields, list) or not raw_fields:
        raise ProcessingError(
            "Mapping policy must define a non-empty 'canonical_fields' list.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    field_specs: list[CanonicalFieldSpec] = []
    for entry in raw_fields:
        if not isinstance(entry, dict):
            raise ProcessingError(
                "Each entry in 'canonical_fields' must be a JSON object.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        entry_unknown = sorted(
            set(entry.keys())
            - {"name", "expected_type", "required", "aliases", "forbidden_conflicts", "description"}
        )
        if entry_unknown:
            raise ProcessingError(
                f"Unknown canonical field key(s): {', '.join(entry_unknown)}",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ProcessingError(
                "Canonical field 'name' must be a non-empty string.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        raw_type = entry.get("expected_type")
        try:
            expected_type = InferredDataType(str(raw_type).upper())
        except ValueError as exc:
            raise ProcessingError(
                f"Invalid expected_type '{raw_type}' for field '{raw_name}'.",
                code=ErrorCode.CONFIGURATION_ERROR,
            ) from exc
        field_specs.append(
            CanonicalFieldSpec(
                name=raw_name.strip(),
                expected_type=expected_type,
                required=_require_bool(entry, "required", False),
                aliases=_require_str_tuple(entry, "aliases", ()),
                forbidden_conflicts=_require_str_tuple(entry, "forbidden_conflicts", ()),
                description=str(entry.get("description", "")),
            )
        )

    raw_overrides = data.get("manual_overrides", {})
    if not isinstance(raw_overrides, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw_overrides.items()
    ):
        raise ProcessingError(
            "'manual_overrides' must be a string-to-string mapping.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    policy = MappingPolicy(
        schema_version=str(data.get("schema_version", "1.0.0")),
        canonical_fields=tuple(field_specs),
        auto_approve_exact=_require_bool(data, "auto_approve_exact", True),
        auto_approve_normalised=_require_bool(data, "auto_approve_normalised", True),
        auto_approve_configured_alias=_require_bool(data, "auto_approve_configured_alias", True),
        review_token_similarity_threshold=_require_float(
            data, "review_token_similarity_threshold", 0.50
        ),
        min_semantic_similarity_threshold=_require_float(
            data, "min_semantic_similarity_threshold", 0.60
        ),
        allow_auto_approve_with_type_mismatch=_require_bool(
            data, "allow_auto_approve_with_type_mismatch", False
        ),
        manual_overrides=dict(raw_overrides),
    )
    validate_mapping_policy(policy)
    return policy
