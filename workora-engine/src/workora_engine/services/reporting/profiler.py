"""Streaming dataset & column profiler for RBI-2.

Reuses E4 `normalise_headers`, `infer_column_type`, `compute_schema_fingerprint`,
`is_null_token`, `column_name_hints_identifier`, `parse_numeric_decimal`,
`parse_currency_value`, `parse_percentage_value`, and `parse_comparable_date`.
Tags every metric explicitly as FULL_SCAN, SAMPLE_BASED, ESTIMATED, or NOT_ASSESSED.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
import tracemalloc
from collections import Counter
from collections.abc import Iterator
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError
from workora_engine.core.models import utc_now
from workora_engine.core.status import ExceptionSeverity
from workora_engine.schema.fingerprint import compute_schema_fingerprint
from workora_engine.schema.models import (
    ColumnProfile,
    DatasetSchema,
    EvidenceLevel,
    InferredDataType,
    NormalisedColumn,
    NumericSummary,
    ProfilingDepth,
    ValueFrequency,
    generate_schema_id,
)
from workora_engine.schema.normalisation import normalise_headers
from workora_engine.schema.type_inference import (
    column_name_hints_identifier,
    infer_column_type,
    is_null_token,
    parse_comparable_date,
    parse_currency_value,
    parse_numeric_decimal,
    parse_percentage_value,
)
from workora_engine.services.reporting.models import (
    ReportingSourceRecord,
    SourceRecordChunk,
)
from workora_engine.services.reporting.profiling_models import (
    BooleanColumnProfile,
    CategoricalColumnProfile,
    ColumnProfilingDepth,
    ColumnProfilingReport,
    DatasetProfilingReport,
    DateColumnProfile,
    DistinctCountStrategy,
    MeasurementBasis,
    NumericDistributionProfile,
    OutlierMethod,
    ProfileId,
    ProfilingMode,
    QualityDimensionObservation,
    RbiProfilingConfig,
    SamplingStrategy,
    TypeInferenceEvidence,
    ValueFrequencyEntry,
    measurement_to_e4_mode,
)

_EMAIL_RE: Final[re.Pattern[str]] = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_LONG_DIGITS_RE: Final[re.Pattern[str]] = re.compile(r"\b\d[\d\s\-]{7,}\d\b")
_SLASH_DATE_RE: Final[re.Pattern[str]] = re.compile(
    r"^([0-9]{1,2})([/\-.])([0-9]{1,2})\2([0-9]{4})$"
)
_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_ISO_DT_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}"
)
_BOOL_TRUE: Final[frozenset[str]] = frozenset({"true", "yes", "y"})
_BOOL_FALSE: Final[frozenset[str]] = frozenset({"false", "no", "n"})
_REDACTED: Final[str] = "[REDACTED]"
_NUMERIC_TYPES: Final[frozenset[InferredDataType]] = frozenset(
    {
        InferredDataType.INTEGER,
        InferredDataType.DECIMAL,
        InferredDataType.CURRENCY,
        InferredDataType.PERCENTAGE,
    }
)
_MAX_INFERENCE_SAMPLE: Final[int] = 10_000


def _is_sensitive_column(norm_name: str, patterns: tuple[str, ...]) -> bool:
    folded = norm_name.casefold()
    tokens = set(folded.split("_"))
    for pat in patterns:
        p = pat.casefold()
        if p in tokens or (len(p) >= 4 and p in folded):
            return True
    return False


def _sanitize_sample(raw: str, *, sensitive: bool, redact: bool) -> str:
    if sensitive and redact:
        return _REDACTED
    if redact and (_EMAIL_RE.search(raw) or _LONG_DIGITS_RE.search(raw)):
        return _REDACTED
    return raw


def _parse_any_decimal(raw: str, inferred: InferredDataType) -> Decimal | None:
    if inferred is InferredDataType.CURRENCY:
        cur = parse_currency_value(raw)
        return cur[0] if cur is not None else parse_numeric_decimal(raw)
    if inferred is InferredDataType.PERCENTAGE:
        pct = parse_percentage_value(raw)
        return pct if pct is not None else parse_numeric_decimal(raw)
    return parse_numeric_decimal(raw)


def _decimal_scale(dec: Decimal) -> int:
    exp = dec.as_tuple().exponent
    if isinstance(exp, int) and exp < 0:
        return -exp
    return 0


def _percentile(sorted_vals: list[Decimal], pct: float) -> Decimal:
    if not sorted_vals:
        return Decimal(0)
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[lo]
    weight = Decimal(str(pos - lo))
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * weight


def _safe_cfg_decimal(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    try:
        d = Decimal(raw)
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


def _row_hash(values: tuple[str, ...]) -> str:
    h = hashlib.sha256()
    for v in values:
        enc = v.encode("utf-8", errors="replace")
        h.update(len(enc).to_bytes(4, "big"))
        h.update(enc)
    return h.hexdigest()


def _det_randint(seed: int, index: int, upper: int) -> int:
    """Deterministic integer in [1, upper] using blake2b (non-crypto statistical sampling)."""
    digest = hashlib.blake2b(f"{seed}:{index}".encode("ascii"), digest_size=8).digest()
    return (int.from_bytes(digest, "big") % upper) + 1


class _ColAcc:
    """Single-pass bounded accumulator for one column."""

    def __init__(self, col: NormalisedColumn, cfg: RbiProfilingConfig) -> None:
        self.col = col
        self.cfg = cfg
        self.seed = cfg.random_seed + col.position
        self.rows_evaluated = 0
        self.non_null = 0
        self.null_total = 0
        self.empty_str = 0
        self.whitespace_only = 0
        self.literal_null = 0
        self.inference_buf: list[str] = []
        self.distinct: Counter[str] = Counter()
        self.distinct_overflow = False
        self.min_str: str | None = None
        self.max_str: str | None = None
        self.min_len: int | None = None
        self.max_len: int | None = None
        self.sum_len = 0
        self.examples: list[str] = []
        self.sensitive = _is_sensitive_column(col.normalised_name, cfg.sensitive_column_patterns)

    def observe(self, raw_obj: Any) -> None:
        raw = "" if raw_obj is None else str(raw_obj)
        self.rows_evaluated += 1
        if raw_obj is None or raw == "":
            self.null_total += 1
            self.empty_str += 1
            return
        stripped = raw.strip()
        if stripped == "":
            self.null_total += 1
            self.whitespace_only += 1
            return
        if is_null_token(stripped, self.cfg.null_tokens):
            self.null_total += 1
            self.literal_null += 1
            return

        self.non_null += 1
        if len(self.inference_buf) < _MAX_INFERENCE_SAMPLE:
            self.inference_buf.append(stripped)
        else:
            # Deterministic reservoir replacement so late values still inform type inference.
            j = _det_randint(self.seed, self.non_null, self.non_null)
            if j <= _MAX_INFERENCE_SAMPLE:
                self.inference_buf[j - 1] = stripped

        slen = len(stripped)
        self.sum_len += slen
        if self.min_len is None or slen < self.min_len:
            self.min_len = slen
        if self.max_len is None or slen > self.max_len:
            self.max_len = slen
        if self.min_str is None or stripped < self.min_str:
            self.min_str = stripped
        if self.max_str is None or stripped > self.max_str:
            self.max_str = stripped

        if self.cfg.expose_sample_values and len(self.examples) < self.cfg.max_sample_examples:
            safe_val = _sanitize_sample(
                stripped, sensitive=self.sensitive, redact=self.cfg.redact_sensitive_samples
            )
            if safe_val not in self.examples:
                self.examples.append(safe_val)

        if self.cfg.distinct_strategy is DistinctCountStrategy.EXACT_BOUNDED:
            if stripped in self.distinct:
                self.distinct[stripped] += 1
            elif len(self.distinct) < self.cfg.max_distinct_tracked:
                self.distinct[stripped] = 1
            else:
                self.distinct_overflow = True


def _build_numeric_profile(
    raw_values: list[str],
    inferred: InferredDataType,
    cfg: RbiProfilingConfig,
    row_basis: MeasurementBasis,
) -> NumericDistributionProfile:
    valid = 0
    invalid = 0
    zeros = 0
    negatives = 0
    out_of_range = 0
    d_sum = Decimal(0)
    d_min: Decimal | None = None
    d_max: Decimal | None = None
    w_mean = 0.0
    w_m2 = 0.0
    scales: Counter[int] = Counter()
    reservoir: list[Decimal] = []
    exp_min = _safe_cfg_decimal(cfg.numeric_expected_min)
    exp_max = _safe_cfg_decimal(cfg.numeric_expected_max)

    for val in raw_values:
        dec = _parse_any_decimal(val, inferred)
        if dec is None or not dec.is_finite():
            invalid += 1
            continue
        valid += 1
        if dec == 0:
            zeros += 1
        elif dec < 0:
            negatives += 1
        if (exp_min is not None and dec < exp_min) or (exp_max is not None and dec > exp_max):
            out_of_range += 1
        d_sum += dec
        if d_min is None or dec < d_min:
            d_min = dec
        if d_max is None or dec > d_max:
            d_max = dec
        scales[_decimal_scale(dec)] += 1
        fv = float(dec)
        delta = fv - w_mean
        w_mean += delta / valid
        w_m2 += delta * (fv - w_mean)

        if len(reservoir) < cfg.quantile_reservoir_size:
            reservoir.append(dec)
        else:
            j = _det_randint(cfg.random_seed, valid, valid)
            if j <= cfg.quantile_reservoir_size:
                reservoir[j - 1] = dec

    if valid == 0:
        return NumericDistributionProfile(
            valid_count=0,
            invalid_count=invalid,
            zero_count=0,
            negative_count=0,
            minimum=None,
            maximum=None,
            sum_exact=None,
            mean=None,
            median=None,
            std_dev=None,
            percentiles={},
            decimal_precision_patterns=(),
            outlier_method=cfg.outlier_method,
            outlier_count=0,
            out_of_range_count=0,
            measurement_basis=row_basis,
            quantile_basis=MeasurementBasis.NOT_ASSESSED,
        )

    reservoir_full = valid <= cfg.quantile_reservoir_size
    q_basis = row_basis if reservoir_full else MeasurementBasis.SAMPLE_BASED
    reservoir.sort()
    p05 = _percentile(reservoir, 5)
    p25 = _percentile(reservoir, 25)
    p50 = _percentile(reservoir, 50)
    p75 = _percentile(reservoir, 75)
    p95 = _percentile(reservoir, 95)
    p99 = _percentile(reservoir, 99)
    std_dev = math.sqrt(w_m2 / valid) if valid > 1 else 0.0

    outliers = 0
    if cfg.outlier_method is OutlierMethod.IQR:
        iqr = p75 - p25
        mult = Decimal(str(cfg.iqr_multiplier))
        lo = p25 - mult * iqr
        hi = p75 + mult * iqr
        outliers = sum(1 for x in reservoir if x < lo or x > hi)
    elif cfg.outlier_method is OutlierMethod.Z_SCORE and std_dev > 0.0:
        outliers = sum(
            1 for x in reservoir if abs((float(x) - w_mean) / std_dev) > cfg.z_score_threshold
        )

    exact_mean = d_sum / Decimal(valid)
    return NumericDistributionProfile(
        valid_count=valid,
        invalid_count=invalid,
        zero_count=zeros,
        negative_count=negatives,
        minimum=str(d_min),
        maximum=str(d_max),
        sum_exact=str(d_sum),
        mean=f"{exact_mean:.6f}".rstrip("0").rstrip("."),
        median=f"{p50:.6f}".rstrip("0").rstrip("."),
        std_dev=std_dev,
        percentiles={
            "p05": f"{p05:.6f}".rstrip("0").rstrip("."),
            "p25": f"{p25:.6f}".rstrip("0").rstrip("."),
            "p50": f"{p50:.6f}".rstrip("0").rstrip("."),
            "p75": f"{p75:.6f}".rstrip("0").rstrip("."),
            "p95": f"{p95:.6f}".rstrip("0").rstrip("."),
            "p99": f"{p99:.6f}".rstrip("0").rstrip("."),
        },
        decimal_precision_patterns=tuple(sorted(scales.items())),
        outlier_method=cfg.outlier_method,
        outlier_count=outliers,
        out_of_range_count=out_of_range,
        measurement_basis=row_basis,
        quantile_basis=q_basis,
    )


def _build_date_profile(
    raw_values: list[str],
    detected_formats: tuple[str, ...],
    cfg: RbiProfilingConfig,
    row_basis: MeasurementBasis,
) -> DateColumnProfile:
    valid = 0
    invalid = 0
    ambiguous = 0
    out_of_range = 0
    min_d: date | None = None
    max_d: date | None = None
    patterns: set[str] = set(detected_formats)

    for val in raw_values:
        if _ISO_DATE_RE.fullmatch(val):
            patterns.add("YYYY-MM-DD")
        elif _ISO_DT_RE.match(val):
            patterns.add("ISO-DATETIME")
        m_slash = _SLASH_DATE_RE.fullmatch(val)
        if m_slash is not None:
            p1, sep, p2 = int(m_slash.group(1)), m_slash.group(2), int(m_slash.group(3))
            if p1 <= 12 and p2 <= 12 and p1 != p2:
                ambiguous += 1
                patterns.add(f"AMBIGUOUS_D{sep}M{sep}YYYY")
                continue
            elif p1 > 12:
                patterns.add(f"DD{sep}MM{sep}YYYY")
            elif p2 > 12:
                patterns.add(f"MM{sep}DD{sep}YYYY")
        parsed = parse_comparable_date(val, tuple(patterns))
        if parsed is None:
            if m_slash is not None and int(m_slash.group(1)) <= 12 and int(m_slash.group(3)) <= 12:
                ambiguous += 1
            else:
                invalid += 1
            continue
        valid += 1
        if parsed.year < cfg.date_min_year or parsed.year > cfg.date_max_year:
            out_of_range += 1
        if min_d is None or parsed < min_d:
            min_d = parsed
        if max_d is None or parsed > max_d:
            max_d = parsed

    has_amb = ambiguous > 0 or any("AMBIGUOUS" in p for p in patterns)
    return DateColumnProfile(
        valid_count=valid,
        invalid_count=invalid,
        min_date=min_d.isoformat() if min_d else None,
        max_date=max_d.isoformat() if max_d else None,
        recognised_patterns=tuple(sorted(patterns)),
        ambiguous_count=ambiguous,
        out_of_range_count=out_of_range,
        has_potential_ambiguity=has_amb,
        measurement_basis=row_basis,
    )


def profile_source_stream(
    source: ReportingSourceRecord,
    chunks: Iterator[SourceRecordChunk],
    *,
    config: RbiProfilingConfig | None = None,
    sheet_name: str | None = None,
) -> DatasetProfilingReport:
    """Profile a verified RBI-1 source stream in bounded memory with explicit statistic tags."""
    cfg = config if config is not None else RbiProfilingConfig()
    t0 = time.monotonic()
    deadline = t0 + cfg.timeout_seconds
    owns_trace = not tracemalloc.is_tracing()
    if owns_trace:
        tracemalloc.start()

    raw_headers: list[str] = []
    norm_cols: tuple[NormalisedColumn, ...] = ()
    accs: list[_ColAcc] = []
    total_seen = 0
    total_profiled = 0
    blank_rows = 0
    footprint_bytes = 0
    dup_hashes: set[str] = set()
    dup_count = 0
    dup_overflow = False
    truncated = False
    effective_sheet = sheet_name

    # Collect per-row raw strings only when sampled/bounded for exact numeric/date checks.
    # For very large FULL scans, col.inference_buf holds a deterministic 10k reservoir!
    numeric_col_buffers: dict[int, list[str]] = {}
    max_detail_buf = (
        cfg.quantile_reservoir_size if cfg.mode is ProfilingMode.FULL else cfg.sample_size
    )

    try:
        for chunk in chunks:
            if time.monotonic() > deadline:
                raise ProcessingError(
                    "Profiling exceeded configured timeout_seconds.",
                    code=ErrorCode.TIMEOUT_ERROR,
                    customer_message="Profiling timed out before completion.",
                )
            if effective_sheet is None and chunk.sheet_name is not None:
                effective_sheet = chunk.sheet_name

            if not raw_headers:
                if chunk.columns:
                    raw_headers = list(chunk.columns)
                elif chunk.rows:
                    raw_headers = list(chunk.rows[0].keys())
                if len(raw_headers) > cfg.max_columns:
                    raise ProcessingError(
                        f"Column count {len(raw_headers)} exceeds max_columns ({cfg.max_columns}).",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                        customer_message="Dataset exceeds maximum profiled column count.",
                    )
                norm_cols, _dup_orig, _collisions = normalise_headers(raw_headers)
                accs = [_ColAcc(col, cfg) for col in norm_cols]
                if cfg.column_depth is ColumnProfilingDepth.EXTENDED:
                    for idx in range(len(accs)):
                        numeric_col_buffers[idx] = []

            if cfg.mode is ProfilingMode.SCHEMA_ONLY:
                total_seen += len(chunk.rows)
                if total_seen > 0:
                    break

            for row in chunk.rows:
                total_seen += 1
                if cfg.mode is ProfilingMode.FULL and total_profiled >= cfg.full_scan_row_limit:
                    truncated = True
                    continue

                if cfg.mode is ProfilingMode.FAST_SAMPLE:
                    if cfg.sampling_strategy is SamplingStrategy.HEAD:
                        if total_profiled >= cfg.sample_size:
                            truncated = True
                            continue
                    elif cfg.sampling_strategy is SamplingStrategy.STRIDE:
                        if (total_seen - 1) % 2 != 0 or total_profiled >= cfg.sample_size:
                            truncated = True
                            continue
                    else:  # RESERVOIR: keep first sample_size, replace deterministically after.
                        if total_profiled >= cfg.sample_size:
                            truncated = True
                            # Deterministic skip approximation in single-pass streaming.
                            draw = _det_randint(cfg.random_seed, total_seen, total_seen)
                            if draw > cfg.sample_size:
                                continue

                vals = tuple(
                    "" if row.get(h) is None else str(row.get(h))
                    for h in raw_headers
                )
                footprint_bytes += sum(len(v) for v in vals)
                if all(v.strip() == "" for v in vals):
                    blank_rows += 1

                if cfg.distinct_strategy is DistinctCountStrategy.EXACT_BOUNDED:
                    rh = _row_hash(vals)
                    if rh in dup_hashes:
                        dup_count += 1
                    elif len(dup_hashes) < cfg.max_duplicate_row_hashes:
                        dup_hashes.add(rh)
                    else:
                        dup_overflow = True

                for idx, val in enumerate(vals):
                    accs[idx].observe(val)
                    if idx in numeric_col_buffers:
                        buf = numeric_col_buffers[idx]
                        if len(buf) < max_detail_buf:
                            stripped = val.strip()
                            if stripped and not is_null_token(stripped, cfg.null_tokens):
                                buf.append(stripped)

                total_profiled += 1
    finally:
        peak_bytes: int | None = None
        if owns_trace:
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()

    if cfg.mode is ProfilingMode.SCHEMA_ONLY:
        row_basis = MeasurementBasis.NOT_ASSESSED
        dup_basis = MeasurementBasis.NOT_ASSESSED
    elif cfg.mode is ProfilingMode.FAST_SAMPLE or truncated:
        row_basis = MeasurementBasis.SAMPLE_BASED
        dup_basis = (
            MeasurementBasis.ESTIMATED
            if dup_overflow
            else (
                MeasurementBasis.NOT_ASSESSED
                if cfg.distinct_strategy is DistinctCountStrategy.SKIP
                else MeasurementBasis.SAMPLE_BASED
            )
        )
    else:
        row_basis = MeasurementBasis.FULL_SCAN
        dup_basis = (
            MeasurementBasis.ESTIMATED
            if dup_overflow
            else (
                MeasurementBasis.NOT_ASSESSED
                if cfg.distinct_strategy is DistinctCountStrategy.SKIP
                else MeasurementBasis.FULL_SCAN
            )
        )

    is_empty = total_seen == 0 or (len(raw_headers) == 0)
    col_reports: list[ColumnProfilingReport] = []
    e4_col_profiles: list[ColumnProfile] = []
    observations: list[QualityDimensionObservation] = []
    blank_cols = 0

    for idx, acc in enumerate(accs):
        e4_type = infer_column_type(
            acc.inference_buf,
            normalised_name=acc.col.normalised_name,
            null_tokens=cfg.null_tokens,
            min_evidence_rows=cfg.min_evidence_rows,
        )
        inferred = e4_type.inferred_type
        is_blank_col = acc.rows_evaluated > 0 and acc.non_null == 0
        if is_blank_col:
            blank_cols += 1

        # Evidence counts & heuristic score (explicitly labelled NOT a probability!).
        dominant_count = max(e4_type.type_counts.values()) if e4_type.type_counts else 0
        non_null_sample = max(e4_type.non_null_sample_size, 1)
        heuristic_score = dominant_count / non_null_sample if e4_type.non_null_sample_size else 0.0
        supporting = tuple(
            f"{k}={v}" for k, v in sorted(e4_type.type_counts.items()) if v > 0
        )
        conflicting = e4_type.ambiguity_indicators
        manual_confirm = (
            inferred
            in {InferredDataType.MIXED, InferredDataType.UNKNOWN, InferredDataType.CURRENCY}
            or e4_type.evidence_level in {EvidenceLevel.WEAK, EvidenceLevel.NONE}
            or bool(conflicting)
        )
        type_ev = TypeInferenceEvidence(
            inferred_type=inferred,
            evidence_level=e4_type.evidence_level,
            confidence_method="heuristic_dominant_type_ratio_not_probability",
            heuristic_score=heuristic_score,
            detection_method=e4_type.detection_method,
            supporting_evidence=supporting,
            conflicting_evidence=conflicting,
            detected_currencies=e4_type.detected_currencies,
            detected_date_formats=e4_type.detected_date_formats,
            has_leading_zeros=e4_type.has_leading_zeros,
            manual_confirmation_recommended=manual_confirm,
            sample_size=e4_type.sample_size,
        )

        if cfg.distinct_strategy is DistinctCountStrategy.SKIP:
            dist_basis = MeasurementBasis.NOT_ASSESSED
            dist_count: int | None = None
            uniq_count: int | None = None
            dup_val_count: int | None = None
            top_entries: tuple[ValueFrequencyEntry, ...] = ()
        else:
            dist_basis = MeasurementBasis.ESTIMATED if acc.distinct_overflow else row_basis
            dist_count = len(acc.distinct)
            uniq_count = sum(1 for c in acc.distinct.values() if c == 1)
            dup_val_count = sum(1 for c in acc.distinct.values() if c > 1)
            top_raw = acc.distinct.most_common(cfg.top_values_limit)
            top_entries = tuple(
                ValueFrequencyEntry(
                    value=_sanitize_sample(
                        k, sensitive=acc.sensitive, redact=cfg.redact_sensitive_samples
                    ),
                    count=v,
                    percentage=(v / acc.non_null * 100.0) if acc.non_null else 0.0,
                )
                for k, v in top_raw
            )

        is_constant = dist_count == 1 and acc.non_null > 0 and not acc.distinct_overflow
        cand_id = (
            inferred is InferredDataType.IDENTIFIER
            or e4_type.has_leading_zeros
            or column_name_hints_identifier(acc.col.normalised_name)
        )
        detail_vals = numeric_col_buffers.get(idx, acc.inference_buf)
        detail_basis = (
            MeasurementBasis.SAMPLE_BASED
            if (len(detail_vals) < acc.non_null or row_basis is MeasurementBasis.SAMPLE_BASED)
            else row_basis
        )

        num_prof: NumericDistributionProfile | None = None
        date_prof: DateColumnProfile | None = None
        bool_prof: BooleanColumnProfile | None = None
        cat_prof: CategoricalColumnProfile | None = None
        invalid_parse = 0

        date_votes = e4_type.type_counts.get("DATE", 0) + e4_type.type_counts.get("DATETIME", 0)
        mostly_date = (
            e4_type.non_null_sample_size > 0
            and date_votes >= max(1, (e4_type.non_null_sample_size + 1) // 2)
        )
        if cfg.column_depth in {ColumnProfilingDepth.STANDARD, ColumnProfilingDepth.EXTENDED}:
            if inferred in _NUMERIC_TYPES and not cand_id:
                num_prof = _build_numeric_profile(detail_vals, inferred, cfg, detail_basis)
                invalid_parse = num_prof.invalid_count
            elif inferred in {InferredDataType.DATE, InferredDataType.DATETIME} or mostly_date:
                date_prof = _build_date_profile(
                    detail_vals, e4_type.detected_date_formats, cfg, detail_basis
                )
                invalid_parse = date_prof.invalid_count
            elif inferred is InferredDataType.BOOLEAN:
                t_cnt = sum(1 for v in detail_vals if v.casefold() in _BOOL_TRUE)
                f_cnt = sum(1 for v in detail_vals if v.casefold() in _BOOL_FALSE)
                b_inv = max(0, len(detail_vals) - t_cnt - f_cnt)
                bool_prof = BooleanColumnProfile(
                    true_count=t_cnt,
                    false_count=f_cnt,
                    invalid_count=b_inv,
                    measurement_basis=detail_basis,
                )
                invalid_parse = b_inv
            elif (
                dist_count is not None
                and acc.non_null > 0
                and dist_count <= min(500, cfg.max_distinct_tracked)
            ):
                rare = [
                    k
                    for k, v in acc.distinct.items()
                    if (v / acc.non_null * 100.0) < cfg.rare_category_threshold_pct
                ]
                folded_map: dict[str, set[str]] = {}
                for k in acc.distinct:
                    folded_map.setdefault(k.casefold(), set()).add(k)
                case_variants = sum(1 for variants in folded_map.values() if len(variants) > 1)
                cat_prof = CategoricalColumnProfile(
                    distinct_categories=dist_count,
                    top_values=top_entries,
                    rare_category_count=len(rare),
                    rare_categories_sample=tuple(
                        _sanitize_sample(
                            r, sensitive=acc.sensitive, redact=cfg.redact_sensitive_samples
                        )
                        for r in rare[: cfg.max_sample_examples]
                    ),
                    unexpected_case_variants=case_variants,
                    measurement_basis=dist_basis,
                )

        avg_len = (acc.sum_len / acc.non_null) if acc.non_null > 0 else None
        is_mixed = inferred is InferredDataType.MIXED
        col_report = ColumnProfilingReport(
            position=acc.col.position,
            original_name=acc.col.original_name,
            normalised_name=acc.col.normalised_name,
            was_blank_header=acc.col.was_blank,
            collision_resolved=acc.col.collision_resolved,
            type_inference=type_ev,
            rows_evaluated=acc.rows_evaluated,
            non_null_count=acc.non_null,
            null_token_count=acc.null_total,
            empty_string_count=acc.empty_str,
            whitespace_only_count=acc.whitespace_only,
            literal_null_token_count=acc.literal_null,
            distinct_count=dist_count,
            unique_value_count=uniq_count,
            duplicate_value_count=dup_val_count,
            distinct_measurement_basis=dist_basis,
            min_value=(
                num_prof.minimum
                if num_prof and num_prof.minimum is not None
                else (
                    date_prof.min_date
                    if date_prof and date_prof.min_date is not None
                    else (
                        _sanitize_sample(
                            acc.min_str,
                            sensitive=acc.sensitive,
                            redact=cfg.redact_sensitive_samples,
                        )
                        if acc.min_str is not None
                        else None
                    )
                )
            ),
            max_value=(
                num_prof.maximum
                if num_prof and num_prof.maximum is not None
                else (
                    date_prof.max_date
                    if date_prof and date_prof.max_date is not None
                    else (
                        _sanitize_sample(
                            acc.max_str,
                            sensitive=acc.sensitive,
                            redact=cfg.redact_sensitive_samples,
                        )
                        if acc.max_str is not None
                        else None
                    )
                )
            ),
            min_length=acc.min_len,
            max_length=acc.max_len,
            avg_length=avg_len,
            invalid_parse_count=invalid_parse,
            is_mixed_type=is_mixed,
            is_constant=is_constant,
            is_completely_blank=is_blank_col,
            is_sensitive=acc.sensitive,
            candidate_identifier=cand_id,
            unexpected_format_count=invalid_parse,
            example_values=tuple(acc.examples),
            top_values=top_entries,
            numeric_profile=num_prof,
            date_profile=date_prof,
            boolean_profile=bool_prof,
            categorical_profile=cat_prof,
            measurement_basis=row_basis,
        )
        col_reports.append(col_report)

        # Build compatible E4 ColumnProfile so E4 compare_schemas() works cleanly.
        e4_num = (
            NumericSummary(
                count=num_prof.valid_count,
                minimum=num_prof.minimum,
                maximum=num_prof.maximum,
                total=num_prof.sum_exact or "0",
                mean=num_prof.mean or "0",
                stddev=str(round(num_prof.std_dev or 0.0, 6)),
            )
            if num_prof and num_prof.minimum is not None and num_prof.maximum is not None
            else None
        )
        null_pct = (acc.null_total / acc.rows_evaluated * 100.0) if acc.rows_evaluated else 0.0
        is_pk_cand = (
            cand_id
            and acc.null_total == 0
            and acc.non_null > 0
            and dist_count == acc.non_null
            and not acc.distinct_overflow
        )
        e4_col_profiles.append(
            ColumnProfile(
                position=acc.col.position,
                original_name=acc.col.original_name,
                normalised_name=acc.col.normalised_name,
                inferred_type=e4_type,
                statistic_mode=measurement_to_e4_mode(row_basis),
                total_records=acc.rows_evaluated,
                non_null_records=acc.non_null,
                null_records=acc.null_total,
                null_percentage=null_pct,
                distinct_count=dist_count or 0,
                distinct_is_approximate=acc.distinct_overflow,
                duplicate_frequency=dup_val_count or 0,
                is_empty=is_blank_col,
                is_constant=is_constant,
                is_identifier_candidate=cand_id,
                is_primary_key_candidate=is_pk_cand,
                min_value=col_report.min_value,
                max_value=col_report.max_value,
                numeric_summary=e4_num,
                date_range=(
                    (date_prof.min_date, date_prof.max_date)
                    if date_prof and date_prof.min_date and date_prof.max_date
                    else None
                ),
                common_values=tuple(ValueFrequency(v.value, v.count) for v in top_entries[:5]),
                sample_values=tuple(acc.examples),
                sample_values_suppressed_reason=(
                    "sensitive_column" if (acc.sensitive and cfg.redact_sensitive_samples) else None
                ),
                invalid_pattern_count=invalid_parse,
                mixed_type_count=len(e4_type.type_counts) if is_mixed else 0,
                collision_resolved=acc.col.collision_resolved,
                was_blank_header=acc.col.was_blank,
            )
        )

        # Emit transparent profiling observations (NEVER business-rule failures).
        if is_blank_col:
            observations.append(
                QualityDimensionObservation(
                    dimension="COMPLETENESS",
                    severity=ExceptionSeverity.WARNING,
                    column_name=acc.col.original_name,
                    code="BLANK_COLUMN",
                    message="Column is completely blank/null across evaluated rows.",
                    metric_value=100.0,
                    measurement_basis=row_basis,
                )
            )
        elif null_pct > 0:
            observations.append(
                QualityDimensionObservation(
                    dimension="COMPLETENESS",
                    severity=(
                        ExceptionSeverity.WARNING if null_pct >= 20.0 else ExceptionSeverity.INFO
                    ),
                    column_name=acc.col.original_name,
                    code="MISSING_VALUES_OBSERVED",
                    message=(
                        f"Observed {acc.null_total} missing/null token value(s) ({null_pct:.1f}%)."
                    ),
                    metric_value=round(null_pct, 2),
                    measurement_basis=row_basis,
                )
            )
        if invalid_parse > 0:
            observations.append(
                QualityDimensionObservation(
                    dimension="VALIDITY",
                    severity=ExceptionSeverity.WARNING,
                    column_name=acc.col.original_name,
                    code="INVALID_VALUE_FORMAT",
                    message=f"Observed {invalid_parse} value(s) failing {inferred.value} parsing.",
                    metric_value=invalid_parse,
                    measurement_basis=detail_basis,
                )
            )
        if date_prof and date_prof.has_potential_ambiguity:
            observations.append(
                QualityDimensionObservation(
                    dimension="CONSISTENCY",
                    severity=ExceptionSeverity.WARNING,
                    column_name=acc.col.original_name,
                    code="AMBIGUOUS_DATE_FORMAT",
                    message="Date values contain ambiguous DD/MM vs MM/DD interpretations.",
                    metric_value=date_prof.ambiguous_count,
                    measurement_basis=detail_basis,
                )
            )
        if is_mixed:
            observations.append(
                QualityDimensionObservation(
                    dimension="CONSISTENCY",
                    severity=ExceptionSeverity.WARNING,
                    column_name=acc.col.original_name,
                    code="MIXED_DATA_TYPES",
                    message="Column contains conflicting data types.",
                    metric_value=str(dict(e4_type.type_counts)),
                    measurement_basis=row_basis,
                )
            )
        if cand_id and dup_val_count is not None and dup_val_count > 0:
            observations.append(
                QualityDimensionObservation(
                    dimension="UNIQUENESS",
                    severity=ExceptionSeverity.INFO,
                    column_name=acc.col.original_name,
                    code="REPEATED_IDENTIFIER_VALUES",
                    message=(
                        "Identifier-like column has repeated values (may be legitimate "
                        "in transaction datasets)."
                    ),
                    metric_value=dup_val_count,
                    measurement_basis=dist_basis,
                )
            )
        if cand_id and acc.null_total > 0:
            observations.append(
                QualityDimensionObservation(
                    dimension="INTEGRITY_INDICATOR",
                    severity=ExceptionSeverity.WARNING,
                    column_name=acc.col.original_name,
                    code="MISSING_KEY_CANDIDATE_VALUES",
                    message="Candidate identifier column contains missing/null values.",
                    metric_value=acc.null_total,
                    measurement_basis=row_basis,
                )
            )

    if dup_count > 0:
        observations.append(
            QualityDimensionObservation(
                dimension="UNIQUENESS",
                severity=ExceptionSeverity.INFO,
                column_name=None,
                code="DUPLICATE_ROWS_OBSERVED",
                message=f"Observed {dup_count} duplicate row(s).",
                metric_value=dup_count,
                measurement_basis=dup_basis,
            )
        )

    fp_order = compute_schema_fingerprint(
        e4_col_profiles, schema_version=cfg.config_version, order_sensitive=True
    )
    fp_unordered = compute_schema_fingerprint(
        e4_col_profiles, schema_version=cfg.config_version, order_sensitive=False
    )
    duration_ms = int((time.monotonic() - t0) * 1000)
    e4_depth = (
        ProfilingDepth.SCHEMA_ONLY
        if cfg.mode is ProfilingMode.SCHEMA_ONLY
        else (
            ProfilingDepth.FULL
            if row_basis is MeasurementBasis.FULL_SCAN
            else ProfilingDepth.SAMPLE
        )
    )
    ds_schema = DatasetSchema(
        schema_id=generate_schema_id(),
        source_file_id=source.file_id,
        source_filename=source.original_filename,
        source_format=source.detected_format.value,
        worksheet_name=effective_sheet,
        schema_version=cfg.config_version,
        fingerprint=fp_order,
        order_insensitive_fingerprint=fp_unordered,
        columns=tuple(e4_col_profiles),
        duplicate_original_columns=(),
        normalisation_collisions=tuple(
            c.normalised_name for c in norm_cols if c.collision_resolved
        ),
        primary_key_candidates=tuple(
            c.normalised_name for c in e4_col_profiles if c.is_primary_key_candidate
        ),
        rows_inspected=total_profiled,
        total_rows_known=total_seen if not truncated else None,
        statistic_mode=measurement_to_e4_mode(row_basis),
        profiling_depth=e4_depth,
        duration_ms=duration_ms,
        peak_memory_bytes=peak_bytes,
    )
    csv_sum = source.csv_metadata_summary or {}
    return DatasetProfilingReport(
        profile_id=ProfileId.generate(),
        source_id=source.source_id,
        dataset_id=source.dataset_id,
        source_version=source.source_version,
        source_sha256=source.sha256 or "",
        detected_format=source.detected_format,
        sheet_name=effective_sheet,
        config_version=cfg.config_version,
        config_fingerprint=cfg.fingerprint(),
        profiled_at=utc_now(),
        profiling_mode=cfg.mode,
        row_measurement_basis=row_basis,
        total_rows_seen=total_seen,
        total_rows_profiled=total_profiled,
        total_columns=len(raw_headers),
        is_empty=is_empty,
        blank_row_count=blank_rows,
        blank_column_count=blank_cols,
        duplicate_row_count=(
            dup_count if dup_basis is not MeasurementBasis.NOT_ASSESSED else None
        ),
        distinct_row_count=(
            len(dup_hashes) if dup_basis is not MeasurementBasis.NOT_ASSESSED else None
        ),
        duplicate_row_basis=dup_basis,
        estimated_footprint_bytes=footprint_bytes,
        encoding=str(csv_sum["encoding"]) if "encoding" in csv_sum else (
            source.json_metadata.encoding if source.json_metadata else None
        ),
        delimiter=str(csv_sum["delimiter"]) if "delimiter" in csv_sum else None,
        schema_fingerprint=fp_order,
        order_insensitive_fingerprint=fp_unordered,
        columns=tuple(col_reports),
        quality_observations=tuple(observations),
        duration_ms=duration_ms,
        peak_memory_bytes=peak_bytes,
        dataset_schema=ds_schema,
    )
