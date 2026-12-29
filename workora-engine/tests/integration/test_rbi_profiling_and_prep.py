"""Integration tests for RBI-2 cross-file comparison, recommendations, prep & artifacts."""

from __future__ import annotations

import csv
from pathlib import Path
from unittest.mock import patch

import pytest

from workora_engine.core.exceptions import ErrorCode, InfrastructureError, SecurityError
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.data_processing.models import RoundingMode
from workora_engine.services.reporting import (
    PreparationOperation,
    PreparationPlan,
    PreparationRule,
    RbiProfilingConfig,
    RecommendationStatus,
    ReportingIngestionService,
    ReportingProfilingService,
    SourceInputSpec,
    compare_dataset_profiles,
)
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _setup(tmp_path: Path) -> tuple[
    TenantScopedStorageBackend,
    ReportingIngestionService,
    ArtifactRegistry,
    ReportingProfilingService,
]:
    storage = TenantScopedStorageBackend(tmp_path / "ws", _P181_CTX)
    ing = ReportingIngestionService(storage, tenant_context=_P181_CTX)
    areg = ArtifactRegistry(persist_dir=storage.root_dir / "registry", context=_TEST_TENANT_CTX)
    prof_svc = ReportingProfilingService(ing, storage, artifact_registry=areg)
    return storage, ing, areg, prof_svc


def test_cross_file_schema_rename_drift_and_distribution_shift(tmp_path: Path) -> None:
    _storage, ing, _areg, prof_svc = _setup(tmp_path)
    jan = tmp_path / "jan.csv"
    jan.write_text(
        "Order ID,Customer ID,Order Date,Amount,Region\n"
        "O1,C1,2026-01-01,100.00,North\n"
        "O2,C2,2026-01-02,120.00,North\n"
        "O3,C3,2026-01-03,110.00,South\n"
        "O4,C4,2026-01-04,105.00,North\n"
        "O5,C5,2026-01-05,115.00,South\n",
        encoding="utf-8",
    )
    feb = tmp_path / "feb.csv"
    feb.write_text(
        "Order_No,Customer ID,Date,Amount,Channel\n"
        "O6,C1,02/03/2026,500.00,Web\n"
        "O7,C2,02/04/2026,,Web\n"
        "O8,C3,02/05/2026,600.00,Web\n"
        "O9,C4,02/06/2026,550.00,Retail\n"
        "O10,C5,02/07/2026,580.00,Web\n",
        encoding="utf-8",
    )
    r = ing.ingest_sources(
        [
            SourceInputSpec(path=jan, dataset_name="Sales"),
            SourceInputSpec(path=feb, dataset_name="Sales"),
        ]
    )
    s_jan, s_feb = r.sources
    b_jan = prof_svc.profile_and_prepare(s_jan.source_id)
    b_feb = prof_svc.profile_and_prepare(
        s_feb.source_id, compare_with_profiles=[b_jan.profile]
    )
    cmp_rep = compare_dataset_profiles(b_jan.profile, b_feb.profile)
    assert cmp_rep.schema_drift_detected is True
    assert "region" in cmp_rep.missing_in_right
    assert "channel" in cmp_rep.extra_in_right
    # Potential rename suggestions captured (NOT auto-applied).
    assert any("order" in a and "order" in b for a, b in cmp_rep.rename_candidates)
    shift_types = {d.finding_type for d in cmp_rep.distribution_shifts}
    assert "MEAN_SHIFT" in shift_types
    assert "NULL_RATE_DRIFT" in shift_types
    # Recommendations cite rename candidates & ambiguous dates as REVIEW_REQUIRED.
    assert any(rec.status is RecommendationStatus.REVIEW_REQUIRED for rec in b_feb.recommendations)
    assert any(
        rec.suggested_operation is PreparationOperation.APPLY_COLUMN_MAPPING
        for rec in b_feb.recommendations
    )


