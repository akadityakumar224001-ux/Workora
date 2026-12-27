"""Deterministic, auditable deduplication engine (Milestone E6)."""

from __future__ import annotations

import csv
import hashlib
import re
import time
import tracemalloc
from collections.abc import Callable, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from pathlib import Path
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
    DeduplicationConfig,
    DeduplicationResult,
    DerivedMergedRecord,
    Disposition,
    DuplicateClassification,
    DuplicateGroup,
    E6ExceptionRecord,
    NullPolicy,
    ReviewStatus,
    SourceRecord,
    SurvivorshipCriterion,
)
from workora_engine.services.data_processing.e6_config import validate_deduplication_config

_logger = get_logger("services.data_processing.deduplication")
_WS_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
_NULL_SENTINEL: Final[str] = "\x00__WORKORA_NULL__\x00"


def load_source_records_from_csv(
    path: Path,
    *,
    source_dataset_id: str,
    source_file_id: str = "",
    source_worksheet: str = "",
    record_id_prefix: str | None = None,
) -> tuple[SourceRecord, ...]:
    """Load a CSV (including E5 consolidated CSV) into immutable SourceRecords with lineage."""
    prefix = record_id_prefix or source_dataset_id
    records: list[SourceRecord] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return ()
        for row_num, row in enumerate(reader, start=2):
            cleaned = {k: (v if v is not None else "") for k, v in row.items() if k is not None}
            file_id = cleaned.get("_source_file_id", "") or source_file_id or source_dataset_id
            ws = cleaned.get("_source_worksheet", "") or source_worksheet
            src_row_raw = cleaned.get("_source_row_number", "")
            src_row = int(src_row_raw) if src_row_raw.isdigit() else row_num
            exec_id = cleaned.get("_execution_id", "")
            records.append(
                SourceRecord(
                    record_id=f"{prefix}:r{row_num}",
                    source_dataset_id=source_dataset_id,
                    source_file_id=file_id,
                    source_worksheet=ws,
                    source_row_number=src_row,
                    values=cleaned,
                    lineage_execution_id=exec_id,
                )
            )
    return tuple(records)


def _normalise_value(
    raw: str,
    *,
    field_name: str,
    config: DeduplicationConfig,
) -> str:
    text = raw
    if config.trim_whitespace:
        text = text.strip()
    if config.collapse_whitespace:
        text = _WS_RE.sub(" ", text)
    if text == "":
        return _NULL_SENTINEL

    # Preserve leading zeros and exact case/shape on identifiers unless case-folding requested.
    if field_name in config.identifier_fields:
        return text if config.case_sensitive else text.casefold()

    if field_name in config.numeric_fields:
        cleaned = text.replace(",", "")
        try:
            dec = Decimal(cleaned)
            if dec.is_finite():
                return format(dec.normalize(), "f")
        except InvalidOperation:
            pass

    if field_name in config.date_fields:
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            pass

    return text if config.case_sensitive else text.casefold()


def _source_ref(rec: SourceRecord) -> str:
    ws_part = f":{rec.source_worksheet}" if rec.source_worksheet else ""
    return f"{rec.source_file_id}{ws_part}#row{rec.source_row_number}"


def _deterministic_group_id(prefix: str, rule_id: str, record_ids: Sequence[str]) -> str:
    digest = canonical_sha256({"rule_id": rule_id, "record_ids": sorted(record_ids)})
    return f"{prefix}_{digest[:16]}"


def _exact_comparison_columns(
    records: Sequence[SourceRecord],
    config: DeduplicationConfig,
) -> tuple[str, ...]:
    if config.exact_match_columns:
        return tuple(config.exact_match_columns)
    ignored = set(config.ignore_columns)
    all_cols = sorted({col for rec in records for col in rec.values if col not in ignored})
    return tuple(all_cols)


