"""Strict JSON loader for Milestone E7 QualityAssessmentConfig."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.status import ExceptionSeverity
from workora_engine.exceptions.manager import PrioritisationConfig
from workora_engine.exceptions.models import (
    BusinessImpactLevel,
    ExceptionCategory,
    QualityDimension,
)
from workora_engine.services.data_processing.models import OutputFormat
from workora_engine.validation.models import (
    DEFAULT_DIMENSION_WEIGHTS,
    QualityAssessmentConfig,
    QualityRule,
    RuleType,
)
from workora_engine.validation.rules import validate_quality_rules


def _strict_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean.")
    return value


def _strict_pos_int(value: Any, name: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}.")
    return value


def load_quality_config(path: Path) -> QualityAssessmentConfig:
    """Load and validate a QualityAssessmentConfig JSON file."""
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported quality config extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "Quality configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse quality config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(data, dict):
        raise ProcessingError(
            "Quality config root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    allowed = {
        "config_version",
        "pipeline_version",
        "rules",
        "dimension_weights",
        "min_coverage_checks",
        "pass_score_threshold",
        "warning_score_threshold",
        "expose_actual_values",
        "max_exceptions_emitted",
        "mandatory_fields",
        "downstream_dependent_fields",
        "prioritisation",
        "output_formats",
        "sanitize_formula_injection",
        "excel_max_rows",
        "max_temp_storage_bytes",
        "execution_timeout_seconds",
    }
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown quality config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    try:
        rules: list[QualityRule] = []
        for raw_r in data.get("rules", []):
            rules.append(
                QualityRule(
                    rule_id=str(raw_r["rule_id"]),
                    name=str(raw_r.get("name", raw_r["rule_id"])),
                    description=str(raw_r.get("description", "")),
                    target_dataset=str(raw_r.get("target_dataset", "*")),
                    target_columns=tuple(raw_r.get("target_columns", ())),
                    rule_type=RuleType(str(raw_r["rule_type"]).upper()),
                    dimension=QualityDimension(str(raw_r["dimension"]).upper()),
                    severity=ExceptionSeverity(str(raw_r.get("severity", "ERROR")).upper()),
                    condition=dict(raw_r.get("condition", {})),
                    params=dict(raw_r.get("params", {})),
                    rule_version=str(raw_r.get("rule_version", "1.0.0")),
                    enabled=_strict_bool(raw_r.get("enabled", True), "rule.enabled"),
                    suggested_action=str(raw_r.get("suggested_action", "")),
                )
            )
        raw_weights = data.get("dimension_weights")
        if raw_weights is not None:
            weights = {QualityDimension(k.upper()): float(v) for k, v in raw_weights.items()}
            if any(not math.isfinite(w) or w < 0.0 for w in weights.values()):
                raise ValueError("dimension_weights must be finite and non-negative.")
        else:
            weights = dict(DEFAULT_DIMENSION_WEIGHTS)

        p_raw: dict[str, Any] = dict(data.get("prioritisation", {}))
        prio = PrioritisationConfig(
            business_impact_by_column={
                str(k): BusinessImpactLevel(str(v).upper())
                for k, v in dict(p_raw.get("business_impact_by_column", {})).items()
            },
            business_impact_by_category={
                ExceptionCategory(str(k).upper()): BusinessImpactLevel(str(v).upper())
                for k, v in dict(p_raw.get("business_impact_by_category", {})).items()
            },
            mandatory_field_bonus=int(p_raw.get("mandatory_field_bonus", 20)),
            downstream_dependency_bonus=int(p_raw.get("downstream_dependency_bonus", 15)),
        )
        formats = tuple(OutputFormat(str(f).upper()) for f in data.get("output_formats", ["CSV"]))
        if OutputFormat.PARQUET in formats:
            raise ProcessingError(
                "Parquet output requires optional 'pyarrow' or 'polars' dependency.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        pass_thr = float(data.get("pass_score_threshold", 95.0))
        warn_thr = float(data.get("warning_score_threshold", 80.0))
        if not (0.0 <= warn_thr <= pass_thr <= 100.0):
            raise ValueError("Score thresholds must satisfy 0 <= warning <= pass <= 100.")
        min_cov = _strict_pos_int(data.get("min_coverage_checks", 1), "min_coverage_checks")
        max_exc = _strict_pos_int(
            data.get("max_exceptions_emitted", 50_000), "max_exceptions_emitted"
        )
        expose_vals = _strict_bool(
            data.get("expose_actual_values", False), "expose_actual_values"
        )
        sanitize_formulas = _strict_bool(
            data.get("sanitize_formula_injection", True), "sanitize_formula_injection"
        )
        excel_rows = _strict_pos_int(
            data.get("excel_max_rows", 1_048_576), "excel_max_rows", minimum=2
        )
        max_tmp = _strict_pos_int(
            data.get("max_temp_storage_bytes", 1_073_741_824), "max_temp_storage_bytes"
        )
        timeout_s = _strict_pos_int(
            data.get("execution_timeout_seconds", 1800), "execution_timeout_seconds"
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise ProcessingError(
            f"Invalid quality config value: {exc}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc

    # Validate rule syntax (custom rules validated at execution time when registry is passed).
    validate_quality_rules(
        [r for r in rules if r.rule_type is not RuleType.CUSTOM_BUSINESS_RULE]
    )
    return QualityAssessmentConfig(
        rules=tuple(rules),
        dimension_weights=weights,
        min_coverage_checks=min_cov,
        pass_score_threshold=pass_thr,
        warning_score_threshold=warn_thr,
        expose_actual_values=expose_vals,
        max_exceptions_emitted=max_exc,
        mandatory_fields=frozenset(data.get("mandatory_fields", ())),
        downstream_dependent_fields=frozenset(data.get("downstream_dependent_fields", ())),
        prioritisation=prio,
        output_formats=formats,
        sanitize_formula_injection=sanitize_formulas,
        excel_max_rows=excel_rows,
        max_temp_storage_bytes=max_tmp,
        execution_timeout_seconds=timeout_s,
        pipeline_version=str(data.get("pipeline_version", "0.7.0")),
        config_version=str(data.get("config_version", "1.0.0")),
    )
