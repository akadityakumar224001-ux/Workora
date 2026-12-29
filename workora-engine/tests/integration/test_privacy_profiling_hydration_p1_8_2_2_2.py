"""Adversarial P1.8.2.2.2 tests: profiling JSON artifact tenant isolation and
HydrationStatus OSError vs malformed vs mismatch error classification.

Strictly synthetic data, isolated temporary directories, zero external network or AI calls.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.services.document_extraction.metadata_store import DocumentMetadataStore
from workora_engine.services.reporting.ingestion import ReportingIngestionService
from workora_engine.services.reporting.metric_registry import MetricRegistry
from workora_engine.services.reporting.model_registry import AnalyticalModelRegistry
from workora_engine.services.reporting.models import SourceInputSpec
from workora_engine.services.reporting.profiling_service import (
    ReportingProfilingService,
    _write_json_artifact,
)
from workora_engine.services.reporting.reconciliation_service import (
    ReconciliationDefinitionRegistry,
)
from workora_engine.services.reporting.recurring_service import RecurringExecutionService
from workora_engine.services.reporting.registry import ReportingSourceRegistry
from workora_engine.services.reporting.template_registry import TemplateRegistry
from workora_engine.services.reporting.dashboard_registry import DashboardRegistry
from workora_engine.storage import (
    LocalMetadataStore,
    LocalStorageBackend,
    TenantExecutionContext,
    TenantScopedStorageBackend,
)


def _ctx(tenant_id: str, org_id: str = "org_1") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant_id,
        org_id=org_id,
        actor_id="p18222_qa",
        verified_by_auth_layer=True,
    )


# ---------------------------------------------------------------------------
# Part 1–3: Profiling Artifact Tenant Isolation
# ---------------------------------------------------------------------------


def test_profiling_json_artifacts_isolated_under_tenant_root_with_shared_job_id(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    csv_a = tmp_path / "a.csv"
    csv_b = tmp_path / "b.csv"
    csv_a.write_text("id,amt\n1,111.00\n", encoding="utf-8")
    csv_b.write_text("id,amt\n1,999.00\n", encoding="utf-8")

    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    st_b = TenantScopedStorageBackend(ws, ctx_b)
    ing_a = ReportingIngestionService(st_a, tenant_context=ctx_a)
    ing_b = ReportingIngestionService(st_b, tenant_context=ctx_b)
    sa = ing_a.ingest_sources([SourceInputSpec(path=csv_a, dataset_name="A")]).sources[0]
    sb = ing_b.ingest_sources([SourceInputSpec(path=csv_b, dataset_name="B")]).sources[0]
    areg_a = ArtifactRegistry(persist_dir=ws / "reg", context=ctx_a)
    areg_b = ArtifactRegistry(persist_dir=ws / "reg", context=ctx_b)

    shared_job = JobId.generate()
    prof_a = ReportingProfilingService(ing_a, st_a, artifact_registry=areg_a).profile_and_prepare(
        sa.source_id, job_id=shared_job
    )
    prof_b = ReportingProfilingService(ing_b, st_b, artifact_registry=areg_b).profile_and_prepare(
        sb.source_id, job_id=shared_job
    )

    # Zero unscoped profiling/ directory created at shared parent root!
    assert not (ws / "profiling").exists()

    # All profiling JSON artifacts exist strictly inside each tenant's partition!
    dir_a = st_a.tenant_root_dir / "profiling" / shared_job.value
    dir_b = st_b.tenant_root_dir / "profiling" / shared_job.value
    files_a = sorted(p.name for p in dir_a.rglob("*.json"))
    files_b = sorted(p.name for p in dir_b.rglob("*.json"))
    assert "dataset_profile.json" in files_a
    assert "dataset_profile.json" in files_b

    # Verify registered artifact keys carry tenant prefix and deny cross-tenant resolution!
    arts_a = areg_a.list_artifacts(job_id=shared_job.value)
    arts_b = areg_b.list_artifacts(job_id=shared_job.value)
    assert arts_a and arts_b
    for art in arts_a:
        assert art.storage_key.startswith("tenants/tenant_a/profiling/")
        assert st_a.resolve_internal_path(art.storage_key).exists()
        with pytest.raises(SecurityError):
            st_b.resolve_internal_path(art.storage_key)
    for art in arts_b:
        assert art.storage_key.startswith("tenants/tenant_b/profiling/")
        assert st_b.resolve_internal_path(art.storage_key).exists()
        with pytest.raises(SecurityError):
            st_a.resolve_internal_path(art.storage_key)

    # Confirm actual JSON file contents belong strictly to each tenant.
    prof_json_a = json.loads(next(dir_a.rglob("dataset_profile.json")).read_text(encoding="utf-8"))
    prof_json_b = json.loads(next(dir_b.rglob("dataset_profile.json")).read_text(encoding="utf-8"))
    assert prof_json_a["source_id"] == sa.source_id.value
    assert prof_json_b["source_id"] == sb.source_id.value
    assert prof_a.profile.profile_id != prof_b.profile.profile_id


def test_profiling_artifact_writer_blocks_generic_backend_symlink_and_traversal(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(ws, ctx_a)
    st_b = TenantScopedStorageBackend(ws, ctx_b)

    # Generic LocalStorageBackend rejected directly.
    with pytest.raises(SecurityError) as e_gen:
        _write_json_artifact(LocalStorageBackend(ws), "profiling/j/e/p.json", {"x": 1})
    assert e_gen.value.code is ErrorCode.ACCESS_VIOLATION

    # Traversal rejected.
    with pytest.raises(SecurityError) as e_tr:
        _write_json_artifact(st_a, "../escape.json", {"x": 1})
    assert e_tr.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED

    # Symlinked profiling/ directory rejected with zero external write.
    outside = tmp_path / "outside"
    outside.mkdir()
    (st_a.tenant_root_dir / "profiling").symlink_to(outside)
    with pytest.raises(SecurityError) as e_sym:
        _write_json_artifact(st_a, "profiling/j/e/p.json", {"x": 1})
    assert e_sym.value.code is ErrorCode.PATH_TRAVERSAL_DETECTED
    assert list(outside.rglob("*")) == []

    # Mismatched storage vs ingestion context rejected in ReportingProfilingService!
    csv_f = tmp_path / "c.csv"
    csv_f.write_text("id,amt\n1,10\n", encoding="utf-8")
    ing_a = ReportingIngestionService(st_a, tenant_context=ctx_a)
    src = ing_a.ingest_sources([SourceInputSpec(path=csv_f, dataset_name="C")]).sources[0]
    with pytest.raises(SecurityError) as e_mix:
        ReportingProfilingService(ing_a, st_b).profile_and_prepare(src.source_id)
    assert e_mix.value.code is ErrorCode.ACCESS_VIOLATION


# ---------------------------------------------------------------------------
# Part 4: HydrationStatus Exact Error Classification
# ---------------------------------------------------------------------------


def test_hydration_status_distinguishes_malformed_oserror_and_mismatch_across_all_nine(
    tmp_path: Path,
) -> None:
    ctx_a = _ctx("tenant_a", "org_a")
    base = tmp_path / "hyd_cls"

    # Prepare one malformed JSON, one symlink (quarantined), and one simulated OSError read fail
    # across all 8 registries + RecurringExecutionService!
    specs: list[tuple[str, object, str]] = [
        (
            "meta",
            lambda: LocalMetadataStore(base / "meta", context=ctx_a),
            "meta/tenants/tenant_a/jobs",
        ),
        (
            "doc",
            lambda: DocumentMetadataStore(base / "doc", context=ctx_a),
            "doc/tenants/tenant_a/docs",
        ),
        (
            "src",
            lambda: ReportingSourceRegistry(base / "src", context=ctx_a),
            "src/tenants/tenant_a/registry/reporting_sources/sources",
        ),
        (
            "mod",
            lambda: AnalyticalModelRegistry(base / "mod", context=ctx_a),
            "mod/tenants/tenant_a/registry/reporting_models/models",
        ),
        (
            "metric",
            lambda: MetricRegistry(base / "metric", context=ctx_a),
            "metric/tenants/tenant_a/registry/reporting_metrics/definitions",
        ),
        (
            "recon",
            lambda: ReconciliationDefinitionRegistry(persist_dir=base / "recon", context=ctx_a),
            "recon/tenants/tenant_a/registry/reporting_reconciliations",
        ),
        (
            "tpl",
            lambda: TemplateRegistry(persist_dir=base / "tpl", context=ctx_a),
            "tpl/tenants/tenant_a/registry/reporting_templates/instances/tenant_a",
        ),
        (
            "dash",
            lambda: DashboardRegistry(persist_dir=base / "dash", context=ctx_a),
            "dash/tenants/tenant_a/registry/reporting_dashboards/configs/tenant_a",
        ),
        (
            "rec",
            lambda: RecurringExecutionService(persist_dir=base / "rec", context=ctx_a),
            "rec/tenants/tenant_a/registry/reporting_recurring/definitions",
        ),
    ]

    orig_read_text = Path.read_text

    def _selective_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == "unreadable.json":
            raise PermissionError("simulated read failure")
        return orig_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    for label, factory, rel_dir in specs:
        d = base / rel_dir
        d.mkdir(parents=True, exist_ok=True)
        bad_file = d / "malformed.json"
        bad_file.write_text("{bad", encoding="utf-8")
        io_file = d / "unreadable.json"
        io_file.write_text("{}", encoding="utf-8")
        sym_target = tmp_path / f"sym_tgt_{label}.json"
        sym_target.write_text("{}", encoding="utf-8")
        sym_file = d / "linked.json"
        sym_file.symlink_to(sym_target)

        with patch.object(Path, "read_text", _selective_read_text):
            inst = factory()  # type: ignore[operator]
        hs = inst.hydration_status
        assert hs.skipped_malformed_count == 1, f"{label}: {hs}"
        assert hs.persistence_error_count == 1, f"{label}: {hs}"
        assert hs.quarantined_mismatched_count == 1, f"{label}: {hs}"
        assert hs.healthy is False, f"{label}: {hs}"
        # Evidence preserved untouched!
        assert bad_file.exists() and io_file.exists() and sym_file.is_symlink()