def _validate_records_and_columns(
    records: Sequence[SourceRecord],
    config: DeduplicationConfig,
) -> None:
    seen_ids: set[str] = set()
    available_cols: set[str] = set()
    for rec in records:
        if rec.record_id in seen_ids:
            raise DataError(
                f"Duplicate source record_id detected: '{rec.record_id}'.",
                code=ErrorCode.DUPLICATE_SOURCE_ID,
                customer_message="Input dataset contains duplicate internal record identifiers.",
            )
        seen_ids.add(rec.record_id)
        available_cols.update(rec.values.keys())

    if not records:
        return

    required_refs = (
        set(config.exact_match_columns)
        | set(config.business_key_fields)
        | set(config.conflict_check_fields)
        | set(config.legitimate_repeat_fields)
        | (set(config.fuzzy_fields) if config.fuzzy_enabled else set())
        | (set(config.blocking_fields) if config.fuzzy_enabled else set())
    )
    missing = sorted(required_refs - available_cols)
    if missing:
        raise InputError(
            f"Deduplication config references missing column(s): {', '.join(missing)}",
            code=ErrorCode.MISSING_REQUIRED_COLUMNS,
            customer_message="One or more configured deduplication columns are missing.",
        )


def _row_hash(rec: SourceRecord, cols: Sequence[str], config: DeduplicationConfig) -> str | None:
    tokens: list[str] = []
    for col in cols:
        norm = _normalise_value(rec.values.get(col, ""), field_name=col, config=config)
        if norm == _NULL_SENTINEL:
            if config.null_policy is NullPolicy.EXCLUDE_FROM_MATCH:
                return None
            if config.null_policy is NullPolicy.DISTINCT:
                norm = f"__NULL_UNIQUE_{rec.record_id}_{col}__"
        tokens.append(f"{col}={norm}")
    payload = "\x1f".join(tokens).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _business_key(
    rec: SourceRecord, key_fields: Sequence[str], config: DeduplicationConfig
) -> tuple[str, ...] | None:
    parts: list[str] = []
    for col in key_fields:
        norm = _normalise_value(rec.values.get(col, ""), field_name=col, config=config)
        if norm == _NULL_SENTINEL:
            if config.null_policy is NullPolicy.EXCLUDE_FROM_MATCH:
                return None
            if config.null_policy is NullPolicy.DISTINCT:
                return None
            norm = "__NULL_EQ__"
        parts.append(norm)
    return tuple(parts)


def _differing_fields(
    recs: Sequence[SourceRecord],
    fields: Sequence[str],
    config: DeduplicationConfig,
) -> tuple[str, ...]:
    diffs: list[str] = []
    for col in fields:
        vals = {
            _normalise_value(r.values.get(col, ""), field_name=col, config=config) for r in recs
        }
        if len(vals) > 1:
            diffs.append(col)
    return tuple(diffs)


