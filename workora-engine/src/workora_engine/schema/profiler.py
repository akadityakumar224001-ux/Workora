"""Streaming schema discovery and privacy-safe data profiling (Milestone E4)."""

from __future__ import annotations

import math
import re
import time
import tracemalloc
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Final

from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError
from workora_engine.core.models import FileId
from workora_engine.core.status import ExceptionSeverity
from workora_engine.ingestion.models import FileMetadata, IngestionOptions, IngestionResult
from workora_engine.ingestion.readers.csv_reader import iter_csv_chunks
from workora_engine.ingestion.readers.excel_reader import iter_excel_sheet_rows
from workora_engine.schema.fingerprint import compute_schema_fingerprint
from workora_engine.schema.models import (
    ColumnProfile,
    DatasetSchema,
    EvidenceLevel,
    InferredDataType,
    NormalisedColumn,
    NumericSummary,
    ProfilingConfig,
    ProfilingDepth,
    SchemaIssue,
    StatisticMode,
    ValueFrequency,
    generate_schema_id,
)
from workora_engine.schema.normalisation import normalise_headers
from workora_engine.schema.type_inference import (
    infer_column_type,
    is_null_token,
    parse_comparable_date,
    parse_currency_value,
    parse_numeric_decimal,
    parse_percentage_value,
)
from workora_engine.storage.local import LocalStorageBackend

_EMAIL_PATTERN: Final[re.Pattern[str]] = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_LONG_DIGITS_PATTERN: Final[re.Pattern[str]] = re.compile(r"\b\d[\d\s\-]{7,}\d\b")
_REDACTED_SAMPLE: Final[str] = "[REDACTED]"
_NUMERIC_TYPES: Final[frozenset[InferredDataType]] = frozenset(
    {
        InferredDataType.INTEGER,
        InferredDataType.DECIMAL,
        InferredDataType.CURRENCY,
        InferredDataType.PERCENTAGE,
    }
)


def _is_sensitive_column(normalised_name: str, patterns: tuple[str, ...]) -> bool:
    folded = normalised_name.casefold()
    tokens = set(folded.split("_"))
    for pat in patterns:
        p = pat.casefold()
        if p in tokens or (len(p) >= 4 and p in folded):
            return True
    return False


def _sanitize_sample_value(raw: str, *, redact_patterns: bool) -> str:
    if not redact_patterns:
        return raw
    if _EMAIL_PATTERN.search(raw) or _LONG_DIGITS_PATTERN.search(raw):
        return _REDACTED_SAMPLE
    return raw


