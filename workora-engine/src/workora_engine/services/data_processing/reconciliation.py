"""Decimal-safe, auditable cross-dataset reconciliation engine (Milestone E6)."""

from __future__ import annotations

import re
import time
import tracemalloc
from collections.abc import Callable, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Final

from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256
from workora_engine.core.status import ExceptionSeverity, QualityStatus
from workora_engine.services.data_processing.dedup_models import (
    E6ExceptionRecord,
    FxRatePolicy,
    MatchStatus,
    NullPolicy,
    ReconciliationConfig,
    ReconciliationGroup,
    ReconciliationResult,
    ReconciliationStrategy,
    RelationshipType,
    ReviewStatus,
    SourceRecord,
    ToleranceMode,
)
from workora_engine.services.data_processing.e6_config import validate_reconciliation_config

_logger = get_logger("services.data_processing.reconciliation")
_WS_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
_NULL_SENTINEL: Final[str] = "\x00__WORKORA_NULL__\x00"


def _source_ref(rec: SourceRecord) -> str:
    ws_part = f":{rec.source_worksheet}" if rec.source_worksheet else ""
    return f"{rec.source_file_id}{ws_part}#row{rec.source_row_number}"


def _group_id(rule_id: str, a_ids: Sequence[str], b_ids: Sequence[str]) -> str:
    digest = canonical_sha256(
        {"rule_id": rule_id, "a": sorted(a_ids), "b": sorted(b_ids)}
    )
    return f"rec_{digest[:16]}"


def _normalise_key_part(raw: str, field_name: str, config: ReconciliationConfig) -> str:
    text = raw
    if config.trim_whitespace:
        text = text.strip()
    if config.collapse_whitespace:
        text = _WS_RE.sub(" ", text)
    if text == "":
        return _NULL_SENTINEL
    if field_name in config.identifier_fields:
        return text if config.case_sensitive else text.casefold()
    if config.normalise_keys:
        return text if config.case_sensitive else text.casefold()
    return raw


def _build_key(
    rec: SourceRecord,
    fields: Sequence[str],
    config: ReconciliationConfig,
) -> tuple[str, ...] | None:
    parts: list[str] = []
    for col in fields:
        val = _normalise_key_part(rec.values.get(col, ""), col, config)
        if val == _NULL_SENTINEL:
            if config.null_policy in {NullPolicy.EXCLUDE_FROM_MATCH, NullPolicy.DISTINCT}:
                return None
            val = "__NULL_EQ__"
        parts.append(val)
    return tuple(parts)


def _parse_decimal(raw: str) -> Decimal | None:
    text = raw.strip().replace(",", "")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _parse_iso_date(raw: str) -> date | None:
    text = raw.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _validate_inputs(
    source_a: Sequence[SourceRecord],
    source_b: Sequence[SourceRecord],
    config: ReconciliationConfig,
) -> None:
    seen_a: set[str] = set()
    cols_a: set[str] = set()
    for rec in source_a:
        if rec.record_id in seen_a:
            raise DataError(
                f"Duplicate source_a record_id: '{rec.record_id}'.",
                code=ErrorCode.DUPLICATE_SOURCE_ID,
            )
        seen_a.add(rec.record_id)
        cols_a.update(rec.values.keys())

    seen_b: set[str] = set()
    cols_b: set[str] = set()
    for rec in source_b:
        if rec.record_id in seen_b:
            raise DataError(
                f"Duplicate source_b record_id: '{rec.record_id}'.",
                code=ErrorCode.DUPLICATE_SOURCE_ID,
            )
        seen_b.add(rec.record_id)
        cols_b.update(rec.values.keys())

    if source_a:
        req_a = set(config.match_fields_a)
        if config.amount_field_a:
            req_a.add(config.amount_field_a)
        if config.date_field_a:
            req_a.add(config.date_field_a)
        if config.currency_field_a:
            req_a.add(config.currency_field_a)
        missing_a = sorted(req_a - cols_a)
        if missing_a:
            raise InputError(
                f"Source A missing required reconciliation column(s): {', '.join(missing_a)}",
                code=ErrorCode.MISSING_REQUIRED_COLUMNS,
            )

    if source_b:
        req_b = set(config.match_fields_b)
        if config.amount_field_b:
            req_b.add(config.amount_field_b)
        if config.date_field_b:
            req_b.add(config.date_field_b)
        if config.currency_field_b:
            req_b.add(config.currency_field_b)
        missing_b = sorted(req_b - cols_b)
        if missing_b:
            raise InputError(
                f"Source B missing required reconciliation column(s): {', '.join(missing_b)}",
                code=ErrorCode.MISSING_REQUIRED_COLUMNS,
            )


