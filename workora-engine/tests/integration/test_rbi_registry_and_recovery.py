"""Integration tests for RBI-1 datasets, versioning, integrity, retries, backup & recovery."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, SecurityError
from workora_engine.core.status import JobStatus
from workora_engine.operations.backup import create_metadata_backup
from workora_engine.services.reporting import (
    DatasetStatus,
    RbiIngestionConfig,
    ReportingIngestionService,
    ReportingPeriod,
    ReportingSourceRegistry,
    SourceBusinessContext,
    SourceInputSpec,
    SourceProcessingStatus,
    SourceSubmissionKind,
    SourceValidationStatus,
    VersionIntent,
)
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _setup(tmp_path: Path, cfg: RbiIngestionConfig | None = None) -> tuple[
    TenantScopedStorageBackend, ReportingIngestionService
]:
    storage = TenantScopedStorageBackend(tmp_path / "ws", _P181_CTX)
    return storage, ReportingIngestionService(storage, config=cfg, tenant_context=_P181_CTX)


def test_all_six_submission_kinds_and_version_lineage(tmp_path: Path) -> None:
    storage, svc = _setup(tmp_path)
    p_jan = tmp_path / "sales.csv"
    p_jan.write_text("id,amt\n1,100\n", encoding="utf-8")

    # 1. Initial submission into logical dataset.
    r1 = svc.ingest_sources(
        [
            SourceInputSpec(
                path=p_jan,
                dataset_name="Monthly Sales",
                business_context=SourceBusinessContext(
                    source_system="ERP",
                    reporting_period=ReportingPeriod(
                        "2026-01", date(2026, 1, 1), date(2026, 1, 31)
                    ),
                ),
            )
        ]
    )
    s1 = r1.sources[0]
    ds_id = s1.dataset_id
    assert ds_id is not None
    assert s1.submission_kind is SourceSubmissionKind.INITIAL
    assert s1.source_version == 1

    # 2. Identical file submitted again -> DUPLICATE_SUBMISSION (no duplicate bytes stored).
    r_dup = svc.ingest_sources(
        [SourceInputSpec(path=p_jan, dataset_id=ds_id)]
    )
    s_dup = r_dup.sources[0]
    assert s_dup.submission_kind is SourceSubmissionKind.DUPLICATE_SUBMISSION
    assert s_dup.validation_status is SourceValidationStatus.DUPLICATE_SUBMISSION
    assert s_dup.duplicate_of_source_id == s1.source_id
    assert s_dup.storage_key is None
    # Reading via duplicate ID transparently resolves canonical source!
    dup_rows = [r for c in svc.open_source_records(s_dup.source_id) for r in c.rows]
    assert dup_rows == [{"id": "1", "amt": "100"}]

    # 3. New reporting period.
    p_feb = tmp_path / "sales_feb.csv"
    p_feb.write_text("id,amt\n2,200\n", encoding="utf-8")
    r_feb = svc.ingest_sources(
        [
            SourceInputSpec(
                path=p_feb,
                dataset_id=ds_id,
                business_context=SourceBusinessContext(
                    reporting_period=ReportingPeriod(
                        "2026-02", date(2026, 2, 1), date(2026, 2, 28)
                    ),
                ),
            )
        ]
    )
    assert r_feb.sources[0].submission_kind is SourceSubmissionKind.NEW_PERIOD
    assert r_feb.sources[0].source_version == 2

    # 4. Additional file in same period.
    p_jan_b = tmp_path / "sales_jan_region_b.csv"
    p_jan_b.write_text("id,amt\n3,300\n", encoding="utf-8")
    r_add = svc.ingest_sources(
        [
            SourceInputSpec(
                path=p_jan_b,
                dataset_id=ds_id,
                business_context=SourceBusinessContext(
                    reporting_period=ReportingPeriod("2026-01"),
                ),
            )
        ]
    )
    assert r_add.sources[0].submission_kind is SourceSubmissionKind.ADDITIONAL_FILE
    assert r_add.sources[0].source_version == 3

    # 5. Correction linked to s1.
    p_jan_corr = tmp_path / "sales_jan_corr.csv"
    p_jan_corr.write_text("id,amt\n1,110\n", encoding="utf-8")
    r_corr = svc.ingest_sources(
        [
            SourceInputSpec(
                path=p_jan_corr,
                dataset_id=ds_id,
                version_intent=VersionIntent.CORRECT,
                parent_source_id=s1.source_id,
            )
        ]
    )
    s_corr = r_corr.sources[0]
    assert s_corr.submission_kind is SourceSubmissionKind.CORRECTION
    assert s_corr.parent_source_id == s1.source_id
    assert s_corr.source_version == 4

    # 6. Replacement supersedes s1 WITHOUT deleting original bytes.
    p_jan_rep = tmp_path / "sales_jan_final.csv"
    p_jan_rep.write_text("id,amt\n1,120\n", encoding="utf-8")
    r_rep = svc.ingest_sources(
        [
            SourceInputSpec(
                path=p_jan_rep,
                dataset_id=ds_id,
                version_intent=VersionIntent.REPLACE,
                replaces_source_id=s1.source_id,
            )
        ]
    )
    s_rep = r_rep.sources[0]
    assert s_rep.submission_kind is SourceSubmissionKind.REPLACEMENT
    assert svc.get_source(s1.source_id).processing_status is SourceProcessingStatus.SUPERSEDED
    assert svc.verify_source_integrity(s1.source_id).intact is True
    chain = svc.get_version_history(s_rep.source_id)
    assert [c.source_id for c in chain] == [s1.source_id, s_rep.source_id]

    # 7. Unrelated file with identical filename ('sales.csv') and different content.
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    p_unrelated = other_dir / "sales.csv"
    p_unrelated.write_text("sku,qty\nX,9\n", encoding="utf-8")
    r_unrel = svc.ingest_sources([SourceInputSpec(path=p_unrelated)])
    assert r_unrel.sources[0].submission_kind is SourceSubmissionKind.UNRELATED_SAME_FILENAME
    assert r_unrel.sources[0].validation_status is SourceValidationStatus.ACCEPTED_WITH_WARNINGS

    # Conflicting version intent without parent fails cleanly.
    r_conf = svc.ingest_sources(
        [SourceInputSpec(path=p_unrelated, dataset_id=ds_id, version_intent=VersionIntent.REPLACE)]
    )
    assert r_conf.sources[0].validation_issues[0].error_code is ErrorCode.CONFLICTING_SOURCE_VERSION

    # Registry reloads identically from disk & E10 backup captures registry/reporting_sources/.
    reloaded = ReportingSourceRegistry(persist_dir=storage.root_dir, context=_P181_CTX)
    ds_reloaded = reloaded.get_dataset(ds_id)
    assert ds_reloaded.status is DatasetStatus.PARTIAL  # conflict rejected row recorded
    assert ds_reloaded.latest_version == 5
    bkp = create_metadata_backup(storage.root_dir, tmp_path / "backups")
    assert bkp.verified is True
    assert bkp.file_count >= 1


def test_idempotency_snapshot_tamper_detection_and_retention(tmp_path: Path) -> None:
    storage, svc = _setup(tmp_path, cfg=RbiIngestionConfig(retention_days=7))
    f1 = tmp_path / "cust.csv"
    f1.write_text("cid,name\nC01,Alice\n", encoding="utf-8")
    r1 = svc.ingest_sources([SourceInputSpec(path=f1)], idempotency_key="job-jan-001")
    r2 = svc.ingest_sources([SourceInputSpec(path=f1)], idempotency_key="job-jan-001")
    assert r2.execution.reused_from_execution_id == r1.execution.execution_id
    assert r2.sources[0].source_id == r1.sources[0].source_id

    assert r1.snapshot is not None
    checks_ok = svc.verify_snapshot_integrity(r1.snapshot.snapshot_id)
    assert len(checks_ok) == 1 and checks_ok[0].intact is True

    # Tamper stored bytes and verify both check and streaming read detect HASH_MISMATCH.
    src_rec = svc.get_source(r1.sources[0].source_id)
    assert src_rec.storage_key is not None
    stored_path = storage.resolve_internal_path(src_rec.storage_key)
    stored_path.write_text("cid,name\nC01,TAMPERED\n", encoding="utf-8")
    check_bad = svc.verify_source_integrity(src_rec.source_id)
    assert check_bad.intact is False
    with pytest.raises(SecurityError) as exc:
        list(svc.open_source_records(src_rec.source_id))
    assert exc.value.code is ErrorCode.HASH_MISMATCH

    # Retention cleanup removes expired bytes while retaining audit record.
    future = datetime.now(tz=UTC) + timedelta(days=30)
    expired_ids = svc.cleanup_expired_sources(as_of=future)
    assert src_rec.source_id in expired_ids
    assert not stored_path.exists()
    after = svc.get_source(src_rec.source_id)
    assert after.processing_status is SourceProcessingStatus.EXPIRED
    assert after.storage_key is None


def test_transient_retry_disk_full_permission_cancel_and_partial_batch(tmp_path: Path) -> None:
    storage, svc = _setup(tmp_path)
    good = tmp_path / "good.csv"
    good.write_text("id,val\n1,10\n", encoding="utf-8")
    bad = tmp_path / "bad.json"
    bad.write_text("{broken", encoding="utf-8")

    # Partial batch: good accepted, bad rejected -> PARTIALLY_COMPLETED.
    r_part = svc.ingest_sources([SourceInputSpec(path=good), SourceInputSpec(path=bad)])
    assert r_part.execution.status is JobStatus.PARTIALLY_COMPLETED
    assert r_part.execution.accepted_count == 1
    assert r_part.execution.rejected_count == 1
    assert r_part.snapshot is not None and len(r_part.snapshot.members) == 1

    # Strict batch (allow_partial_batch=False) -> FAILED, no snapshot.
    _s2, svc_strict = _setup(
        tmp_path / "strict", cfg=RbiIngestionConfig(allow_partial_batch=False)
    )
    r_strict = svc_strict.ingest_sources([SourceInputSpec(path=good), SourceInputSpec(path=bad)])
    assert r_strict.execution.status is JobStatus.FAILED
    assert r_strict.snapshot is None

    # Transient STORAGE_UNAVAILABLE retries and succeeds on attempt 2.
    calls = {"n": 0}
    orig_stage = storage.stage_input_stream

    def flaky_stage(*args: object, **kwargs: object) -> tuple[str, str, int]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise InfrastructureError("transient blip", code=ErrorCode.STORAGE_UNAVAILABLE)
        return orig_stage(*args, **kwargs)  # type: ignore[arg-type]

    with patch.object(storage, "stage_input_stream", side_effect=flaky_stage):
        r_retry = svc.ingest_sources(
            [SourceInputSpec(path=good)], sleep_fn=lambda _d: None
        )
    assert calls["n"] == 2
    assert r_retry.execution.attempt_number == 2
    assert r_retry.sources[0].validation_status is SourceValidationStatus.DUPLICATE_SUBMISSION

    # Non-retryable DISK_FULL stops immediately without retry.
    disk_calls = {"n": 0}

    def full_disk(*_args: object, **_kwargs: object) -> tuple[str, str, int]:
        disk_calls["n"] += 1
        raise InfrastructureError("no space left", code=ErrorCode.DISK_FULL)

    p_new = tmp_path / "new.csv"
    p_new.write_text("a\n99\n", encoding="utf-8")
    with patch.object(storage, "stage_input_stream", side_effect=full_disk):
        r_full = svc.ingest_sources([SourceInputSpec(path=p_new)], sleep_fn=lambda _d: None)
    assert disk_calls["n"] == 1
    assert r_full.sources[0].validation_status is SourceValidationStatus.PROCESSING_FAILED
    assert r_full.sources[0].validation_issues[0].error_code is ErrorCode.DISK_FULL

    # PermissionError surfaces as PERMISSION_DENIED.
    with patch.object(Path, "stat", side_effect=PermissionError("denied")):
        r_perm = svc.ingest_sources([SourceInputSpec(path=p_new)])
    assert r_perm.sources[0].validation_status is SourceValidationStatus.PROCESSING_FAILED
    assert r_perm.sources[0].validation_issues[0].error_code is ErrorCode.PERMISSION_DENIED

    # Cancellation stops cleanly with CANCELLED status.
    r_cancel = svc.ingest_sources([SourceInputSpec(path=p_new)], cancel_check=lambda: True)
    assert r_cancel.execution.status is JobStatus.CANCELLED
    assert r_cancel.execution.cancelled is True
    assert r_cancel.snapshot is None
