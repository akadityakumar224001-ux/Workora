"""Strict JSON configuration loader for Milestone E5 consolidation configs."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.schema.models import DEFAULT_NULL_TOKENS, InferredDataType
from workora_engine.services.data_processing.models import (
    ConsolidationConfig,
    FieldStandardisationConfig,
    OutputFormat,
    ProcessingMode,
    RoundingMode,
    RuleErrorMode,
    RuleOperation,
    TextCaseMode,
    TransformationRule,
    UnmappedColumnPolicy,
)


def _read_dict(path: Path) -> dict[str, Any]:
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported consolidation config extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "Consolidation configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse consolidation config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(parsed, dict):
        raise ProcessingError(
            "Consolidation config root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return parsed


def _parse_field_config(name: str, raw: dict[str, Any]) -> FieldStandardisationConfig:
    allowed = {
        "target_type",
        "required",
        "allow_null",
        "trim_text",
        "normalise_whitespace",
        "case_mode",
        "unicode_form",
        "input_date_formats",
        "output_date_format",
        "assume_timezone",
        "output_timezone",
        "decimal_separator",
        "thousands_separator",
        "rounding_mode",
        "decimal_places",
        "default_currency",
        "require_currency",
        "preserve_leading_zeros",
        "max_length",
        "null_tokens",
    }
    unknown = sorted(set(raw.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown field_config key(s) for '{name}': {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return FieldStandardisationConfig(
        field_name=name,
        target_type=InferredDataType(str(raw.get("target_type", "TEXT")).upper()),
        required=bool(raw.get("required", False)),
        allow_null=bool(raw.get("allow_null", True)),
        trim_text=bool(raw.get("trim_text", True)),
        normalise_whitespace=bool(raw.get("normalise_whitespace", False)),
        case_mode=TextCaseMode(str(raw.get("case_mode", "NONE")).upper()),
        unicode_form=str(raw.get("unicode_form", "NFKC")),
        input_date_formats=tuple(raw.get("input_date_formats", ())),
        output_date_format=str(raw.get("output_date_format", "%Y-%m-%d")),
        assume_timezone=raw.get("assume_timezone"),
        output_timezone=raw.get("output_timezone"),
        decimal_separator=str(raw.get("decimal_separator", ".")),
        thousands_separator=str(raw.get("thousands_separator", ",")),
        rounding_mode=RoundingMode(str(raw.get("rounding_mode", "NONE")).upper()),
        decimal_places=raw.get("decimal_places"),
        default_currency=raw.get("default_currency"),
        require_currency=bool(raw.get("require_currency", False)),
        preserve_leading_zeros=bool(raw.get("preserve_leading_zeros", True)),
        max_length=raw.get("max_length"),
        null_tokens=tuple(raw.get("null_tokens", DEFAULT_NULL_TOKENS)),
    )


def load_consolidation_config(path: Path) -> ConsolidationConfig:
    """Load and validate a ConsolidationConfig JSON file."""
    data = _read_dict(path)
    allowed = {
        "config_version",
        "pipeline_version",
        "mode",
        "canonical_column_order",
        "field_configs",
        "transformation_rules",
        "unmapped_policy",
        "include_lineage_columns",
        "include_source_filename_in_output",
        "max_rejection_rate_percent",
        "halt_on_rejection_threshold",
        "output_formats",
        "sanitize_formula_injection",
        "csv_chunk_size_rows",
        "excel_max_rows",
        "execution_timeout_seconds",
        "max_temp_storage_bytes",
        "expose_original_values_in_reports",
        "enforce_idempotency",
        "verify_source_hashes",
        "null_output_value",
    }
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown consolidation config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    col_order_raw = data.get("canonical_column_order")
    if not isinstance(col_order_raw, list) or not col_order_raw or not all(
        isinstance(c, str) and c.strip() for c in col_order_raw
    ):
        raise ProcessingError(
            "'canonical_column_order' must be a non-empty list of column names.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    raw_fields = data.get("field_configs", {})
    if not isinstance(raw_fields, dict):
        raise ProcessingError(
            "'field_configs' must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        field_configs = {
            name: _parse_field_config(name, cfg) for name, cfg in raw_fields.items()
        }
        rules = tuple(
            TransformationRule(
                rule_id=str(r["rule_id"]),
                input_field=str(r["input_field"]),
                output_field=str(r["output_field"]),
                operation=RuleOperation(str(r["operation"]).upper()),
                params=dict(r.get("params", {})),
                required=bool(r.get("required", False)),
                error_mode=RuleErrorMode(str(r.get("error_mode", "REJECT_RECORD")).upper()),
            )
            for r in data.get("transformation_rules", [])
        )
        max_rej = float(data.get("max_rejection_rate_percent", 5.0))
        if not math.isfinite(max_rej) or not (0.0 <= max_rej <= 100.0):
            raise ValueError("max_rejection_rate_percent out of range")
        formats = tuple(
            OutputFormat(str(f).upper()) for f in data.get("output_formats", ["CSV"])
        )
        mode = ProcessingMode(str(data.get("mode", "PERMISSIVE")).upper())
        unmapped_pol = UnmappedColumnPolicy(
            str(data.get("unmapped_policy", "RETAIN_SEPARATE")).upper()
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise ProcessingError(
            f"Invalid consolidation config value: {exc}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc

    return ConsolidationConfig(
        canonical_column_order=tuple(col_order_raw),
        field_configs=field_configs,
        config_version=str(data.get("config_version", "1.0.0")),
        pipeline_version=str(data.get("pipeline_version", "0.5.0")),
        mode=mode,
        transformation_rules=rules,
        unmapped_policy=unmapped_pol,
        include_lineage_columns=bool(data.get("include_lineage_columns", True)),
        include_source_filename_in_output=bool(
            data.get("include_source_filename_in_output", False)
        ),
        max_rejection_rate_percent=max_rej,
        halt_on_rejection_threshold=bool(data.get("halt_on_rejection_threshold", True)),
        output_formats=formats,
        sanitize_formula_injection=bool(data.get("sanitize_formula_injection", True)),
        csv_chunk_size_rows=int(data.get("csv_chunk_size_rows", 10_000)),
        excel_max_rows=int(data.get("excel_max_rows", 1_048_576)),
        execution_timeout_seconds=int(data.get("execution_timeout_seconds", 1800)),
        max_temp_storage_bytes=int(data.get("max_temp_storage_bytes", 1_073_741_824)),
        expose_original_values_in_reports=bool(
            data.get("expose_original_values_in_reports", False)
        ),
        enforce_idempotency=bool(data.get("enforce_idempotency", True)),
        verify_source_hashes=bool(data.get("verify_source_hashes", True)),
        null_output_value=str(data.get("null_output_value", "")),
    )
