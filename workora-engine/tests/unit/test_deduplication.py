"""Unit tests for deterministic duplicate detection, classification, and survivorship."""

import pytest

from workora_engine.core.exceptions import DataError, ErrorCode, InputError, ProcessingError
from workora_engine.services.data_processing import (
    DeduplicationConfig,
    Disposition,
    DuplicateClassification,
    ReviewStatus,
    SourceRecord,
    SurvivorshipCriterion,
    SurvivorshipRule,
    deduplicate_records,
    validate_deduplication_config,
)


def _rec(
    rid: str,
    values: dict[str, str],
    *,
    dataset: str = "ds1",
    file_id: str = "file_1",
    ws: str = "",
    row: int = 2,
    quality: int = 0,
) -> SourceRecord:
    return SourceRecord(
        record_id=rid,
        source_dataset_id=dataset,
        source_file_id=file_id,
        source_worksheet=ws,
        source_row_number=row,
        values=values,
        quality_score=quality,
    )


def test_exact_cross_file_normalised_and_leading_zero_safety() -> None:
    recs = [
        _rec(
            "r1",
            {"vendor_id": "00123", "invoice_no": "INV-1", "amount": "100.00", "name": "Acme Ltd"},
            file_id="f_a",
            row=2,
        ),
        _rec(
            "r2",
            {"vendor_id": "00123", "invoice_no": "inv-1", "amount": "100.0", "name": "  acme ltd "},
            file_id="f_b",
            ws="Sheet2",
            row=5,
        ),
        # Leading zero differs -> MUST NOT match 00123!
        _rec(
            "r3",
            {"vendor_id": "123", "invoice_no": "INV-1", "amount": "100.00", "name": "Acme Ltd"},
            file_id="f_b",
            row=6,
        ),
    ]
    cfg = DeduplicationConfig(
        numeric_fields=("amount",),
        identifier_fields=("vendor_id", "invoice_no"),
        collapse_whitespace=True,
    )
    res = deduplicate_records(recs, cfg)
    assert res.reconciliation_ok is True
    assert len(res.groups) == 1
    grp = res.groups[0]
    assert grp.classification is DuplicateClassification.EXACT_DUPLICATE
    assert grp.record_ids == ("r1", "r2")
    # Default disposition preserves ALL original records!
    assert grp.disposition is Disposition.RETAIN
    assert len(res.retained_records) == 3
    assert len(res.excluded_records) == 0


def test_business_key_conflict_repeat_and_missing_keys() -> None:
    recs = [
        # Conflict: same composite key, different amount.
        _rec("c1", {"vendor_id": "V1", "inv_no": "10", "line_no": "1", "amount": "100.00"}),
        _rec("c2", {"vendor_id": "V1", "inv_no": "10", "line_no": "1", "amount": "120.00"}),
        # Legitimate repeat: same key, different line_no, same amount.
        _rec("l1", {"vendor_id": "V2", "inv_no": "20", "line_no": "1", "amount": "50.00"}),
        _rec("l2", {"vendor_id": "V2", "inv_no": "20", "line_no": "2", "amount": "50.00"}),
        # Missing key -> AMBIGUOUS / REVIEW_REQUIRED.
        _rec("m1", {"vendor_id": "", "inv_no": "30", "line_no": "1", "amount": "10.00"}),
    ]
    cfg = DeduplicationConfig(
        exact_match_enabled=False,
        business_key_fields=("vendor_id", "inv_no"),
        conflict_check_fields=("amount",),
        legitimate_repeat_fields=("line_no",),
        numeric_fields=("amount",),
    )
    res = deduplicate_records(recs, cfg)
    by_class = {g.classification: g for g in res.groups}
    assert DuplicateClassification.CONFLICTING_DUPLICATE in by_class
    assert by_class[DuplicateClassification.CONFLICTING_DUPLICATE].disposition is Disposition.REVIEW
    assert DuplicateClassification.LEGITIMATE_REPEAT in by_class
    assert by_class[DuplicateClassification.LEGITIMATE_REPEAT].disposition is Disposition.RETAIN
    assert DuplicateClassification.AMBIGUOUS in by_class
    assert by_class[DuplicateClassification.AMBIGUOUS].review_status is ReviewStatus.REVIEW_REQUIRED
    assert len(res.retained_records) == 5