def _side_currency(
    recs: Sequence[SourceRecord],
    currency_field: str | None,
    default_currency: str | None,
) -> tuple[str | None, bool]:
    """Return `(currency_code, has_internal_conflict)` for one side of a group."""
    found: set[str] = set()
    for rec in recs:
        raw = rec.values.get(currency_field, "").strip().upper() if currency_field else ""
        if raw:
            found.add(raw)
        elif default_currency:
            found.add(default_currency.upper())
    if len(found) > 1:
        return ",".join(sorted(found)), True
    if len(found) == 1:
        return next(iter(found)), False
    return None, False


def _convert_amount(
    amount: Decimal, currency: str | None, fx: FxRatePolicy | None
) -> Decimal | None:
    if fx is None or currency is None:
        return None
    target = fx.target_currency.upper()
    cur = currency.upper()
    if cur == target:
        return amount
    rate = fx.rates_to_target.get(cur)
    if rate is None:
        return None
    return amount * rate


def _evaluate_group(
    a_recs: Sequence[SourceRecord],
    b_recs: Sequence[SourceRecord],
    config: ReconciliationConfig,
) -> tuple[ReconciliationGroup, list[E6ExceptionRecord]]:
    a_ids = tuple(r.record_id for r in a_recs)
    b_ids = tuple(r.record_id for r in b_recs)
    gid = _group_id(config.rule_id, a_ids, b_ids)
    evidence: list[str] = []
    exceptions: list[E6ExceptionRecord] = []

    # Cardinality safety enforcement (never force ambiguous records into 1:1!).
    rel = config.relationship_type
    cardinality_ambiguous = (
        (rel is RelationshipType.ONE_TO_ONE and (len(a_recs) > 1 or len(b_recs) > 1))
        or (rel is RelationshipType.ONE_TO_MANY and len(a_recs) > 1)
        or (rel is RelationshipType.MANY_TO_ONE and len(b_recs) > 1)
    )

    total_a_str: str | None = None
    total_b_str: str | None = None
    variance_str: str | None = None
    cur_a: str | None = None
    cur_b: str | None = None
    fx_applied = False
    date_delta_days: int | None = None
    has_conflict = False
    within_tolerance = True
    exact_amounts = True

    if config.amount_field_a and config.amount_field_b:
        cur_a, cur_conflict_a = _side_currency(
            a_recs, config.currency_field_a, config.default_currency_a
        )
        cur_b, cur_conflict_b = _side_currency(
            b_recs, config.currency_field_b, config.default_currency_b
        )
        if cur_conflict_a or cur_conflict_b:
            has_conflict = True
            evidence.append("Mixed currencies detected within the same reconciliation group.")
            exceptions.append(
                E6ExceptionRecord(
                    source_reference=_source_ref(a_recs[0]),
                    group_id=gid,
                    error_code=ErrorCode.CURRENCY_MISMATCH,
                    severity=ExceptionSeverity.ERROR,
                    message="Mixed currencies within one side of reconciliation group.",
                    recommended_action="Separate records by currency before reconciling.",
                )
            )

        sum_a = Decimal("0")
        sum_b = Decimal("0")
        invalid_amount = False
        for rec in a_recs:
            dec = _parse_decimal(rec.values.get(config.amount_field_a, ""))
            if dec is None:
                invalid_amount = True
            else:
                sum_a += dec
        for rec in b_recs:
            dec = _parse_decimal(rec.values.get(config.amount_field_b, ""))
            if dec is None:
                invalid_amount = True
            else:
                sum_b += dec

        if invalid_amount:
            has_conflict = True
            evidence.append("One or more monetary values could not be parsed as finite Decimal.")
            exceptions.append(
                E6ExceptionRecord(
                    source_reference=_source_ref(a_recs[0]),
                    group_id=gid,
                    error_code=ErrorCode.INVALID_NUMERIC,
                    severity=ExceptionSeverity.ERROR,
                    message="Invalid monetary value prevented Decimal reconciliation.",
                    recommended_action="Correct the monetary value before re-running.",
                )
            )
        else:
            total_a_str = format(sum_a, "f")
            total_b_str = format(sum_b, "f")
            cmp_a = sum_a
            cmp_b = sum_b

            if cur_a and cur_b and cur_a != cur_b and not (cur_conflict_a or cur_conflict_b):
                if config.fx_policy is None:
                    has_conflict = True
                    evidence.append(
                        f"Currency mismatch ({cur_a} vs {cur_b}) with no approved FX policy."
                    )
                    exceptions.append(
                        E6ExceptionRecord(
                            source_reference=_source_ref(a_recs[0]),
                            group_id=gid,
                            error_code=ErrorCode.CURRENCY_MISMATCH,
                            severity=ExceptionSeverity.ERROR,
                            message=(
                                f"Cannot compare {cur_a} and {cur_b} without an explicit FX policy."
                            ),
                            recommended_action="Provide approved FxRatePolicy with rate date.",
                        )
                    )
                else:
                    conv_a = _convert_amount(sum_a, cur_a, config.fx_policy)
                    conv_b = _convert_amount(sum_b, cur_b, config.fx_policy)
                    if conv_a is None or conv_b is None:
                        has_conflict = True
                        evidence.append(
                            f"FX policy missing rate for {cur_a} or {cur_b}."
                        )
                        exceptions.append(
                            E6ExceptionRecord(
                                source_reference=_source_ref(a_recs[0]),
                                group_id=gid,
                                error_code=ErrorCode.CURRENCY_MISMATCH,
                                severity=ExceptionSeverity.ERROR,
                                message="Approved FX policy does not cover both currencies.",
                                recommended_action="Add approved conversion rate or exclude.",
                            )
                        )
                    else:
                        cmp_a = conv_a
                        cmp_b = conv_b
                        fx_applied = True
                        evidence.append(
                            f"Converted to {config.fx_policy.target_currency} using "
                            f"{config.fx_policy.source} ({config.fx_policy.rate_date})."
                        )
            elif (cur_a is None) != (cur_b is None):
                has_conflict = True
                evidence.append("Currency missing on one side only; refusing silent comparison.")
                exceptions.append(
                    E6ExceptionRecord(
                        source_reference=_source_ref(a_recs[0]),
                        group_id=gid,
                        error_code=ErrorCode.CURRENCY_MISMATCH,
                        severity=ExceptionSeverity.ERROR,
                        message="Currency code present on only one reconciliation source.",
                        recommended_action="Specify currencies explicitly on both sources.",
                    )
                )

            if not has_conflict:
                diff = cmp_a - cmp_b
                abs_diff = abs(diff)
                variance_str = format(diff, "f")
                if abs_diff != Decimal("0"):
                    exact_amounts = False
                    if config.tolerance_mode is ToleranceMode.ABSOLUTE:
                        allowed = config.numeric_tolerance
                    else:
                        base = abs(cmp_a)
                        allowed = (
                            (base * config.numeric_tolerance / Decimal("100"))
                            if base != Decimal("0")
                            else Decimal("0")
                        )
                    if abs_diff > allowed:
                        within_tolerance = False
                        evidence.append(
                            f"Decimal variance {variance_str} exceeds tolerance "
                            f"{format(allowed, 'f')}."
                        )
                    else:
                        evidence.append(
                            f"Decimal variance {variance_str} within configured tolerance."
                        )

    date_within = True
    if config.date_field_a and config.date_field_b:
        dates_a = [_parse_iso_date(r.values.get(config.date_field_a, "")) for r in a_recs]
        dates_b = [_parse_iso_date(r.values.get(config.date_field_b, "")) for r in b_recs]
        if any(d is None for d in dates_a) or any(d is None for d in dates_b):
            has_conflict = True
            evidence.append("Invalid or missing date value prevented date-tolerance check.")
            exceptions.append(
                E6ExceptionRecord(
                    source_reference=_source_ref(a_recs[0]),
                    group_id=gid,
                    error_code=ErrorCode.INVALID_DATE,
                    severity=ExceptionSeverity.ERROR,
                    message="Invalid or missing ISO date during reconciliation.",
                    recommended_action="Standardise date values to ISO YYYY-MM-DD first.",
                )
            )
        else:
            valid_a = [d for d in dates_a if d is not None]
            valid_b = [d for d in dates_b if d is not None]
            max_delta = max(abs((da - db).days) for da in valid_a for db in valid_b)
            date_delta_days = max_delta
            if max_delta > config.date_tolerance_days:
                date_within = False
                evidence.append(
                    f"Date delta ({max_delta}d) exceeds tolerance ({config.date_tolerance_days}d)."
                )
            elif max_delta > 0:
                evidence.append(f"Date delta ({max_delta}d) within tolerance.")

    if has_conflict:
        status = MatchStatus.CONFLICT
        review = ReviewStatus.REVIEW_REQUIRED
    elif cardinality_ambiguous:
        status = MatchStatus.AMBIGUOUS_MATCH
        review = ReviewStatus.REVIEW_REQUIRED
        evidence.append(
            f"Cardinality {len(a_recs)}:{len(b_recs)} violates configured {rel.value}."
        )
    elif not within_tolerance or not date_within:
        status = (
            MatchStatus.PARTIAL_MATCH
            if rel in {RelationshipType.ONE_TO_MANY, RelationshipType.MANY_TO_ONE}
            else MatchStatus.CONFLICT
        )
        review = ReviewStatus.REVIEW_REQUIRED
    elif not exact_amounts or (date_delta_days is not None and date_delta_days > 0):
        status = MatchStatus.MATCHED_WITH_VARIANCE
        review = ReviewStatus.AUTO_CLASSIFIED
    else:
        status = MatchStatus.EXACT_MATCH
        review = ReviewStatus.AUTO_CLASSIFIED
        evidence.append("Keys, amounts, currencies, and dates matched within exact criteria.")

    return (
        ReconciliationGroup(
            group_id=gid,
            status=status,
            relationship_type=rel,
            source_a_record_ids=a_ids,
            source_b_record_ids=b_ids,
            matched_fields=config.match_fields_a,
            total_a=total_a_str,
            total_b=total_b_str,
            variance=variance_str,
            currency_a=cur_a,
            currency_b=cur_b,
            fx_applied=fx_applied,
            date_delta_days=date_delta_days,
            evidence=tuple(evidence),
            rule_id=config.rule_id,
            rule_version=config.rule_version,
            review_status=review,
        ),
        exceptions,
    )


