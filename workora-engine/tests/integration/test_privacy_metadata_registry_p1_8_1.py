"""Adversarial P1.8.1 secondary metadata & reporting registry tenant isolation suite.

Exercises all 8 registries directly:
1. LocalMetadataStore
2. DocumentMetadataStore
3. ReportingSourceRegistry
4. MetricRegistry
5. AnalyticalModelRegistry
6. ReconciliationDefinitionRegistry
7. TemplateRegistry
8. DashboardRegistry
Strictly synthetic data, isolated temporary directories, zero network/AI access.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import ExecutionId, JobId, JobRecord, canonical_sha256
from workora_engine.core.status import JobStatus, ServiceCode
from workora_engine.services.document_extraction.metadata_store import DocumentMetadataStore
from workora_engine.services.reporting.dashboard_registry import DashboardRegistry
from workora_engine.services.reporting.metric_registry import MetricRegistry
from workora_engine.services.reporting.model_registry import AnalyticalModelRegistry
from workora_engine.services.reporting.reconciliation_service import (
    ReconciliationDefinitionRegistry,
)
from workora_engine.services.reporting.registry import ReportingSourceRegistry
from workora_engine.services.reporting.template_registry import TemplateRegistry
from workora_engine.storage import LocalMetadataStore, TenantExecutionContext


def _ctx(tenant: str, org: str = "org_1") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant,
        org_id=org,
        actor_id="p181_qa",
        verified_by_auth_layer=True,
    )


def _job(job_id: JobId, exec_id: ExecutionId, fp: str = "fp_1") -> JobRecord:
    return JobRecord(
        job_id=job_id,
        execution_id=exec_id,
        service_code=ServiceCode.DATA_PROCESSING,
        pipeline_version="1.0.0",
        config_version="1.0.0",
        config_fingerprint=canonical_sha256({"fp": fp}),
        input_files=(),
        status=JobStatus.CREATED,
    )


def _open_all(base: Path, ctx: TenantExecutionContext) -> list[Any]:
    return [
        LocalMetadataStore(base / "meta", context=ctx),
        DocumentMetadataStore(base / "doc_meta", context=ctx),
        ReportingSourceRegistry(base / "rbi_src", context=ctx),
        MetricRegistry(base / "rbi_metric", context=ctx),
        AnalyticalModelRegistry(base / "rbi_model", context=ctx),
        ReconciliationDefinitionRegistry(persist_dir=base / "rbi_recon", context=ctx),
        TemplateRegistry(persist_dir=base / "rbi_tpl", context=ctx),
        DashboardRegistry(persist_dir=base / "rbi_dash", context=ctx),
    ]


def test_all_eight_registries_reject_missing_forged_and_symlink_context(tmp_path: Path) -> None:
    """Scenarios 1–4, 17: all 8 registries reject missing, None, forged, traversal & symlink."""
    base = tmp_path / "regs"
    constructors: list[Any] = [
        lambda kw: LocalMetadataStore(base / "m", **kw),
        lambda kw: DocumentMetadataStore(base / "dm", **kw),
        lambda kw: ReportingSourceRegistry(base / "rs", **kw),
        lambda kw: MetricRegistry(base / "mr", **kw),
        lambda kw: AnalyticalModelRegistry(base / "am", **kw),
        lambda kw: ReconciliationDefinitionRegistry(persist_dir=base / "rc", **kw),
        lambda kw: TemplateRegistry(persist_dir=base / "tr", **kw),
        lambda kw: DashboardRegistry(persist_dir=base / "dr", **kw),
    ]

    for make in constructors:
        with pytest.raises(TypeError):
            make({})
        with pytest.raises(SecurityError) as e_none:
            make({"context": None})
        assert e_none.value.code is ErrorCode.ACCESS_VIOLATION
        with pytest.raises(SecurityError):
            make(
                {
                    "context": TenantExecutionContext(
                        tenant_id="tenant_a", verified_by_auth_layer=False
                    )
                }
            )
        with pytest.raises(SecurityError):
            make(
                {
                    "context": TenantExecutionContext(
                        tenant_id="../escape", verified_by_auth_layer=True
                    )
                }
            )

    # Symlink root rejected across all 8 registries!
    real_dir = tmp_path / "real_root"
    real_dir.mkdir()
    link_dir = tmp_path / "sym_root"
    link_dir.symlink_to(real_dir)
    ctx_a = _ctx("tenant_a", "org_a")
    for fn in (
        lambda: LocalMetadataStore(link_dir, context=ctx_a),
        lambda: DocumentMetadataStore(link_dir, context=ctx_a),
        lambda: ReportingSourceRegistry(link_dir, context=ctx_a),
        lambda: MetricRegistry(link_dir, context=ctx_a),
        lambda: AnalyticalModelRegistry(link_dir, context=ctx_a),
        lambda: ReconciliationDefinitionRegistry(persist_dir=link_dir, context=ctx_a),
        lambda: TemplateRegistry(persist_dir=link_dir, context=ctx_a),
        lambda: DashboardRegistry(persist_dir=link_dir, context=ctx_a),
    ):
        with pytest.raises(SecurityError) as e_sym:
            fn()
        assert e_sym.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED


def test_all_eight_registries_partition_roots_and_ignore_legacy_unscoped(tmp_path: Path) -> None:
    """Scenarios 5–9, 12, 16, 18, 20: shared parent root isolates tenants & ignores legacy."""
    shared = tmp_path / "shared_parent"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")

    # Seed a legacy unscoped job file directly under shared/meta/ (outside tenants/).
    legacy_dir = shared / "meta" / "jobs"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    job_leg = JobId.generate()
    exec_leg = ExecutionId.generate()
    (legacy_dir / f"{job_leg.value}__{exec_leg.value}.json").write_text(
        json.dumps({"job_id": job_leg.value, "execution_id": exec_leg.value}),
        encoding="utf-8",
    )

    stores_a = _open_all(shared, ctx_a)
    stores_b = _open_all(shared, ctx_b)
    for sa, sb in zip(stores_a, stores_b, strict=True):
        assert sa.tenant_id == "tenant_a"
        assert sb.tenant_id == "tenant_b"
        assert sa.context.tenant_id != sb.context.tenant_id
        # Verify on-disk roots are strictly partitioned under tenants/<tenant_id>/
        root_a = getattr(sa, "_persist_root", None) or getattr(sa, "_persist_dir")
        root_b = getattr(sb, "_persist_root", None) or getattr(sb, "_persist_dir")
        assert "tenants/tenant_a" in str(root_a)
        assert "tenants/tenant_b" in str(root_b)
        assert root_a != root_b

    # Same job_id & execution_id stored independently in Tenant A and Tenant B!
    meta_a: LocalMetadataStore = stores_a[0]
    meta_b: LocalMetadataStore = stores_b[0]
    assert meta_a.get_job(job_leg) is None  # Legacy unscoped file NEVER loaded!
    assert meta_a.list_jobs() == ()

    shared_job = JobId.generate()
    shared_exec = ExecutionId.generate()
    meta_a.save_job(_job(shared_job, shared_exec, fp="fp_tenant_a"))
    meta_b.save_job(_job(shared_job, shared_exec, fp="fp_tenant_b"))
    got_a = meta_a.get_job(shared_job, shared_exec)
    got_b = meta_b.get_job(shared_job, shared_exec)
    assert got_a is not None and got_a.config_fingerprint == canonical_sha256({"fp": "fp_tenant_a"})
    assert got_b is not None and got_b.config_fingerprint == canonical_sha256({"fp": "fp_tenant_b"})

    # Restart hydration keeps both tenants strictly isolated!
    meta_a2 = LocalMetadataStore(shared / "meta", context=ctx_a)
    meta_b2 = LocalMetadataStore(shared / "meta", context=ctx_b)
    assert len(meta_a2.list_jobs()) == 1
    assert len(meta_b2.list_jobs()) == 1
    r_a = meta_a2.get_job(shared_job, shared_exec)
    r_b = meta_b2.get_job(shared_job, shared_exec)
    assert r_a is not None and r_a.config_fingerprint == canonical_sha256({"fp": "fp_tenant_a"})
    assert r_b is not None and r_b.config_fingerprint == canonical_sha256({"fp": "fp_tenant_b"})


def test_concurrent_metadata_writes_and_corrupt_record_handling(tmp_path: Path) -> None:
    """Scenarios 10, 11, 13–15, 19: concurrent isolation & corrupt JSON never crashes/leaks."""
    shared = tmp_path / "conc_meta"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    meta_a = LocalMetadataStore(shared, context=ctx_a)
    meta_b = LocalMetadataStore(shared, context=ctx_b)

    barrier = threading.Barrier(8)
    errs: list[Exception] = []
    lock = threading.Lock()

    def _writer(store: LocalMetadataStore, idx: int, label: str) -> None:
        barrier.wait()
        try:
            store.save_job(_job(JobId.generate(), ExecutionId.generate(), fp=f"{label}_{idx}"))
        except Exception as exc:  # noqa: BLE001
            with lock:
                errs.append(exc)

    threads = [
        threading.Thread(
            target=_writer, args=(meta_a if i % 2 == 0 else meta_b, i, "a" if i % 2 == 0 else "b")
        )
        for i in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs
    assert len(meta_a.list_jobs()) == 4
    assert len(meta_b.list_jobs()) == 4
    a_fps = {canonical_sha256({"fp": f"a_{i}"}) for i in (0, 2, 4, 6)}
    b_fps = {canonical_sha256({"fp": f"b_{i}"}) for i in (1, 3, 5, 7)}
    assert {j.config_fingerprint for j in meta_a.list_jobs()} == a_fps
    assert {j.config_fingerprint for j in meta_b.list_jobs()} == b_fps

    # Corrupt file placed in Tenant A's directory never affects Tenant B!
    bad_file = shared / "tenants" / "tenant_a" / "jobs" / "corrupt.json"
    bad_file.write_text("{corrupt", encoding="utf-8")
    meta_b_reload = LocalMetadataStore(shared, context=ctx_b)
    assert len(meta_b_reload.list_jobs()) == 4
    meta_a_reload = LocalMetadataStore(shared, context=ctx_a)
    assert len(meta_a_reload.list_jobs()) == 4
    assert bad_file.exists() and bad_file.read_text(encoding="utf-8") == "{corrupt"