def _parse_sortable_timestamp(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return datetime.fromisoformat(iso)
    except ValueError:
        try:
            d = date.fromisoformat(text)
            return datetime(d.year, d.month, d.day)
        except ValueError:
            return None


def _select_survivor(
    recs: Sequence[SourceRecord],
    config: DeduplicationConfig,
) -> tuple[SourceRecord | None, str]:
    """Select surviving record using explicit survivorship criteria only."""
    rule = config.survivorship
    if not rule.criteria:
        return None, "no_survivorship_rule_configured"

    candidates = list(recs)
    applied: list[str] = []

    for criterion in rule.criteria:
        if len(candidates) == 1:
            break
        if criterion is SurvivorshipCriterion.SOURCE_PRIORITY:
            best = min(
                rule.source_priority_map.get(c.source_dataset_id, 10_000) for c in candidates
            )
            candidates = [
                c
                for c in candidates
                if rule.source_priority_map.get(c.source_dataset_id, 10_000) == best
            ]
            applied.append("SOURCE_PRIORITY")
        elif criterion is SurvivorshipCriterion.LATEST_TIMESTAMP and rule.timestamp_field:
            scored: list[tuple[SourceRecord, datetime]] = []
            for c in candidates:
                ts = _parse_sortable_timestamp(c.values.get(rule.timestamp_field, ""))
                if ts is not None:
                    scored.append((c, ts))
            if scored:
                latest = max(ts for _c, ts in scored)
                candidates = [c for c, ts in scored if ts == latest]
                applied.append("LATEST_TIMESTAMP")
        elif criterion is SurvivorshipCriterion.COMPLETENESS:
            ignored = set(config.ignore_columns)
            scores = [
                sum(1 for k, v in c.values.items() if k not in ignored and v.strip() != "")
                for c in candidates
            ]
            best_score = max(scores)
            candidates = [c for c, s in zip(candidates, scores, strict=True) if s == best_score]
            applied.append("COMPLETENESS")
        elif criterion is SurvivorshipCriterion.DATA_QUALITY:
            best_q = max(c.quality_score for c in candidates)
            candidates = [c for c in candidates if c.quality_score == best_q]
            applied.append("DATA_QUALITY")
        elif (
            criterion is SurvivorshipCriterion.EXPLICIT_BUSINESS_PRIORITY
            and rule.business_priority_field
            and rule.business_priority_order
        ):
            rank_map = {val.casefold(): i for i, val in enumerate(rule.business_priority_order)}
            best_rank = min(
                rank_map.get(c.values.get(rule.business_priority_field, "").strip().casefold(), 999)
                for c in candidates
            )
            candidates = [
                c
                for c in candidates
                if rank_map.get(
                    c.values.get(rule.business_priority_field, "").strip().casefold(), 999
                )
                == best_rank
            ]
            applied.append("EXPLICIT_BUSINESS_PRIORITY")

    if len(candidates) == 1:
        return candidates[0], f"selected_by:{','.join(applied)}"
    if rule.require_review_on_tie:
        return None, f"tie_requires_review:{','.join(applied)}"
    # Explicit non-tie-review fallback: deterministic lexicographical record_id order.
    winner = min(candidates, key=lambda c: c.record_id)
    return winner, f"deterministic_tie_break:{','.join(applied)}"


def _string_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    toks_a = set(a.split())
    toks_b = set(b.split())
    jaccard = len(toks_a & toks_b) / len(toks_a | toks_b) if (toks_a or toks_b) else 0.0
    seq = SequenceMatcher(None, a, b).ratio()
    return round(0.4 * jaccard + 0.6 * seq, 4)


def _blocking_key(rec: SourceRecord, config: DeduplicationConfig) -> str:
    if config.blocking_fields:
        return "\x1f".join(
            _normalise_value(rec.values.get(col, ""), field_name=col, config=config)
            for col in config.blocking_fields
        )
    parts: list[str] = []
    for col in config.fuzzy_fields:
        norm = _normalise_value(rec.values.get(col, ""), field_name=col, config=config)
        if norm == _NULL_SENTINEL:
            parts.append("")
        else:
            parts.append(norm[: config.blocking_prefix_length])
    return "\x1f".join(parts)


def deduplicate_records(
    records: Sequence[SourceRecord],
    config: DeduplicationConfig,
    *,
    job_id: JobId | None = None,
    execution_id: ExecutionId | None = None,
    completed_fingerprints: set[str] | None = None,
    cancellation_check: Callable[[], bool] | None = None,
) -> DeduplicationResult:
    """Detect exact, key, conflict, repeat, and probable duplicates deterministically."""
    validate_deduplication_config(config)
    _validate_records_and_columns(records, config)

    resolved_job = job_id if job_id is not None else JobId.generate()
    resolved_exec = execution_id if execution_id is not None else ExecutionId.generate()
    cfg_fp = config.config_fingerprint()
    ordered_recs = tuple(sorted(records, key=lambda r: r.record_id))
    rec_by_id = {r.record_id: r for r in ordered_recs}
    input_hash = canonical_sha256(
        [(r.record_id, r.source_file_id, r.source_row_number) for r in ordered_recs]
    )
    idem_fp = canonical_sha256(
        {
            "config_fingerprint": cfg_fp,
            "input_hash": input_hash,
            "pipeline_version": config.pipeline_version,
        }
    )

    if (
        config.enforce_idempotency
        and completed_fingerprints is not None
        and idem_fp in completed_fingerprints
    ):
        return DeduplicationResult(
            job_id=resolved_job,
            execution_id=resolved_exec,
            idempotency_fingerprint=idem_fp,
            config_fingerprint=cfg_fp,
            rule_id=config.rule_id,
            rule_version=config.rule_version,
            input_record_count=len(ordered_recs),
            retained_records=(),
            excluded_records=(),
            merged_records=(),
            groups=(),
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

    groups: list[DuplicateGroup] = []
    exceptions: list[E6ExceptionRecord] = []
    excluded_ids: set[str] = set()
    merged_records: list[DerivedMergedRecord] = []
    exact_grouped_ids: set[str] = set()
    compare_cols = _exact_comparison_columns(ordered_recs, config)
    non_lineage_cols = _exact_comparison_columns(
        ordered_recs,
        DeduplicationConfig(ignore_columns=config.ignore_columns),
    )

    try:
        # A. Exact duplicate detection (O(N) hash bucketing).
        if config.exact_match_enabled and compare_cols:
            hash_buckets: dict[str, list[SourceRecord]] = {}
            for rec in ordered_recs:
                if time.monotonic() > deadline:
                    raise ProcessingError(
                        "Deduplication exceeded execution timeout.",
                        code=ErrorCode.TIMEOUT_ERROR,
                    )
                if cancellation_check is not None and cancellation_check():
                    raise InfrastructureError(
                        "Deduplication cancelled by caller.",
                        code=ErrorCode.PROCESS_INTERRUPTED,
                    )
                digest = _row_hash(rec, compare_cols, config)
                if digest is None:
                    continue
                hash_buckets.setdefault(digest, []).append(rec)

            for digest in sorted(hash_buckets.keys()):
                bucket = hash_buckets[digest]
                if len(bucket) < 2:
                    continue
                r_ids = tuple(r.record_id for r in bucket)
                grp_id = _deterministic_group_id("dup_exact", config.rule_id, r_ids)
                exact_grouped_ids.update(r_ids)

                survivor, surv_reason = _select_survivor(bucket, config)
                disposition = Disposition.RETAIN
                review_status = ReviewStatus.AUTO_CLASSIFIED
                disp_reason = "Preserved original exact duplicates by default policy."

                if config.allow_auto_exclude_exact:
                    if survivor is not None:
                        disposition = Disposition.EXCLUDE
                        disp_reason = f"Retained survivor ({surv_reason}); excluded duplicates."
                        for r in bucket:
                            if r.record_id != survivor.record_id:
                                excluded_ids.add(r.record_id)
                    else:
                        disposition = Disposition.REVIEW
                        review_status = ReviewStatus.REVIEW_REQUIRED
                        disp_reason = f"Auto-exclude paused: {surv_reason}."
                elif config.allow_auto_merge_exact:
                    if survivor is not None:
                        disposition = Disposition.MERGE
                        disp_reason = f"Merged into derived record ({surv_reason})."
                        merged_records.append(
                            DerivedMergedRecord(
                                merged_record_id=f"mrg_{grp_id[4:]}",
                                group_id=grp_id,
                                surviving_record_id=survivor.record_id,
                                contributing_record_ids=r_ids,
                                values=dict(survivor.values),
                                rule_id=config.rule_id,
                                rule_version=config.rule_version,
                            )
                        )
                        for r in bucket:
                            if r.record_id != survivor.record_id:
                                excluded_ids.add(r.record_id)
                    else:
                        disposition = Disposition.REVIEW
                        review_status = ReviewStatus.REVIEW_REQUIRED
                        disp_reason = f"Auto-merge paused: {surv_reason}."

                groups.append(
                    DuplicateGroup(
                        group_id=grp_id,
                        classification=DuplicateClassification.EXACT_DUPLICATE,
                        record_ids=r_ids,
                        source_references=tuple(_source_ref(r) for r in bucket),
                        detection_method="exact_sha256_hash",
                        matching_fields=compare_cols,
                        differing_fields=(),
                        evidence=(
                            f"All {len(compare_cols)} compared column(s) matched identically "
                            f"(hash={digest[:12]}).",
                        ),
                        heuristic_similarity_score=None,
                        rule_id=config.rule_id,
                        rule_version=config.rule_version,
                        disposition=disposition,
                        disposition_reason=disp_reason,
                        review_status=review_status,
                        surviving_record_id=survivor.record_id if survivor is not None else None,
                    )
                )

        # B. Business-key duplicate, legitimate repeat, and conflict detection (O(N) indexing).
        if config.business_key_fields:
            key_buckets: dict[tuple[str, ...], list[SourceRecord]] = {}
            for rec in ordered_recs:
                bkey = _business_key(rec, config.business_key_fields, config)
                if bkey is None:
                    grp_id = _deterministic_group_id("dup_nullkey", config.rule_id, [rec.record_id])
                    groups.append(
                        DuplicateGroup(
                            group_id=grp_id,
                            classification=DuplicateClassification.AMBIGUOUS,
                            record_ids=(rec.record_id,),
                            source_references=(_source_ref(rec),),
                            detection_method="business_key_missing_or_null",
                            matching_fields=config.business_key_fields,
                            differing_fields=(),
                            evidence=("Missing or null business key value; cannot deduplicate.",),
                            heuristic_similarity_score=None,
                            rule_id=config.rule_id,
                            rule_version=config.rule_version,
                            disposition=Disposition.REVIEW,
                            disposition_reason="Null/missing business key requires review.",
                            review_status=ReviewStatus.REVIEW_REQUIRED,
                        )
                    )
                    exceptions.append(
                        E6ExceptionRecord(
                            source_reference=_source_ref(rec),
                            group_id=grp_id,
                            error_code=ErrorCode.MISSING_MANDATORY_FIELD,
                            severity=ExceptionSeverity.WARNING,
                            message="Record is missing one or more business-key fields.",
                            recommended_action="Supply the missing key or review manually.",
                        )
                    )
                    continue
                key_buckets.setdefault(bkey, []).append(rec)

            conflict_cols = (
                config.conflict_check_fields
                if config.conflict_check_fields
                else tuple(c for c in non_lineage_cols if c not in config.business_key_fields)
            )

            for bkey in sorted(key_buckets.keys()):
                bucket = key_buckets[bkey]
                if len(bucket) < 2:
                    continue
                r_ids = tuple(r.record_id for r in bucket)
                # Skip if already completely covered by a single exact duplicate group.
                if set(r_ids) <= exact_grouped_ids:
                    unique_hashes = {_row_hash(r, compare_cols, config) for r in bucket}
                    if len(unique_hashes) == 1:
                        continue

                repeat_diffs = (
                    _differing_fields(bucket, config.legitimate_repeat_fields, config)
                    if config.legitimate_repeat_fields
                    else ()
                )
                conflict_scope = tuple(
                    c for c in conflict_cols if c not in set(config.legitimate_repeat_fields)
                )
                conflicts = _differing_fields(bucket, conflict_scope, config)
                grp_id = _deterministic_group_id("dup_bkey", config.rule_id, r_ids)

                if conflicts:
                    classification = DuplicateClassification.CONFLICTING_DUPLICATE
                    disposition = Disposition.REVIEW
                    review_status = ReviewStatus.REVIEW_REQUIRED
                    reason = (
                        f"Shared business key with conflicting values in: {', '.join(conflicts)}."
                    )
                    exceptions.append(
                        E6ExceptionRecord(
                            source_reference=_source_ref(bucket[0]),
                            group_id=grp_id,
                            error_code=ErrorCode.CONFLICTING_RECORDS,
                            severity=ExceptionSeverity.ERROR,
                            message=reason,
                            recommended_action="Investigate conflicting records before resolution.",
                        )
                    )
                elif repeat_diffs:
                    classification = DuplicateClassification.LEGITIMATE_REPEAT
                    disposition = Disposition.RETAIN
                    review_status = ReviewStatus.AUTO_CLASSIFIED
                    reason = (
                        "Shared business key distinguished by repeat field(s): "
                        f"{', '.join(repeat_diffs)}."
                    )
                else:
                    classification = DuplicateClassification.BUSINESS_KEY_DUPLICATE
                    disposition = Disposition.RETAIN
                    review_status = ReviewStatus.REVIEW_REQUIRED
                    reason = "Shared business key across records; retained for review."

                groups.append(
                    DuplicateGroup(
                        group_id=grp_id,
                        classification=classification,
                        record_ids=r_ids,
                        source_references=tuple(_source_ref(r) for r in bucket),
                        detection_method="business_key_index",
                        matching_fields=config.business_key_fields,
                        differing_fields=conflicts or repeat_diffs,
                        evidence=(reason,),
                        heuristic_similarity_score=None,
                        rule_id=config.rule_id,
                        rule_version=config.rule_version,
                        disposition=disposition,
                        disposition_reason=reason,
                        review_status=review_status,
                    )
                )

        # C. Blocked fuzzy probable duplicate detection (never auto-deletes or merges!).
        if config.fuzzy_enabled and config.fuzzy_fields:
            blocks: dict[str, list[SourceRecord]] = {}
            for rec in ordered_recs:
                block_key = _blocking_key(rec, config)
                if not block_key.replace("\x1f", ""):
                    continue
                blocks.setdefault(block_key, []).append(rec)

            for block_key in sorted(blocks.keys()):
                bucket = blocks[block_key]
                if len(bucket) < 2:
                    continue
                if len(bucket) > config.max_candidate_group_size:
                    exceptions.append(
                        E6ExceptionRecord(
                            source_reference=_source_ref(bucket[0]),
                            group_id=None,
                            error_code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                            severity=ExceptionSeverity.WARNING,
                            message=(
                                f"Fuzzy candidate block size ({len(bucket)}) exceeded "
                                f"max_candidate_group_size ({config.max_candidate_group_size}); "
                                "skipped to prevent quadratic slowdown."
                            ),
                            recommended_action="Add stricter blocking_fields for fuzzy matching.",
                        )
                    )
                    continue

                # Union-Find clusters for deterministic probable-duplicate groups.
                parent: dict[str, str] = {r.record_id: r.record_id for r in bucket}
                pair_scores: dict[tuple[str, str], float] = {}

                def find(x: str) -> str:
                    while parent[x] != x:
                        parent[x] = parent[parent[x]]
                        x = parent[x]
                    return x

                def union(a: str, b: str) -> None:
                    ra, rb = find(a), find(b)
                    if ra != rb:
                        if ra < rb:
                            parent[rb] = ra
                        else:
                            parent[ra] = rb

                for i in range(len(bucket)):
                    for j in range(i + 1, len(bucket)):
                        if time.monotonic() > deadline:
                            raise ProcessingError(
                                "Fuzzy deduplication exceeded timeout.",
                                code=ErrorCode.TIMEOUT_ERROR,
                            )
                        r1, r2 = bucket[i], bucket[j]
                        if r1.record_id in exact_grouped_ids and r2.record_id in exact_grouped_ids:
                            # Skip pairs already grouped identically.
                            h1 = _row_hash(r1, compare_cols, config)
                            h2 = _row_hash(r2, compare_cols, config)
                            if h1 is not None and h1 == h2:
                                continue
                        field_scores = [
                            _string_similarity(
                                _normalise_value(
                                    r1.values.get(col, ""), field_name=col, config=config
                                ),
                                _normalise_value(
                                    r2.values.get(col, ""), field_name=col, config=config
                                ),
                            )
                            for col in config.fuzzy_fields
                        ]
                        avg_score = round(sum(field_scores) / len(field_scores), 4)
                        if avg_score >= config.fuzzy_similarity_threshold:
                            union(r1.record_id, r2.record_id)
                            pair_scores[(r1.record_id, r2.record_id)] = avg_score

                clusters: dict[str, list[str]] = {}
                for r in bucket:
                    clusters.setdefault(find(r.record_id), []).append(r.record_id)

                for root_id in sorted(clusters.keys()):
                    members = tuple(sorted(clusters[root_id]))
                    if len(members) < 2:
                        continue
                    scores_in_grp = [
                        s
                        for (a, b), s in pair_scores.items()
                        if a in members and b in members
                    ]
                    min_score = min(scores_in_grp) if scores_in_grp else 0.0
                    member_recs = [rec_by_id[mid] for mid in members]
                    diffs = _differing_fields(member_recs, non_lineage_cols, config)
                    grp_id = _deterministic_group_id("dup_prob", config.rule_id, members)
                    groups.append(
                        DuplicateGroup(
                            group_id=grp_id,
                            classification=DuplicateClassification.PROBABLE_DUPLICATE,
                            record_ids=members,
                            source_references=tuple(_source_ref(r) for r in member_recs),
                            detection_method="blocked_token_sequence_similarity",
                            matching_fields=config.fuzzy_fields,
                            differing_fields=diffs,
                            evidence=(
                                f"Heuristic similarity {min_score:.4f} >= threshold "
                                f"{config.fuzzy_similarity_threshold:.2f} "
                                "(NOT a calibrated probability).",
                            ),
                            heuristic_similarity_score=min_score,
                            rule_id=config.rule_id,
                            rule_version=config.rule_version,
                            disposition=Disposition.REVIEW,
                            disposition_reason=(
                                "Fuzzy match strictly requires human review; never auto-removed."
                            ),
                            review_status=ReviewStatus.REVIEW_REQUIRED,
                        )
                    )
    finally:
        peak_bytes: int | None = None
        if owns_trace:
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()

    retained = tuple(r for r in ordered_recs if r.record_id not in excluded_ids)
    excluded = tuple(r for r in ordered_recs if r.record_id in excluded_ids)
    reconciled = len(ordered_recs) == len(retained) + len(excluded)

    has_conflicts = any(
        g.classification is DuplicateClassification.CONFLICTING_DUPLICATE for g in groups
    )
    has_review = any(g.review_status is ReviewStatus.REVIEW_REQUIRED for g in groups)
    if has_conflicts or has_review:
        quality = QualityStatus.REVIEW_REQUIRED
    elif groups or exceptions:
        quality = QualityStatus.PASS_WITH_WARNINGS
    else:
        quality = QualityStatus.PASS

    duration_ms = int((time.monotonic() - start) * 1000)
    _logger.info(
        "Deduplication completed",
        extra=LogContext(
            component="data_processing.deduplication",
            job_id=resolved_job.value,
            execution_id=resolved_exec.value,
            stage="deduplication",
        ).to_extra(
            input_records=len(ordered_recs),
            groups=len(groups),
            excluded=len(excluded),
            duration_ms=duration_ms,
        ),
    )
    if completed_fingerprints is not None:
        completed_fingerprints.add(idem_fp)

    return DeduplicationResult(
        job_id=resolved_job,
        execution_id=resolved_exec,
        idempotency_fingerprint=idem_fp,
        config_fingerprint=cfg_fp,
        rule_id=config.rule_id,
        rule_version=config.rule_version,
        input_record_count=len(ordered_recs),
        retained_records=retained,
        excluded_records=excluded,
        merged_records=tuple(merged_records),
        groups=tuple(groups),
        exceptions=tuple(exceptions),
        quality_status=quality,
        reconciliation_ok=reconciled,
        duration_ms=duration_ms,
        peak_memory_bytes=peak_bytes,
    )