def test_controlled_preparation_preserves_original_and_enforces_approvals(tmp_path: Path) -> None:
    storage, ing, areg, prof_svc = _setup(tmp_path)
    src_file = tmp_path / "dirty.csv"
    src_file.write_text(
        "Order ID,Order Date,Amount,Region,EmptyCol,Flag\n"
        " 001 ,03/04/2026,100.456, north ,,yes\n"
        " 002 ,2026-01-15,N/A,SOUTH,,no\n"
        ",,,,,\n",
        encoding="utf-8",
    )
    res = ing.ingest_sources([SourceInputSpec(path=src_file)])
    src = res.sources[0]
    orig_sha = src.sha256

    plan = PreparationPlan(
        plan_id="prep_v1",
        allow_remove_blank_rows=True,
        allow_remove_blank_columns=False,  # Reject blank-col removal!
        rules=(
            PreparationRule(
                rule_id="r_trim",
                operation=PreparationOperation.TRIM_WHITESPACE,
                column_name="Order ID",
                approved=True,
                approved_by="analyst_1",
            ),
            PreparationRule(
                rule_id="r_hdr",
                operation=PreparationOperation.NORMALISE_HEADERS,
                approved=True,
                approved_by="analyst_1",
            ),
            PreparationRule(
                rule_id="r_nulls",
                operation=PreparationOperation.NORMALISE_NULL_TOKENS,
                column_name="Amount",
                approved=True,
                approved_by="analyst_1",
            ),
            PreparationRule(
                rule_id="r_num",
                operation=PreparationOperation.STANDARDISE_NUMERIC,
                column_name="Amount",
                approved=True,
                approved_by="analyst_1",
                rounding_mode=RoundingMode.HALF_UP,
                decimal_places=2,
            ),
            PreparationRule(
                rule_id="r_date",
                operation=PreparationOperation.STANDARDISE_DATE,
                column_name="Order Date",
                approved=True,
                approved_by="analyst_1",
                # No input_date_formats -> ambiguous 03/04/2026 MUST NOT be guessed!
            ),
            PreparationRule(
                rule_id="r_cat_unapproved",
                operation=PreparationOperation.MAP_CATEGORIES,
                column_name="Region",
                approved=False,
                category_mapping=(("north", "NORTH"),),
            ),
            PreparationRule(
                rule_id="r_bool",
                operation=PreparationOperation.STANDARDISE_BOOLEAN,
                column_name="Flag",
                approved=True,
                approved_by="analyst_1",
            ),
            PreparationRule(
                rule_id="r_rm_rows",
                operation=PreparationOperation.REMOVE_BLANK_ROWS,
                approved=True,
                approved_by="analyst_1",
            ),
            PreparationRule(
                rule_id="r_rm_cols",
                operation=PreparationOperation.REMOVE_BLANK_COLUMNS,
                approved=True,
                approved_by="analyst_1",
            ),
        ),
    )

    bundle = prof_svc.profile_and_prepare(src.source_id, preparation_plan=plan)
    assert bundle.prepared is not None
    prep = bundle.prepared

    # Original file untouched and verified.
    assert ing.verify_source_integrity(src.source_id).intact is True
    assert prep.source_sha256 == orig_sha
    assert prep.row_count_before == 3
    assert prep.row_count_after == 2
    assert prep.removed_blank_rows == 1
    assert prep.removed_blank_columns == ()
    assert "empty_col" in prep.prepared_columns  # NOT dropped without plan auth!
    assert "storage_key" not in prep.to_public_dict()
    assert str(tmp_path) not in str(prep.to_public_dict())

    step_by_id = {s.rule_id: s for s in prep.steps}
    assert step_by_id["r_cat_unapproved"].status is RecommendationStatus.REJECTED
    assert step_by_id["r_rm_cols"].status is RecommendationStatus.REJECTED
    assert step_by_id["r_date"].cells_failed == 1  # Ambiguous date refused!
    assert len(prep.exceptions) == 1

    # Read actual prepared CSV and confirm exact transformed values & leading zeros preserved.
    out_path = storage.resolve_internal_path(prep.output_storage_key)
    with out_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["order_id"] == "001"
    assert rows[0]["amount"] == "100.46"
    assert rows[0]["order_date"] == "03/04/2026"  # Left untouched rather than guessed!
    assert rows[0]["region"] == " north "  # Unapproved rule never ran!
    assert rows[0]["flag"] == "true"
    assert rows[1]["amount"] == ""
    assert rows[1]["order_date"] == "2026-01-15"

    # Artifacts registered in shared E9 ArtifactRegistry (7 total incl. manifest.json).
    assert len(bundle.artifact_ids) == 7
    assert len(areg.list_artifacts(job_id=bundle.job_id.value)) == 7

    # Idempotent rerun returns identical bundle reference without duplicating artifacts.
    bundle2 = prof_svc.profile_and_prepare(src.source_id, preparation_plan=plan)
    assert bundle2.reused_from_execution_id == bundle.execution_id


def test_tampered_source_and_preparation_failure_cleanup(tmp_path: Path) -> None:
    storage, ing, _areg, prof_svc = _setup(tmp_path)
    p = tmp_path / "src.csv"
    p.write_text("a,b\n1,2\n", encoding="utf-8")
    src = ing.ingest_sources([SourceInputSpec(path=p)]).sources[0]

    # Simulate disk failure during preparation -> no orphan .rbiprep_ temp files left.
    plan = PreparationPlan(
        plan_id="p_fail",
        rules=(
            PreparationRule(
                rule_id="t1",
                operation=PreparationOperation.TRIM_WHITESPACE,
                approved=True,
                approved_by="qa",
            ),
        ),
    )
    with patch(
        "workora_engine.services.reporting.preparation.StreamingCsvWriter.write_row",
        side_effect=InfrastructureError("disk full", code=ErrorCode.DISK_FULL),
    ):
        with pytest.raises(InfrastructureError) as exc_f:
            prof_svc.profile_and_prepare(
                src.source_id,
                preparation_plan=plan,
                idempotent=False,
                config=RbiProfilingConfig(),
            )
    assert exc_f.value.code is ErrorCode.DISK_FULL
    assert list((storage.root_dir / "prepared").rglob(".rbiprep_*")) == []

    # Tamper source bytes -> HASH_MISMATCH raised before profiling runs.
    assert src.storage_key is not None
    storage.resolve_internal_path(src.storage_key).write_text("a,b\n1,EVIL\n", encoding="utf-8")
    with pytest.raises(SecurityError) as exc_t:
        prof_svc.profile_and_prepare(src.source_id, idempotent=False)
    assert exc_t.value.code is ErrorCode.HASH_MISMATCH