class _ColumnAccumulator:
    """Bounded single-pass streaming accumulator for one column."""

    def __init__(self, col: NormalisedColumn, config: ProfilingConfig) -> None:
        self.col = col
        self._config = config
        self.total = 0
        self.non_null = 0
        self.nulls = 0
        self.sample_buffer: list[str] = []
        self._distinct_counts: Counter[str] = Counter()
        self.distinct_overflowed = False
        self.min_str: str | None = None
        self.max_str: str | None = None
        self.num_count = 0
        self.num_sum = Decimal(0)
        self.num_min: Decimal | None = None
        self.num_max: Decimal | None = None
        self._welford_mean = 0.0
        self._welford_m2 = 0.0

    def observe(self, raw: str) -> None:
        self.total += 1
        if is_null_token(raw, self._config.null_tokens):
            self.nulls += 1
            return

        self.non_null += 1
        stripped = raw.strip()
        if len(self.sample_buffer) < self._config.sample_row_limit:
            self.sample_buffer.append(stripped)

        if self.min_str is None or stripped < self.min_str:
            self.min_str = stripped
        if self.max_str is None or stripped > self.max_str:
            self.max_str = stripped

        if stripped in self._distinct_counts:
            self._distinct_counts[stripped] += 1
        elif len(self._distinct_counts) < self._config.max_distinct_tracked:
            self._distinct_counts[stripped] = 1
        else:
            self.distinct_overflowed = True

    def finalize(
        self,
        *,
        overall_mode: StatisticMode,
        source_reference: str,
    ) -> tuple[ColumnProfile, list[SchemaIssue]]:
        issues: list[SchemaIssue] = []
        type_result = infer_column_type(
            self.sample_buffer,
            normalised_name=self.col.normalised_name,
            null_tokens=self._config.null_tokens,
            min_evidence_rows=self._config.min_evidence_rows,
        )

        if type_result.inferred_type is InferredDataType.MIXED:
            issues.append(
                SchemaIssue(
                    error_code=ErrorCode.TYPE_INFERENCE_AMBIGUOUS,
                    component="schema.profiler",
                    source_reference=f"{source_reference}:{self.col.original_name}",
                    severity=ExceptionSeverity.WARNING,
                    message=(
                        f"Column '{self.col.original_name}' contains mixed data types "
                        "and needs review before transformation."
                    ),
                    technical_diagnostic="; ".join(type_result.ambiguity_indicators),
                    processing_impact="Column retained as MIXED; no automatic coercion applied.",
                )
            )
        elif (
            type_result.inferred_type is InferredDataType.DATE
            and type_result.evidence_level is EvidenceLevel.WEAK
            and type_result.ambiguity_indicators
        ):
            issues.append(
                SchemaIssue(
                    error_code=ErrorCode.TYPE_INFERENCE_AMBIGUOUS,
                    component="schema.profiler",
                    source_reference=f"{source_reference}:{self.col.original_name}",
                    severity=ExceptionSeverity.WARNING,
                    message=(
                        f"Column '{self.col.original_name}' contains ambiguous date formats "
                        "(day/month order cannot be determined safely)."
                    ),
                    technical_diagnostic="; ".join(type_result.ambiguity_indicators),
                    processing_impact="Date parsing requires explicit format confirmation.",
                )
            )

        # Compute numeric summary, date range, and invalid-pattern counts over bounded sample.
        numeric_summary: NumericSummary | None = None
        date_range: tuple[str, str] | None = None
        min_val: str | None = self.min_str
        max_val: str | None = self.max_str
        invalid_pattern_count = 0
        mixed_type_count = 0

        if type_result.inferred_type in _NUMERIC_TYPES:
            dec_values: list[Decimal] = []
            for item in self.sample_buffer:
                dec: Decimal | None
                if type_result.inferred_type is InferredDataType.CURRENCY:
                    parsed_cur = parse_currency_value(item)
                    dec = parsed_cur[0] if parsed_cur is not None else None
                elif type_result.inferred_type is InferredDataType.PERCENTAGE:
                    dec = parse_percentage_value(item)
                else:
                    dec = parse_numeric_decimal(item)
                if dec is None:
                    invalid_pattern_count += 1
                    continue
                dec_values.append(dec)
                fval = float(dec)
                self.num_count += 1
                self.num_sum += dec
                if self.num_min is None or dec < self.num_min:
                    self.num_min = dec
                if self.num_max is None or dec > self.num_max:
                    self.num_max = dec
                delta = fval - self._welford_mean
                self._welford_mean += delta / self.num_count
                delta2 = fval - self._welford_mean
                self._welford_m2 += delta * delta2

            if self.num_count > 0 and self.num_min is not None and self.num_max is not None:
                mean_dec = self.num_sum / Decimal(self.num_count)
                variance = self._welford_m2 / self.num_count if self.num_count > 0 else 0.0
                stddev = math.sqrt(max(variance, 0.0))
                numeric_summary = NumericSummary(
                    count=self.num_count,
                    minimum=str(self.num_min),
                    maximum=str(self.num_max),
                    total=str(self.num_sum),
                    mean=f"{mean_dec:.6f}".rstrip("0").rstrip(".") or "0",
                    stddev=f"{stddev:.6f}".rstrip("0").rstrip(".") or "0",
                )
                min_val = str(self.num_min)
                max_val = str(self.num_max)

        elif type_result.inferred_type in {InferredDataType.DATE, InferredDataType.DATETIME}:
            parsed_dates: list[date] = []
            for item in self.sample_buffer:
                dt = parse_comparable_date(item, type_result.detected_date_formats)
                if dt is None:
                    invalid_pattern_count += 1
                else:
                    parsed_dates.append(dt)
            if parsed_dates:
                d_min = min(parsed_dates).isoformat()
                d_max = max(parsed_dates).isoformat()
                date_range = (d_min, d_max)
                min_val = d_min
                max_val = d_max

        elif type_result.inferred_type is InferredDataType.MIXED and type_result.type_counts:
            dominant_count = max(type_result.type_counts.values())
            mixed_type_count = type_result.non_null_sample_size - dominant_count

        distinct_count = len(self._distinct_counts)
        distinct_approx = self.distinct_overflowed
        col_mode = (
            StatisticMode.APPROXIMATE
            if distinct_approx
            else overall_mode
        )
        duplicate_freq = (
            max(0, self.non_null - distinct_count) if not distinct_approx else 0
        )
        null_pct = (self.nulls / self.total * 100.0) if self.total > 0 else 0.0
        is_empty = self.non_null == 0
        is_constant = (not is_empty) and (not distinct_approx) and distinct_count == 1
        is_id_candidate = type_result.inferred_type is InferredDataType.IDENTIFIER
        is_pk_candidate = (
            (not is_empty)
            and self.total > 0
            and self.nulls == 0
            and (not distinct_approx)
            and distinct_count == self.non_null
            and overall_mode is StatisticMode.EXACT
            and type_result.inferred_type
            in {InferredDataType.IDENTIFIER, InferredDataType.INTEGER, InferredDataType.TEXT}
        )

        # Privacy-safe sample, common, and text min/max controls.
        sample_values: tuple[str, ...] = ()
        common_values: tuple[ValueFrequency, ...] = ()
        suppressed_reason: str | None = None
        is_sensitive_col = _is_sensitive_column(
            self.col.normalised_name, self._config.sensitive_column_patterns
        )
        if not self._config.expose_sample_values:
            suppressed_reason = "expose_sample_values_disabled"
        elif is_sensitive_col:
            suppressed_reason = "sensitive_column_name_policy"
        else:
            seen_samples: list[str] = []
            for val in self.sample_buffer:
                safe_val = _sanitize_sample_value(
                    val, redact_patterns=self._config.redact_sample_patterns
                )
                if safe_val not in seen_samples:
                    seen_samples.append(safe_val)
                if len(seen_samples) >= self._config.max_sample_values:
                    break
            sample_values = tuple(seen_samples)
            common_values = tuple(
                ValueFrequency(
                    value=_sanitize_sample_value(
                        val, redact_patterns=self._config.redact_sample_patterns
                    ),
                    count=count,
                )
                for val, count in self._distinct_counts.most_common(self._config.max_common_values)
            )

        # Never leak raw PII or sensitive text via min_value / max_value.
        is_numeric_or_date = type_result.inferred_type in (
            _NUMERIC_TYPES | {InferredDataType.DATE, InferredDataType.DATETIME}
        )
        if is_sensitive_col or (not is_numeric_or_date and suppressed_reason is not None):
            min_val = None
            max_val = None
        elif min_val is not None and max_val is not None and self._config.redact_sample_patterns:
            min_val = _sanitize_sample_value(min_val, redact_patterns=True)
            max_val = _sanitize_sample_value(max_val, redact_patterns=True)

        profile = ColumnProfile(
            position=self.col.position,
            original_name=self.col.original_name,
            normalised_name=self.col.normalised_name,
            inferred_type=type_result,
            statistic_mode=col_mode,
            total_records=self.total,
            non_null_records=self.non_null,
            null_records=self.nulls,
            null_percentage=null_pct,
            distinct_count=distinct_count,
            distinct_is_approximate=distinct_approx,
            duplicate_frequency=duplicate_freq,
            is_empty=is_empty,
            is_constant=is_constant,
            is_identifier_candidate=is_id_candidate,
            is_primary_key_candidate=is_pk_candidate,
            min_value=min_val,
            max_value=max_val,
            numeric_summary=numeric_summary,
            date_range=date_range,
            common_values=common_values,
            sample_values=sample_values,
            sample_values_suppressed_reason=suppressed_reason,
            invalid_pattern_count=invalid_pattern_count,
            mixed_type_count=mixed_type_count,
            collision_resolved=self.col.collision_resolved,
            was_blank_header=self.col.was_blank,
        )
        return profile, issues


