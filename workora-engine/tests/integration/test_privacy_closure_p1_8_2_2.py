"""Adversarial P1.8.2.2 closure suite: dir_fd rollback cleanup, preparation boundary,
and uniform HydrationStatus across all eight metadata registries + recurring service.

Strictly synthetic data, isolated temporary directories, zero external network or AI calls.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.operations.backup import _rmtree_dir_fd_nofollow
from workora_engine.services.document_extraction.metadata_store import DocumentMetadataStore
from workora_engine.services.reporting.dashboard_registry import DashboardRegistry
from workora_engine.services.reporting.ingestion import ReportingIngestionService
from workora_engine.services.reporting.metric_registry import MetricRegistry
from workora_engine.services.reporting.model_registry import AnalyticalModelRegistry
from workora_engine.services.reporting.models import SourceInputSpec
from workora_engine.services.reporting.preparation import prepare_dataset
from workora_engine.services.reporting.profiling_models import PreparationPlan
from workora_engine.services.reporting.profiling_service import profile_source_stream
from workora_engine.services.reporting.reconciliation_service import (
    ReconciliationDefinitionRegistry,
)
from workora_engine.services.reporting.recurring_service import RecurringExecutionService
from workora_engine.services.reporting.registry import ReportingSourceRegistry
from workora_engine.services.reporting.template_registry import TemplateRegistry
from workora_engine.storage import (
    HydrationStatus,
    LocalMetadataStore,
    LocalStorageBackend,
    TenantExecutionContext,
    TenantScopedStorageBackend,
)


def _ctx(tenant_id: str, org_id: str = "org_1") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant_id,
        org_id=org_id,
        actor_id="p1822_qa",
        verified_by_auth_layer=True,
    )


# ---------------------------------------------------------------------------
# Phase 1: dir_fd + O_NOFOLLOW Rollback Cleanup
# ---------------------------------------------------------------------------


def test_rmtree_dir_fd_nofollow_never_follows_nested_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "outside_tenant"
    outside.mkdir()
    keep = outside / "keep.json"
    keep.write_text('{"keep":true}', encoding="utf-8")

    rb = root / ".restore_rollback" / "bkp_1" / "nested"
    rb.mkdir(parents=True)
    (rb / "regular.tmp").write_text("x", encoding="utf-8")
    # Insert symlink pointing outside the workspace into the rollback directory!
    (rb / "escape_dir").symlink_to(outside)
    (rb / "escape_file").symlink_to(keep)

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    root_fd = os.open(root, dir_flags)
    try:
        rb_parent_fd = os.open(".restore_rollback", dir_flags, dir_fd=root_fd)
        try:
            errs = _rmtree_dir_fd_nofollow(rb_parent_fd, "bkp_1")
        finally:
            os.close(rb_parent_fd)
    finally:
        os.close(root_fd)

    assert errs == 0
    assert not (root / ".restore_rollback" / "bkp_1").exists()
    # Foreign target directory and file MUST remain completely untouched!
    assert outside.exists()
    assert keep.exists() and keep.read_text(encoding="utf-8") == '{"keep":true}'


def test_rmtree_dir_fd_nofollow_refuses_symlinked_target_dir(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "outside_secret"
    outside.mkdir()
    keep = outside / "secret.json"
    keep.write_text('{"secret":true}', encoding="utf-8")
    (root / "sym_bkp").symlink_to(outside)

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    root_fd = os.open(root, dir_flags)
    try:
        errs = _rmtree_dir_fd_nofollow(root_fd, "sym_bkp")
    finally:
        os.close(root_fd)

    assert errs == 1  # Refused to open symlinked directory!
    assert keep.exists() and keep.read_text(encoding="utf-8") == '{"secret":true}'


# ---------------------------------------------------------------------------
# Phase 2: Preparation Storage Boundary
# ---------------------------------------------------------------------------


def test_prepare_dataset_enforces_tenant_boundary_and_explicit_operator_mode(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    csv_f = tmp_path / "s.csv"
    csv_f.write_text("id,val\n1,10\n", encoding="utf-8")
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    st_b = TenantScopedStorageBackend(ws, ctx_b)

    ing_a = ReportingIngestionService(st_a, tenant_context=ctx_a)
    ing_b = ReportingIngestionService(st_b, tenant_context=ctx_b)
    sa = ing_a.ingest_sources([SourceInputSpec(path=csv_f, dataset_name="S")]).sources[0]
    sb = ing_b.ingest_sources([SourceInputSpec(path=csv_f, dataset_name="S")]).sources[0]
    prof_a = profile_source_stream(sa, ing_a.open_source_records(sa.source_id))
    prof_b = profile_source_stream(sb, ing_b.open_source_records(sb.source_id))
    shared_job = JobId.generate()
    shared_exec = ExecutionId.generate()
    plan = PreparationPlan(plan_id="p1", rules=())

    # 1. Generic LocalStorageBackend rejected even with verified tenant_context.
    plain_dir = tmp_path / "plain_op"
    generic_plain = LocalStorageBackend(plain_dir)
    with pytest.raises(SecurityError) as e_gen:
        prepare_dataset(
            source=sa,
            profile=prof_a,
            plan=plan,
            open_chunks=lambda: ing_a.open_source_records(sa.source_id),
            storage=generic_plain,  # type: ignore[arg-type]
            job_id=shared_job,
            execution_id=shared_exec,
            tenant_context=ctx_a,
        )
    assert e_gen.value.code is ErrorCode.ACCESS_VIOLATION

    # 2. Caller-controlled operator_mode keyword is no longer accepted.
    with pytest.raises(TypeError):
        prepare_dataset(
            source=sa,
            profile=prof_a,
            plan=plan,
            open_chunks=lambda: ing_a.open_source_records(sa.source_id),
            storage=generic_plain,  # type: ignore[arg-type]
            job_id=shared_job,
            execution_id=shared_exec,
            tenant_context=ctx_a,
            operator_mode=True,  # type: ignore[call-arg]
        )

    # 3. Generic LocalStorageBackend rejected on a shared root containing `tenants/`.
    with pytest.raises(SecurityError):
        prepare_dataset(
            source=sa,
            profile=prof_a,
            plan=plan,
            open_chunks=lambda: ing_a.open_source_records(sa.source_id),
            storage=LocalStorageBackend(ws),  # type: ignore[arg-type]
            job_id=shared_job,
            execution_id=shared_exec,
            tenant_context=ctx_a,
        )

    # 4. Context mismatch against TenantScopedStorageBackend rejected.
    with pytest.raises(SecurityError):
        prepare_dataset(
            source=sa,
            profile=prof_a,
            plan=plan,
            open_chunks=lambda: ing_a.open_source_records(sa.source_id),
            storage=st_a,
            job_id=shared_job,
            execution_id=shared_exec,
            tenant_context=ctx_b,
        )

    # 5. Valid tenant-scoped preparation isolates identical job/execution IDs.
    res_a = prepare_dataset(
        source=sa,
        profile=prof_a,
        plan=plan,
        open_chunks=lambda: ing_a.open_source_records(sa.source_id),
        storage=st_a,
        job_id=shared_job,
        execution_id=shared_exec,
        tenant_context=ctx_a,
    )
    res_b = prepare_dataset(
        source=sb,
        profile=prof_b,
        plan=plan,
        open_chunks=lambda: ing_b.open_source_records(sb.source_id),
        storage=st_b,
        job_id=shared_job,
        execution_id=shared_exec,
        tenant_context=ctx_b,
    )
    assert res_a.output_storage_key.startswith("tenants/tenant_a/prepared/")
    assert res_b.output_storage_key.startswith("tenants/tenant_b/prepared/")
    assert st_a.resolve_internal_path(res_a.output_storage_key).exists()
    with pytest.raises(SecurityError):
        st_a.resolve_internal_path(res_b.output_storage_key)

    # 6. Missing tenant_context rejected cleanly.
    with pytest.raises(TypeError):
        prepare_dataset(  # type: ignore[call-arg]
            source=sa,
            profile=prof_a,
            plan=plan,
            open_chunks=lambda: ing_a.open_source_records(sa.source_id),
            storage=st_a,
            job_id=shared_job,
            execution_id=shared_exec,
        )


# ---------------------------------------------------------------------------
# Phase 3: Uniform HydrationStatus Across All Eight Registries (+ Recurring)
# ---------------------------------------------------------------------------


def test_all_eight_registries_and_recurring_expose_consistent_hydration_status(
    tmp_path: Path,
) -> None:
    ctx_a = _ctx("tenant_a", "org_a")
    base = tmp_path / "hyd_all"

    # Seed corrupt JSON files in the four newly instrumented registries + healthy checks.
    bad_meta = base / "meta" / "tenants" / "tenant_a" / "jobs" / "corrupt.json"
    bad_meta.parent.mkdir(parents=True)
    bad_meta.write_text("{bad", encoding="utf-8")

    bad_doc = base / "doc" / "tenants" / "tenant_a" / "docs" / "corrupt.json"
    bad_doc.parent.mkdir(parents=True)
    bad_doc.write_text("{bad", encoding="utf-8")

    bad_src = (
        base / "src" / "tenants" / "tenant_a" / "registry" / "reporting_sources"
        / "sources" / "corrupt.json"
    )
    bad_src.parent.mkdir(parents=True)
    bad_src.write_text("{bad", encoding="utf-8")

    bad_mod = (
        base / "mod" / "tenants" / "tenant_a" / "registry" / "reporting_models"
        / "models" / "corrupt.json"
    )
    bad_mod.parent.mkdir(parents=True)
    bad_mod.write_text("{bad", encoding="utf-8")

    stores = [
        LocalMetadataStore(base / "meta", context=ctx_a),
        DocumentMetadataStore(base / "doc", context=ctx_a),
        ReportingSourceRegistry(base / "src", context=ctx_a),
        AnalyticalModelRegistry(base / "mod", context=ctx_a),
    ]
    for st in stores:
        hs = st.hydration_status
        assert isinstance(hs, HydrationStatus)
        assert hs.skipped_malformed_count == 1
        assert hs.healthy is False

    # Malformed files preserved untouched for investigation!
    for bf in (bad_meta, bad_doc, bad_src, bad_mod):
        assert bf.exists()

    # After removing corrupt files, reload reports healthy=True!
    for bf in (bad_meta, bad_doc, bad_src, bad_mod):
        bf.unlink()
    reloaded = [
        LocalMetadataStore(base / "meta", context=ctx_a),
        DocumentMetadataStore(base / "doc", context=ctx_a),
        ReportingSourceRegistry(base / "src", context=ctx_a),
        AnalyticalModelRegistry(base / "mod", context=ctx_a),
        MetricRegistry(base / "metric", context=ctx_a),
        ReconciliationDefinitionRegistry(persist_dir=base / "recon", context=ctx_a),
        TemplateRegistry(persist_dir=base / "tpl", context=ctx_a),
        DashboardRegistry(persist_dir=base / "dash", context=ctx_a),
        RecurringExecutionService(persist_dir=base / "rec", context=ctx_a),
    ]
    for r in reloaded:
        assert isinstance(r.hydration_status, HydrationStatus)
        assert r.hydration_status.healthy is True