def test_fuzzy_probable_duplicate_never_auto_removed_and_hot_block_guard() -> None:
    recs = [
        _rec("p1", {"vendor_id": "V1", "vendor_name": "Acme Corporation Ltd"}),
        _rec("p2", {"vendor_id": "V2", "vendor_name": "Acme Corporaton Ltd"}),
    ]
    cfg = DeduplicationConfig(
        exact_match_enabled=False,
        fuzzy_enabled=True,
        fuzzy_fields=("vendor_name",),
        blocking_prefix_length=3,
        fuzzy_similarity_threshold=0.75,
        allow_auto_exclude_exact=False,
    )
    res = deduplicate_records(recs, cfg)
    assert len(res.groups) == 1
    grp = res.groups[0]
    assert grp.classification is DuplicateClassification.PROBABLE_DUPLICATE
    assert grp.disposition is Disposition.REVIEW
    assert grp.review_status is ReviewStatus.REVIEW_REQUIRED
    assert grp.heuristic_similarity_score is not None
    assert "NOT a calibrated probability" in grp.evidence[0]
    assert len(res.retained_records) == 2

    # Hot block guard skips oversized bucket with RESOURCE_LIMIT_EXCEEDED exception.
    many = [_rec(f"m{i}", {"vendor_name": f"Acme Item {i}"}) for i in range(6)]
    hot_cfg = DeduplicationConfig(
        exact_match_enabled=False,
        fuzzy_enabled=True,
        fuzzy_fields=("vendor_name",),
        blocking_prefix_length=3,
        max_candidate_group_size=3,
    )
    hot_res = deduplicate_records(many, hot_cfg)
    assert any(e.error_code is ErrorCode.RESOURCE_LIMIT_EXCEEDED for e in hot_res.exceptions)


def test_authorised_exclude_merge_survivorship_and_tie_review() -> None:
    recs = [
        _rec("s1", {"id": "1", "val": "same", "ts": "2026-01-01"}, dataset="manual", quality=1),
        _rec("s2", {"id": "1", "val": "same", "ts": "2026-02-01"}, dataset="erp", quality=5),
    ]
    merge_cfg = DeduplicationConfig(
        allow_auto_merge_exact=True,
        ignore_columns=("ts",),
        exact_match_columns=("id", "val"),
        survivorship=SurvivorshipRule(
            criteria=(SurvivorshipCriterion.SOURCE_PRIORITY,),
            source_priority_map={"erp": 1, "manual": 2},
        ),
    )
    res_m = deduplicate_records(recs, merge_cfg)
    assert len(res_m.merged_records) == 1
    assert res_m.merged_records[0].surviving_record_id == "s2"
    assert res_m.merged_records[0].contributing_record_ids == ("s1", "s2")
    assert len(res_m.retained_records) == 1
    assert len(res_m.excluded_records) == 1
    assert res_m.reconciliation_ok is True

    # Equal survivorship tie with require_review_on_tie=True forces REVIEW.
    tie_cfg = DeduplicationConfig(
        allow_auto_exclude_exact=True,
        exact_match_columns=("id", "val"),
        survivorship=SurvivorshipRule(
            criteria=(SurvivorshipCriterion.COMPLETENESS,),
            require_review_on_tie=True,
        ),
    )
    res_tie = deduplicate_records(recs, tie_cfg)
    assert res_tie.groups[0].disposition is Disposition.REVIEW
    assert len(res_tie.excluded_records) == 0


def test_determinism_idempotency_empty_and_invalid_configs() -> None:
    recs = [
        _rec("a", {"k": "1", "v": "x"}),
        _rec("b", {"k": "1", "v": "x"}),
    ]
    cfg = DeduplicationConfig()
    r1 = deduplicate_records(recs, cfg)
    r2 = deduplicate_records(list(reversed(recs)), cfg)
    assert r1.groups[0].group_id == r2.groups[0].group_id
    assert r1.idempotency_fingerprint == r2.idempotency_fingerprint

    seen: set[str] = set()
    first = deduplicate_records(recs, cfg, completed_fingerprints=seen)
    second = deduplicate_records(recs, cfg, completed_fingerprints=seen)
    assert first.skipped_duplicate_execution is False
    assert second.skipped_duplicate_execution is True

    empty = deduplicate_records([], cfg)
    assert empty.reconciliation_ok is True and len(empty.groups) == 0

    with pytest.raises(DataError):
        deduplicate_records([_rec("dup", {"a": "1"}), _rec("dup", {"a": "1"})], cfg)

    with pytest.raises(InputError):
        deduplicate_records(recs, DeduplicationConfig(business_key_fields=("missing_col",)))

    with pytest.raises(ProcessingError):
        validate_deduplication_config(
            DeduplicationConfig(allow_auto_exclude_exact=True, allow_auto_merge_exact=True)
        )