def reconcile_datasets(
    source_a: Sequence[SourceRecord],
    source_b: Sequence[SourceRecord],
    config: ReconciliationConfig,
    *,
    job_id: JobId | None = None,
    execution_id: ExecutionId | None = None,
    completed_fingerprints: set[str] | None = None,
    cancellation_check: Callable[[], bool] | None = None,
) -> ReconciliationResult:
    """Reconcile Source A against Source B deterministically using exact Decimal arithmetic."""
    validate_reconciliation_config(config)
    _validate_inputs(source_a, source_b, config)

    resolved_job = job_id if job_id is not None else JobId.generate()
    resolved_exec = execution_id if execution_id is not None else ExecutionId.generate()
    cfg_fp = config.config_fingerprint()
    ordered_a = tuple(sorted(source_a, key=lambda r: r.record_id))
    ordered_b = tuple(sorted(source_b, key=lambda r: r.record_id))
    idem_fp = canonical_sha256(
        {
            "config_fingerprint": cfg_fp,
            "a": [r.record_id for r in ordered_a],
            "b": [r.record_id for r in ordered_b],
            "pipeline_version": config.pipeline_version,
        }
    )

    if (
        config.enforce_idempotency
        and completed_fingerprints is not None
        and idem_fp in completed_fingerprints
    ):
        return ReconciliationResult(
            job_id=resolved_job,
            execution_id=resolved_exec,
            idempotency_fingerprint=idem_fp,
            config_fingerprint=cfg_fp,
            rule_id=config.rule_id,
            rule_version=config.rule_version,
            source_a_count=len(ordered_a),
            source_b_count=len(ordered_b),
            groups=(),
            unmatched_source_a=(),
            unmatched_source_b=(),
            exceptions=(),
            quality_status=QualityStatus.PASS,
            reconciliation_ok=True,
            duration_ms=0,
            peak_memory_bytes=0,
            skipped_duplicate_execution=True,
        )

    start = time.monotonic()
    deadline = start + config.execution_timeout_seconds
    owns_trace = not tracemalloc.is_tracing()
    if owns_trace:
        tracemalloc.start()

    groups: list[ReconciliationGroup] = []
    exceptions: list[E6ExceptionRecord] = []
    unmatched_a: list[SourceRecord] = []
    unmatched_b: list[SourceRecord] = []

    try:
        idx_a: dict[tuple[str, ...], list[SourceRecord]] = {}
        idx_b: dict[tuple[str, ...], list[SourceRecord]] = {}

        for rec in ordered_a:
            key = _build_key(rec, config.match_fields_a, config)
            if key is None:
                gid = _group_id(config.rule_id, [rec.record_id], [])
                groups.append(
                    ReconciliationGroup(
                        group_id=gid,
                        status=MatchStatus.REVIEW_REQUIRED,
                        relationship_type=config.relationship_type,
                        source_a_record_ids=(rec.record_id,),
                        source_b_record_ids=(),
                        matched_fields=(),
                        total_a=rec.values.get(config.amount_field_a)
                        if config.amount_field_a
                        else None,
                        total_b=None,
                        variance=None,
                        currency_a=None,
                        currency_b=None,
                        fx_applied=False,
                        date_delta_days=None,
                        evidence=("Null or missing match key in Source A.",),
                        rule_id=config.rule_id,
                        rule_version=config.rule_version,
                        review_status=ReviewStatus.REVIEW_REQUIRED,
                    )
                )
                exceptions.append(
                    E6ExceptionRecord(
                        source_reference=_source_ref(rec),
                        group_id=gid,
                        error_code=ErrorCode.MISSING_MANDATORY_FIELD,
                        severity=ExceptionSeverity.WARNING,
                        message="Source A record has missing/null reconciliation key.",
                        recommended_action="Supply the missing key or reconcile manually.",
                    )
                )
                continue
            idx_a.setdefault(key, []).append(rec)

        for rec in ordered_b:
            key = _build_key(rec, config.match_fields_b, config)
            if key is None:
                gid = _group_id(config.rule_id, [], [rec.record_id])
                groups.append(
                    ReconciliationGroup(
                        group_id=gid,
                        status=MatchStatus.REVIEW_REQUIRED,
                        relationship_type=config.relationship_type,
                        source_a_record_ids=(),
                        source_b_record_ids=(rec.record_id,),
                        matched_fields=(),
                        total_a=None,
                        total_b=rec.values.get(config.amount_field_b)
                        if config.amount_field_b
                        else None,
                        variance=None,
                        currency_a=None,
                        currency_b=None,
                        fx_applied=False,
                        date_delta_days=None,
                        evidence=("Null or missing match key in Source B.",),
                        rule_id=config.rule_id,
                        rule_version=config.rule_version,
                        review_status=ReviewStatus.REVIEW_REQUIRED,
                    )
                )
                exceptions.append(
                    E6ExceptionRecord(
                        source_reference=_source_ref(rec),
                        group_id=gid,
                        error_code=ErrorCode.MISSING_MANDATORY_FIELD,
                        severity=ExceptionSeverity.WARNING,
                        message="Source B record has missing/null reconciliation key.",
                        recommended_action="Supply the missing key or reconcile manually.",
                    )
                )
                continue
            idx_b.setdefault(key, []).append(rec)

        all_keys = sorted(set(idx_a.keys()) | set(idx_b.keys()))
        residual_a: list[SourceRecord] = []
        residual_b: list[SourceRecord] = []

        for key in all_keys:
            if time.monotonic() > deadline:
                raise ProcessingError(
                    "Reconciliation exceeded execution timeout.",
                    code=ErrorCode.TIMEOUT_ERROR,
                )
            if cancellation_check is not None and cancellation_check():
                raise InfrastructureError(
                    "Reconciliation cancelled by caller.",
                    code=ErrorCode.PROCESS_INTERRUPTED,
                )
            a_recs = idx_a.get(key, [])
            b_recs = idx_b.get(key, [])

            if a_recs and b_recs:
                if len(a_recs) > config.max_group_size or len(b_recs) > config.max_group_size:
                    raise ProcessingError(
                        f"Reconciliation candidate group ({len(a_recs)}:{len(b_recs)}) exceeded "
                        f"max_group_size ({config.max_group_size}).",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
                grp, grp_excs = _evaluate_group(a_recs, b_recs, config)
                groups.append(grp)
                exceptions.extend(grp_excs)
            elif a_recs:
                residual_a.extend(a_recs)
            else:
                residual_b.extend(b_recs)

        # Optional blocked partial-field match on unmatched residuals (MULTI_FIELD only).
        used_res_a: set[str] = set()
        used_res_b: set[str] = set()
        if (
            config.strategy is ReconciliationStrategy.MULTI_FIELD
            and config.partial_match_min_fields is not None
            and len(config.match_fields_a) > 1
            and residual_a
            and residual_b
        ):
            # Block by first field to avoid O(N*M) Cartesian scan.
            block_b: dict[str, list[SourceRecord]] = {}
            for rb in residual_b:
                first_b = _normalise_key_part(
                    rb.values.get(config.match_fields_b[0], ""), config.match_fields_b[0], config
                )
                if first_b != _NULL_SENTINEL:
                    block_b.setdefault(first_b, []).append(rb)

            for ra in residual_a:
                first_a = _normalise_key_part(
                    ra.values.get(config.match_fields_a[0], ""), config.match_fields_a[0], config
                )
                candidates = block_b.get(first_a, [])
                matched_b: list[SourceRecord] = []
                matched_field_names: tuple[str, ...] = ()
                for rb in candidates:
                    if rb.record_id in used_res_b:
                        continue
                    agreed = tuple(
                        fa
                        for fa, fb in zip(
                            config.match_fields_a, config.match_fields_b, strict=True
                        )
                        if _normalise_key_part(ra.values.get(fa, ""), fa, config)
                        == _normalise_key_part(rb.values.get(fb, ""), fb, config)
                        and _normalise_key_part(ra.values.get(fa, ""), fa, config)
                        != _NULL_SENTINEL
                    )
                    if len(agreed) >= config.partial_match_min_fields:
                        matched_b.append(rb)
                        matched_field_names = agreed
                if len(matched_b) == 1:
                    rb = matched_b[0]
                    used_res_a.add(ra.record_id)
                    used_res_b.add(rb.record_id)
                    gid = _group_id(config.rule_id, [ra.record_id], [rb.record_id])
                    groups.append(
                        ReconciliationGroup(
                            group_id=gid,
                            status=MatchStatus.PARTIAL_MATCH,
                            relationship_type=config.relationship_type,
                            source_a_record_ids=(ra.record_id,),
                            source_b_record_ids=(rb.record_id,),
                            matched_fields=matched_field_names,
                            total_a=ra.values.get(config.amount_field_a)
                            if config.amount_field_a
                            else None,
                            total_b=rb.values.get(config.amount_field_b)
                            if config.amount_field_b
                            else None,
                            variance=None,
                            currency_a=None,
                            currency_b=None,
                            fx_applied=False,
                            date_delta_days=None,
                            evidence=(
                                f"Partial match on {len(matched_field_names)}/"
                                f"{len(config.match_fields_a)} configured field(s): "
                                f"{', '.join(matched_field_names)}.",
                            ),
                            rule_id=config.rule_id,
                            rule_version=config.rule_version,
                            review_status=ReviewStatus.REVIEW_REQUIRED,
                        )
                    )
                elif len(matched_b) > 1:
                    used_res_a.add(ra.record_id)
                    for rb in matched_b:
                        used_res_b.add(rb.record_id)
                    b_ids = tuple(rb.record_id for rb in matched_b)
                    gid = _group_id(config.rule_id, [ra.record_id], b_ids)
                    groups.append(
                        ReconciliationGroup(
                            group_id=gid,
                            status=MatchStatus.AMBIGUOUS_MATCH,
                            relationship_type=config.relationship_type,
                            source_a_record_ids=(ra.record_id,),
                            source_b_record_ids=b_ids,
                            matched_fields=matched_field_names,
                            total_a=None,
                            total_b=None,
                            variance=None,
                            currency_a=None,
                            currency_b=None,
                            fx_applied=False,
                            date_delta_days=None,
                            evidence=(
                                f"Multiple ({len(matched_b)}) partial-match candidates found.",
                            ),
                            rule_id=config.rule_id,
                            rule_version=config.rule_version,
                            review_status=ReviewStatus.REVIEW_REQUIRED,
                        )
                    )

        unmatched_a = [r for r in residual_a if r.record_id not in used_res_a]
        unmatched_b = [r for r in residual_b if r.record_id not in used_res_b]
        for rec in unmatched_a:
            gid = _group_id(config.rule_id, [rec.record_id], [])
            groups.append(
                ReconciliationGroup(
                    group_id=gid,
                    status=MatchStatus.UNMATCHED_SOURCE_A,
                    relationship_type=config.relationship_type,
                    source_a_record_ids=(rec.record_id,),
                    source_b_record_ids=(),
                    matched_fields=(),
                    total_a=rec.values.get(config.amount_field_a)
                    if config.amount_field_a
                    else None,
                    total_b=None,
                    variance=None,
                    currency_a=None,
                    currency_b=None,
                    fx_applied=False,
                    date_delta_days=None,
                    evidence=("No matching record found in Source B.",),
                    rule_id=config.rule_id,
                    rule_version=config.rule_version,
                    review_status=ReviewStatus.AUTO_CLASSIFIED,
                )
            )
        for rec in unmatched_b:
            gid = _group_id(config.rule_id, [], [rec.record_id])
            groups.append(
                ReconciliationGroup(
                    group_id=gid,
                    status=MatchStatus.UNMATCHED_SOURCE_B,
                    relationship_type=config.relationship_type,
                    source_a_record_ids=(),
                    source_b_record_ids=(rec.record_id,),
                    matched_fields=(),
                    total_a=None,
                    total_b=rec.values.get(config.amount_field_b)
                    if config.amount_field_b
                    else None,
                    variance=None,
                    currency_a=None,
                    currency_b=None,
                    fx_applied=False,
                    date_delta_days=None,
                    evidence=("No matching record found in Source A.",),
                    rule_id=config.rule_id,
                    rule_version=config.rule_version,
                    review_status=ReviewStatus.AUTO_CLASSIFIED,
                )
            )
    finally:
        peak_bytes: int | None = None
        if owns_trace:
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()

    # Exact record conservation check across BOTH datasets (zero silent loss!).
    seen_out_a = {rid for g in groups for rid in g.source_a_record_ids}
    seen_out_b = {rid for g in groups for rid in g.source_b_record_ids}
    reconciled = (seen_out_a == {r.record_id for r in ordered_a}) and (
        seen_out_b == {r.record_id for r in ordered_b}
    )

    needs_review = any(g.review_status is ReviewStatus.REVIEW_REQUIRED for g in groups)
    has_unmatched = bool(unmatched_a or unmatched_b)
    if needs_review:
        quality = QualityStatus.REVIEW_REQUIRED
    elif has_unmatched or any(g.status is MatchStatus.MATCHED_WITH_VARIANCE for g in groups):
        quality = QualityStatus.PASS_WITH_WARNINGS
    else:
        quality = QualityStatus.PASS

    duration_ms = int((time.monotonic() - start) * 1000)
    _logger.info(
        "Reconciliation completed",
        extra=LogContext(
            component="data_processing.reconciliation",
            job_id=resolved_job.value,
            execution_id=resolved_exec.value,
            stage="reconciliation",
        ).to_extra(
            source_a=len(ordered_a),
            source_b=len(ordered_b),
            groups=len(groups),
            unmatched_a=len(unmatched_a),
            unmatched_b=len(unmatched_b),
            duration_ms=duration_ms,
        ),
    )
    if completed_fingerprints is not None:
        completed_fingerprints.add(idem_fp)

    return ReconciliationResult(
        job_id=resolved_job,
        execution_id=resolved_exec,
        idempotency_fingerprint=idem_fp,
        config_fingerprint=cfg_fp,
        rule_id=config.rule_id,
        rule_version=config.rule_version,
        source_a_count=len(ordered_a),
        source_b_count=len(ordered_b),
        groups=tuple(groups),
        unmatched_source_a=tuple(unmatched_a),
        unmatched_source_b=tuple(unmatched_b),
        exceptions=tuple(exceptions),
        quality_status=quality,
        reconciliation_ok=reconciled,
        duration_ms=duration_ms,
        peak_memory_bytes=peak_bytes,
    )
