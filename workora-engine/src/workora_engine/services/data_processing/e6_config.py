"""Strict JSON config loaders and validators for Milestone E6."""

from __future__ import annotations

import json
import math
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.services.data_processing.dedup_models import (
    DEFAULT_LINEAGE_IGNORE_FIELDS,
    DeduplicationConfig,
    FxRatePolicy,
    NullPolicy,
    ReconciliationConfig,
    ReconciliationStrategy,
    RelationshipType,
    SurvivorshipCriterion,
    SurvivorshipRule,
    ToleranceMode,
)
from workora_engine.services.data_processing.models import OutputFormat


def _read_json(path: Path) -> dict[str, Any]:
    if path.suffix.lower() != ".json":
        raise ProcessingError(
            f"Unsupported E6 config extension: {path.suffix or '<none>'}.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not path.exists() or not path.is_file():
        raise ProcessingError(
            "E6 configuration file does not exist.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to read E6 config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(parsed, dict):
        raise ProcessingError(
            "E6 configuration root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return parsed


def _require_bool(raw: Any, key: str) -> bool:
    if not isinstance(raw, bool):
        raise ProcessingError(
            f"Configuration key '{key}' must be a boolean.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return raw


def _require_decimal(raw: Any, key: str) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ProcessingError(
            f"Configuration key '{key}' must be a valid decimal.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        val = Decimal(str(raw))
    except InvalidOperation as exc:
        raise ProcessingError(
            f"Configuration key '{key}' is not a valid decimal: {raw!r}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not val.is_finite():
        raise ProcessingError(
            f"Configuration key '{key}' must be finite.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    return val


def validate_deduplication_config(config: DeduplicationConfig) -> None:
    """Validate deduplication rules before execution (reject contradictory settings)."""
    if not config.rule_id.strip() or not config.rule_version.strip():
        raise ProcessingError(
            "rule_id and rule_version must not be empty.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not (0.0 <= config.fuzzy_similarity_threshold <= 1.0) or not math.isfinite(
        config.fuzzy_similarity_threshold
    ):
        raise ProcessingError(
            "fuzzy_similarity_threshold must be in [0.0, 1.0].",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.blocking_prefix_length <= 0 or config.max_candidate_group_size <= 1:
        raise ProcessingError(
            "blocking_prefix_length must be > 0 and max_candidate_group_size must be > 1.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.fuzzy_enabled and not config.fuzzy_fields:
        raise ProcessingError(
            "fuzzy_enabled=True requires at least one fuzzy_fields entry.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.allow_auto_exclude_exact and config.allow_auto_merge_exact:
        raise ProcessingError(
            "Cannot enable both allow_auto_exclude_exact and allow_auto_merge_exact.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if OutputFormat.PARQUET in config.output_formats:
        raise ProcessingError(
            "Parquet output requires optional 'pyarrow' or 'polars' dependency.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not config.output_formats:
        raise ProcessingError(
            "output_formats must not be empty.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if (
        (config.allow_auto_exclude_exact or config.allow_auto_merge_exact)
        and not config.exact_match_enabled
    ):
        raise ProcessingError(
            "Auto exclude/merge of exact duplicates requires exact_match_enabled=True.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.max_temp_storage_bytes <= 0 or config.execution_timeout_seconds <= 0:
        raise ProcessingError(
            "Resource limits must be positive.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )


def validate_reconciliation_config(config: ReconciliationConfig) -> None:
    """Validate reconciliation rules before execution."""
    if not config.rule_id.strip() or not config.rule_version.strip():
        raise ProcessingError(
            "rule_id and rule_version must not be empty.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not config.match_fields_a or not config.match_fields_b:
        raise ProcessingError(
            "match_fields_a and match_fields_b must not be empty.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if len(config.match_fields_a) != len(config.match_fields_b):
        raise ProcessingError(
            "match_fields_a and match_fields_b must have identical length.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if (
        config.strategy is ReconciliationStrategy.EXACT_SINGLE_FIELD
        and len(config.match_fields_a) != 1
    ):
        raise ProcessingError(
            "EXACT_SINGLE_FIELD requires exactly one matching field on each side.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if (
        config.relationship_type is RelationshipType.MANY_TO_MANY
        and not config.allow_many_to_many
    ):
        raise ProcessingError(
            "MANY_TO_MANY reconciliation requires allow_many_to_many=True explicitly.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if (config.amount_field_a is None) != (config.amount_field_b is None):
        raise ProcessingError(
            "Both amount_field_a and amount_field_b must be set together.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if (config.date_field_a is None) != (config.date_field_b is None):
        raise ProcessingError(
            "Both date_field_a and date_field_b must be set together.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not config.numeric_tolerance.is_finite() or config.numeric_tolerance < Decimal("0"):
        raise ProcessingError(
            "numeric_tolerance must be a finite non-negative Decimal.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.date_tolerance_days < 0:
        raise ProcessingError(
            "date_tolerance_days must be non-negative.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.partial_match_min_fields is not None and not (
        1 <= config.partial_match_min_fields <= len(config.match_fields_a)
    ):
        raise ProcessingError(
            "partial_match_min_fields must be between 1 and len(match_fields_a).",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.max_group_size <= 0:
        raise ProcessingError(
            "max_group_size must be positive.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if config.fx_policy is not None:
        if not config.fx_policy.target_currency.strip() or not config.fx_policy.rate_date.strip():
            raise ProcessingError(
                "fx_policy requires target_currency, rate_date, and source.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not config.fx_policy.source.strip():
            raise ProcessingError(
                "fx_policy.source must not be empty.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        for cur, rate in config.fx_policy.rates_to_target.items():
            if not cur.strip() or not rate.is_finite() or rate <= Decimal("0"):
                raise ProcessingError(
                    f"Invalid FX conversion rate for '{cur}'.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
    if OutputFormat.PARQUET in config.output_formats:
        raise ProcessingError(
            "Parquet output requires optional 'pyarrow' or 'polars' dependency.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    if not config.output_formats:
        raise ProcessingError(
            "output_formats must not be empty.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )


def load_deduplication_config(path: Path) -> DeduplicationConfig:
    """Load and strictly validate a DeduplicationConfig JSON file."""
    data = _read_json(path)
    allowed = {
        "rule_id",
        "rule_version",
        "pipeline_version",
        "exact_match_enabled",
        "exact_match_columns",
        "ignore_columns",
        "case_sensitive",
        "trim_whitespace",
        "collapse_whitespace",
        "null_policy",
        "numeric_fields",
        "date_fields",
        "identifier_fields",
        "business_key_fields",
        "conflict_check_fields",
        "legitimate_repeat_fields",
        "fuzzy_enabled",
        "fuzzy_fields",
        "blocking_fields",
        "blocking_prefix_length",
        "fuzzy_similarity_threshold",
        "max_candidate_group_size",
        "allow_auto_exclude_exact",
        "allow_auto_merge_exact",
        "survivorship",
        "output_formats",
        "sanitize_formula_injection",
        "max_temp_storage_bytes",
        "excel_max_rows",
        "execution_timeout_seconds",
        "enforce_idempotency",
    }
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown deduplication config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    surv_raw = data.get("survivorship", {})
    if not isinstance(surv_raw, dict):
        raise ProcessingError(
            "survivorship must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        survivorship = SurvivorshipRule(
            criteria=tuple(
                SurvivorshipCriterion(str(c).upper()) for c in surv_raw.get("criteria", ())
            ),
            source_priority_map={
                str(k): int(v) for k, v in dict(surv_raw.get("source_priority_map", {})).items()
            },
            timestamp_field=surv_raw.get("timestamp_field"),
            business_priority_field=surv_raw.get("business_priority_field"),
            business_priority_order=tuple(surv_raw.get("business_priority_order", ())),
            require_review_on_tie=_require_bool(
                surv_raw.get("require_review_on_tie", True), "survivorship.require_review_on_tie"
            ),
        )
        cfg = DeduplicationConfig(
            rule_id=str(data.get("rule_id", "dedup_default")),
            rule_version=str(data.get("rule_version", "1.0.0")),
            pipeline_version=str(data.get("pipeline_version", "0.6.0")),
            exact_match_enabled=_require_bool(
                data.get("exact_match_enabled", True), "exact_match_enabled"
            ),
            exact_match_columns=tuple(data.get("exact_match_columns", ())),
            ignore_columns=tuple(data.get("ignore_columns", DEFAULT_LINEAGE_IGNORE_FIELDS)),
            case_sensitive=_require_bool(data.get("case_sensitive", False), "case_sensitive"),
            trim_whitespace=_require_bool(data.get("trim_whitespace", True), "trim_whitespace"),
            collapse_whitespace=_require_bool(
                data.get("collapse_whitespace", False), "collapse_whitespace"
            ),
            null_policy=NullPolicy(str(data.get("null_policy", "EXCLUDE_FROM_MATCH")).upper()),
            numeric_fields=tuple(data.get("numeric_fields", ())),
            date_fields=tuple(data.get("date_fields", ())),
            identifier_fields=tuple(data.get("identifier_fields", ())),
            business_key_fields=tuple(data.get("business_key_fields", ())),
            conflict_check_fields=tuple(data.get("conflict_check_fields", ())),
            legitimate_repeat_fields=tuple(data.get("legitimate_repeat_fields", ())),
            fuzzy_enabled=_require_bool(data.get("fuzzy_enabled", False), "fuzzy_enabled"),
            fuzzy_fields=tuple(data.get("fuzzy_fields", ())),
            blocking_fields=tuple(data.get("blocking_fields", ())),
            blocking_prefix_length=int(data.get("blocking_prefix_length", 3)),
            fuzzy_similarity_threshold=float(data.get("fuzzy_similarity_threshold", 0.85)),
            max_candidate_group_size=int(data.get("max_candidate_group_size", 200)),
            allow_auto_exclude_exact=_require_bool(
                data.get("allow_auto_exclude_exact", False), "allow_auto_exclude_exact"
            ),
            allow_auto_merge_exact=_require_bool(
                data.get("allow_auto_merge_exact", False), "allow_auto_merge_exact"
            ),
            survivorship=survivorship,
            output_formats=tuple(
                OutputFormat(str(f).upper()) for f in data.get("output_formats", ["CSV"])
            ),
            sanitize_formula_injection=_require_bool(
                data.get("sanitize_formula_injection", True), "sanitize_formula_injection"
            ),
            max_temp_storage_bytes=int(data.get("max_temp_storage_bytes", 1_073_741_824)),
            excel_max_rows=int(data.get("excel_max_rows", 1_048_576)),
            execution_timeout_seconds=int(data.get("execution_timeout_seconds", 1800)),
            enforce_idempotency=_require_bool(
                data.get("enforce_idempotency", True), "enforce_idempotency"
            ),
        )
    except (ValueError, TypeError) as exc:
        raise ProcessingError(
            f"Invalid deduplication config value: {exc}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    validate_deduplication_config(cfg)
    return cfg


def load_reconciliation_config(path: Path) -> ReconciliationConfig:
    """Load and strictly validate a ReconciliationConfig JSON file."""
    data = _read_json(path)
    allowed = {
        "rule_id",
        "rule_version",
        "pipeline_version",
        "source_a_id",
        "source_b_id",
        "strategy",
        "relationship_type",
        "match_fields_a",
        "match_fields_b",
        "case_sensitive",
        "trim_whitespace",
        "collapse_whitespace",
        "normalise_keys",
        "null_policy",
        "identifier_fields",
        "amount_field_a",
        "amount_field_b",
        "currency_field_a",
        "currency_field_b",
        "default_currency_a",
        "default_currency_b",
        "fx_policy",
        "numeric_tolerance",
        "tolerance_mode",
        "date_field_a",
        "date_field_b",
        "date_tolerance_days",
        "partial_match_min_fields",
        "allow_many_to_many",
        "max_group_size",
        "output_formats",
        "sanitize_formula_injection",
        "max_temp_storage_bytes",
        "excel_max_rows",
        "execution_timeout_seconds",
        "enforce_idempotency",
    }
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown reconciliation config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    fx_policy: FxRatePolicy | None = None
    if data.get("fx_policy") is not None:
        fx_raw = data["fx_policy"]
        if not isinstance(fx_raw, dict):
            raise ProcessingError(
                "fx_policy must be a JSON object.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        rates_raw = fx_raw.get("rates_to_target", {})
        if not isinstance(rates_raw, dict):
            raise ProcessingError(
                "fx_policy.rates_to_target must be a JSON object.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        fx_policy = FxRatePolicy(
            target_currency=str(fx_raw.get("target_currency", "")),
            rate_date=str(fx_raw.get("rate_date", "")),
            source=str(fx_raw.get("source", "")),
            rates_to_target={
                str(k).upper(): _require_decimal(v, f"fx_policy.rates_to_target.{k}")
                for k, v in rates_raw.items()
            },
        )
    try:
        cfg = ReconciliationConfig(
            rule_id=str(data.get("rule_id", "recon_default")),
            rule_version=str(data.get("rule_version", "1.0.0")),
            pipeline_version=str(data.get("pipeline_version", "0.6.0")),
            source_a_id=str(data.get("source_a_id", "source_a")),
            source_b_id=str(data.get("source_b_id", "source_b")),
            strategy=ReconciliationStrategy(str(data.get("strategy", "COMPOSITE_KEY")).upper()),
            relationship_type=RelationshipType(
                str(data.get("relationship_type", "ONE_TO_ONE")).upper()
            ),
            match_fields_a=tuple(data.get("match_fields_a", ())),
            match_fields_b=tuple(data.get("match_fields_b", ())),
            case_sensitive=_require_bool(data.get("case_sensitive", False), "case_sensitive"),
            trim_whitespace=_require_bool(data.get("trim_whitespace", True), "trim_whitespace"),
            collapse_whitespace=_require_bool(
                data.get("collapse_whitespace", False), "collapse_whitespace"
            ),
            normalise_keys=_require_bool(data.get("normalise_keys", True), "normalise_keys"),
            null_policy=NullPolicy(str(data.get("null_policy", "EXCLUDE_FROM_MATCH")).upper()),
            identifier_fields=tuple(data.get("identifier_fields", ())),
            amount_field_a=data.get("amount_field_a"),
            amount_field_b=data.get("amount_field_b"),
            currency_field_a=data.get("currency_field_a"),
            currency_field_b=data.get("currency_field_b"),
            default_currency_a=data.get("default_currency_a"),
            default_currency_b=data.get("default_currency_b"),
            fx_policy=fx_policy,
            numeric_tolerance=_require_decimal(data.get("numeric_tolerance", "0.00"), "tolerance"),
            tolerance_mode=ToleranceMode(str(data.get("tolerance_mode", "ABSOLUTE")).upper()),
            date_field_a=data.get("date_field_a"),
            date_field_b=data.get("date_field_b"),
            date_tolerance_days=int(data.get("date_tolerance_days", 0)),
            partial_match_min_fields=data.get("partial_match_min_fields"),
            allow_many_to_many=_require_bool(
                data.get("allow_many_to_many", False), "allow_many_to_many"
            ),
            max_group_size=int(data.get("max_group_size", 200)),
            output_formats=tuple(
                OutputFormat(str(f).upper()) for f in data.get("output_formats", ["CSV"])
            ),
            sanitize_formula_injection=_require_bool(
                data.get("sanitize_formula_injection", True), "sanitize_formula_injection"
            ),
            max_temp_storage_bytes=int(data.get("max_temp_storage_bytes", 1_073_741_824)),
            excel_max_rows=int(data.get("excel_max_rows", 1_048_576)),
            execution_timeout_seconds=int(data.get("execution_timeout_seconds", 1800)),
            enforce_idempotency=_require_bool(
                data.get("enforce_idempotency", True), "enforce_idempotency"
            ),
        )
    except (ValueError, TypeError) as exc:
        raise ProcessingError(
            f"Invalid reconciliation config value: {exc}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    validate_reconciliation_config(cfg)
    return cfg