def discover_schema_from_rows(
    rows: Iterable[Sequence[str]],
    *,
    source_filename: str,
    source_format: str,
    worksheet_name: str | None = None,
    source_file_id: FileId | None = None,
    config: ProfilingConfig | None = None,
    total_rows_known: int | None = None,
) -> DatasetSchema:
    """Discover schema, infer types, profile columns, and fingerprint a streaming row source."""
    cfg = config if config is not None else ProfilingConfig()
    start = time.monotonic()
    deadline = start + cfg.max_profiling_seconds
    source_ref = f"{source_filename}:{worksheet_name}" if worksheet_name else source_filename
    owns_trace = not tracemalloc.is_tracing()
    if owns_trace:
        tracemalloc.start()

    issues: list[SchemaIssue] = []
    try:
        iterator: Iterator[Sequence[str]] = iter(rows)
        try:
            header_row = list(next(iterator))
        except StopIteration as exc:
            raise DataError(
                f"Source '{source_ref}' yielded no header row for schema discovery.",
                code=ErrorCode.SCHEMA_EMPTY,
                customer_message="The dataset contains no header row or usable columns.",
            ) from exc

        if not header_row:
            raise DataError(
                f"Source '{source_ref}' has zero columns.",
                code=ErrorCode.SCHEMA_EMPTY,
                customer_message="The dataset contains zero columns.",
            )
        if len(header_row) > cfg.max_columns:
            raise ProcessingError(
                f"Column count {len(header_row)} exceeds max_columns={cfg.max_columns}.",
                code=ErrorCode.PROFILING_RESOURCE_LIMIT,
                customer_message="The dataset exceeds the maximum number of columns for profiling.",
            )

        norm_cols, dup_originals, collisions = normalise_headers(header_row)
        if dup_originals:
            issues.append(
                SchemaIssue(
                    error_code=ErrorCode.DUPLICATE_COLUMN,
                    component="schema.normalisation",
                    source_reference=source_ref,
                    severity=ExceptionSeverity.WARNING,
                    message=f"Duplicate column names detected: {', '.join(dup_originals)}.",
                    technical_diagnostic=f"duplicate_originals={list(dup_originals)}",
                    processing_impact="Renamed deterministically while preserving originals.",
                )
            )
        if collisions:
            issues.append(
                SchemaIssue(
                    error_code=ErrorCode.COLUMN_NORMALISATION_COLLISION,
                    component="schema.normalisation",
                    source_reference=source_ref,
                    severity=ExceptionSeverity.WARNING,
                    message=(
                        "Some column names collided after normalisation and received "
                        "unique suffixes."
                    ),
                    technical_diagnostic=f"collisions={list(collisions)}",
                    processing_impact="Suffixes applied deterministically; verify mapping.",
                )
            )

        accumulators = [_ColumnAccumulator(col, cfg) for col in norm_cols]
        rows_inspected = 0
        truncated_by_sample = False

        if cfg.depth is not ProfilingDepth.SCHEMA_ONLY:
            for row in iterator:
                if time.monotonic() > deadline:
                    raise ProcessingError(
                        f"Schema profiling exceeded timeout ({cfg.max_profiling_seconds}s).",
                        code=ErrorCode.PROFILING_RESOURCE_LIMIT,
                        customer_message="Schema profiling exceeded the configured time limit.",
                    )
                if cfg.depth is ProfilingDepth.SAMPLE and rows_inspected >= cfg.sample_row_limit:
                    truncated_by_sample = True
                    break
                rows_inspected += 1
                num_cols = len(accumulators)
                row_len = len(row)
                for idx in range(num_cols):
                    val = row[idx] if idx < row_len else ""
                    accumulators[idx].observe(val)

        if cfg.depth is ProfilingDepth.SCHEMA_ONLY:
            overall_mode = StatisticMode.SAMPLED
        elif truncated_by_sample:
            overall_mode = StatisticMode.SAMPLED
        else:
            overall_mode = StatisticMode.EXACT

        profiles: list[ColumnProfile] = []
        any_approx = False
        for acc in accumulators:
            profile, col_issues = acc.finalize(
                overall_mode=overall_mode,
                source_reference=source_ref,
            )
            profiles.append(profile)
            issues.extend(col_issues)
            if profile.distinct_is_approximate:
                any_approx = True

        final_mode = (
            StatisticMode.APPROXIMATE
            if any_approx and overall_mode is StatisticMode.EXACT
            else overall_mode
        )
        pk_candidates = tuple(p.normalised_name for p in profiles if p.is_primary_key_candidate)
        fp_ordered = compute_schema_fingerprint(
            profiles,
            schema_version=cfg.schema_version,
            order_sensitive=True,
        )
        fp_unordered = compute_schema_fingerprint(
            profiles,
            schema_version=cfg.schema_version,
            order_sensitive=False,
        )
    finally:
        peak_bytes: int | None = None
        if owns_trace:
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()

    duration_ms = int((time.monotonic() - start) * 1000)
    return DatasetSchema(
        schema_id=generate_schema_id(),
        source_file_id=source_file_id,
        source_filename=source_filename,
        source_format=source_format,
        worksheet_name=worksheet_name,
        schema_version=cfg.schema_version,
        fingerprint=fp_ordered,
        order_insensitive_fingerprint=fp_unordered,
        columns=tuple(profiles),
        duplicate_original_columns=dup_originals,
        normalisation_collisions=collisions,
        primary_key_candidates=pk_candidates,
        rows_inspected=rows_inspected,
        total_rows_known=total_rows_known,
        statistic_mode=final_mode,
        profiling_depth=cfg.depth,
        duration_ms=duration_ms,
        peak_memory_bytes=peak_bytes,
        issues=tuple(issues),
    )


