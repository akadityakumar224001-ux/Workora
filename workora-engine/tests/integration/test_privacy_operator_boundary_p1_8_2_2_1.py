"""Focused adversarial P1.8.2.2.1 tests verifying removal of caller-controlled operator_mode
and strict TenantScopedStorageBackend enforcement in prepare_dataset().

Strictly synthetic data, isolated temporary directories, zero external network or AI calls.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.services.reporting.ingestion import ReportingIngestionService
from workora_engine.services.reporting.models import SourceInputSpec
from workora_engine.services.reporting.preparation import prepare_dataset
from workora_engine.services.reporting.profiling_models import PreparationPlan
from workora_engine.services.reporting.profiling_service import (
    ReportingProfilingService,
    profile_source_stream,
)
from workora_engine.storage import (
    LocalStorageBackend,
    TenantExecutionContext,
    TenantScopedStorageBackend,
)


def _ctx(tenant_id: str, org_id: str = "org_1") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant_id,
        org_id=org_id,
        actor_id="p18221_qa",
        verified_by_auth_layer=True,
    )


def test_prepare_dataset_rejects_operator_mode_unverified_context_and_symlinks(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    csv_f = tmp_path / "in.csv"
    csv_f.write_text("id,amt\n1,50\n", encoding="utf-8")
    ctx_a = _ctx("tenant_a", "org_a")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    ing_a = ReportingIngestionService(st_a, tenant_context=ctx_a)
    src = ing_a.ingest_sources([SourceInputSpec(path=csv_f, dataset_name="S")]).sources[0]
    prof = profile_source_stream(src, ing_a.open_source_records(src.source_id))
    plan = PreparationPlan(plan_id="p1", rules=())
    job_id = JobId.generate()
    exec_id = ExecutionId.generate()

    # 1. operator_mode keyword no longer exists — cannot bypass tenant storage.
    with pytest.raises(TypeError):
        prepare_dataset(
            source=src,
            profile=prof,
            plan=plan,
            open_chunks=lambda: ing_a.open_source_records(src.source_id),
            storage=st_a,
            job_id=job_id,
            execution_id=exec_id,
            tenant_context=ctx_a,
            operator_mode=True,  # type: ignore[call-arg]
        )

    # 2. Unverified context rejected even with TenantScopedStorageBackend.
    with pytest.raises(SecurityError) as e_unv:
        prepare_dataset(
            source=src,
            profile=prof,
            plan=plan,
            open_chunks=lambda: ing_a.open_source_records(src.source_id),
            storage=st_a,
            job_id=job_id,
            execution_id=exec_id,
            tenant_context=TenantExecutionContext(
                tenant_id="tenant_a", verified_by_auth_layer=False
            ),
        )
    assert e_unv.value.code is ErrorCode.ACCESS_VIOLATION

    # 3. Generic LocalStorageBackend rejected even on metadata/tenants or registry/tenants roots.
    for layout in ("tenants", "metadata/tenants", "registry/tenants"):
        alt = tmp_path / f"alt_{layout.replace('/', '_')}"
        (alt / layout).mkdir(parents=True)
        with pytest.raises(SecurityError) as e_alt:
            prepare_dataset(
                source=src,
                profile=prof,
                plan=plan,
                open_chunks=lambda: ing_a.open_source_records(src.source_id),
                storage=LocalStorageBackend(alt),  # type: ignore[arg-type]
                job_id=job_id,
                execution_id=exec_id,
                tenant_context=ctx_a,
            )
        assert e_alt.value.code is ErrorCode.ACCESS_VIOLATION

    # 4. Symlinked prepared/ directory inside tenant root rejected with zero external write.
    outside = tmp_path / "outside"
    outside.mkdir()
    (st_a.tenant_root_dir / "prepared").symlink_to(outside)
    with pytest.raises(SecurityError) as e_sym:
        prepare_dataset(
            source=src,
            profile=prof,
            plan=plan,
            open_chunks=lambda: ing_a.open_source_records(src.source_id),
            storage=st_a,
            job_id=job_id,
            execution_id=exec_id,
            tenant_context=ctx_a,
        )
    assert e_sym.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED
    assert list(outside.rglob("*")) == []


def test_profiling_service_rejects_generic_backend_during_preparation(tmp_path: Path) -> None:
    ws = tmp_path / "prof_ws"
    csv_f = tmp_path / "in.csv"
    csv_f.write_text("id,amt\n1,50\n", encoding="utf-8")
    ctx_a = _ctx("tenant_a", "org_a")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    ing_a = ReportingIngestionService(st_a, tenant_context=ctx_a)
    src = ing_a.ingest_sources([SourceInputSpec(path=csv_f, dataset_name="S")]).sources[0]

    # Indirect call through ReportingProfilingService with generic backend fails closed!
    prof_svc = ReportingProfilingService(ing_a, LocalStorageBackend(ws))
    with pytest.raises(SecurityError) as exc:
        prof_svc.profile_and_prepare(
            src.source_id, preparation_plan=PreparationPlan(plan_id="p1", rules=())
        )
    assert exc.value.code is ErrorCode.ACCESS_VIOLATION