def _iter_csv_rows(
    path: Path,
    *,
    encoding: str,
    delimiter: str,
    chunk_size: int = 5000,
    skip_empty_rows: bool = True,
) -> Iterator[list[str]]:
    for chunk in iter_csv_chunks(
        path,
        encoding=encoding,
        delimiter=delimiter,
        chunk_size=chunk_size,
        skip_empty_rows=skip_empty_rows,
    ):
        yield from chunk


def discover_schema_from_file(
    file_metadata: FileMetadata,
    *,
    storage: LocalStorageBackend,
    limits: LimitsConfig,
    profiling_config: ProfilingConfig | None = None,
    ingestion_options: IngestionOptions | None = None,
) -> tuple[DatasetSchema, ...]:
    """Discover schemas for one accepted FileMetadata entry reusing E3 streaming readers."""
    if file_metadata.storage_key is None:
        raise ProcessingError(
            "Cannot discover schema for a rejected file without storage_key.",
            code=ErrorCode.SCHEMA_DISCOVERY_FAILED,
            customer_message="Rejected files cannot be profiled.",
        )
    cfg = profiling_config if profiling_config is not None else ProfilingConfig()
    path = storage.resolve_internal_path(file_metadata.storage_key)

    if file_metadata.detected_format == "csv":
        if file_metadata.csv_metadata is None:
            raise ProcessingError(
                "Missing csv_metadata for CSV file.",
                code=ErrorCode.SCHEMA_DISCOVERY_FAILED,
                customer_message="File metadata is incomplete for schema discovery.",
            )
        rows = _iter_csv_rows(
            path,
            encoding=file_metadata.csv_metadata.encoding,
            delimiter=file_metadata.csv_metadata.delimiter,
            chunk_size=min(limits.csv_chunk_size_rows, 10_000),
        )
        return (
            discover_schema_from_rows(
                rows,
                source_filename=file_metadata.original_filename,
                source_format="csv",
                source_file_id=file_metadata.file_id,
                config=cfg,
                total_rows_known=file_metadata.csv_metadata.data_row_count,
            ),
        )

    if file_metadata.detected_format in {"xlsx", "xlsm"}:
        schemas: list[DatasetSchema] = []
        for ws in file_metadata.worksheets:
            if ws.is_empty:
                continue
            rows = iter_excel_sheet_rows(
                path,
                sheet_name=ws.name,
                limits=limits,
                options=ingestion_options,
            )
            total_data_rows = max(0, ws.row_count - 1)
            schemas.append(
                discover_schema_from_rows(
                    rows,
                    source_filename=file_metadata.original_filename,
                    source_format=file_metadata.detected_format,
                    worksheet_name=ws.name,
                    source_file_id=file_metadata.file_id,
                    config=cfg,
                    total_rows_known=total_data_rows,
                )
            )
        return tuple(schemas)

    raise ProcessingError(
        f"Unsupported format for schema discovery: {file_metadata.detected_format}",
        code=ErrorCode.SCHEMA_DISCOVERY_FAILED,
        customer_message="This file format is not supported for schema discovery.",
    )


def discover_schemas_from_ingestion(
    ingestion_result: IngestionResult,
    *,
    storage: LocalStorageBackend,
    limits: LimitsConfig,
    profiling_config: ProfilingConfig | None = None,
    ingestion_options: IngestionOptions | None = None,
) -> tuple[DatasetSchema, ...]:
    """Discover schemas across every accepted file in an E3 IngestionResult."""
    discovered: list[DatasetSchema] = []
    for file_meta in ingestion_result.accepted_files:
        discovered.extend(
            discover_schema_from_file(
                file_meta,
                storage=storage,
                limits=limits,
                profiling_config=profiling_config,
                ingestion_options=ingestion_options,
            )
        )
    return tuple(discovered)
