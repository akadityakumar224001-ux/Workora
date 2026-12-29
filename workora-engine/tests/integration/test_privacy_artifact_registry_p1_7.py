"""Adversarial P1.7 ArtifactRegistry & cross-service mandatory tenant enforcement suite.

Verifies all 20 Phase H scenarios across ArtifactRegistry, DeliveryService,
DEX-9 packaging, DEX-10 recovery/verification, Reporting engine, concurrency,
legacy quarantine, and zero cross-tenant artifact ID collisions.
"""

from __future__ import annotations

import json
import threading
from datetime import date
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import ExecutionId, JobId, utc_now
from workora_engine.delivery import (
    ArtifactRecord,
    ArtifactRegistry,
    ArtifactType,
    ArtifactValidationStatus,
    DeliveryPackageConfig,
    DeliveryReason,
    DeliveryService,
    PackageRecord,
    PublicationStatus,
)
from workora_engine.services.reporting import (
    AdditivityClass,
    AggregationMethod,
    CalculationRequest,
    CalculationRequestId,
    CurrencyPolicyMode,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricId,
    MetricInputBinding,
    MetricRegistry,
    PeriodWindow,
    ReportingCalculationService,
)
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend


def _ctx(tenant: str, org: str = "org_1") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant,
        org_id=org,
        actor_id="p17_qa",
        verified_by_auth_layer=True,
    )


def _art(
    *,
    aid: str,
    job_id: str,
    exec_id: str,
    tenant_id: str | None,
    key: str,
) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=aid,
        execution_id=exec_id,
        job_id=job_id,
        artifact_name="out.csv",
        logical_name="out",
        artifact_type=ArtifactType.PROCESSED_DATA,
        original_filename="out.csv",
        storage_key=key,
        file_format="csv",
        mime_type="text/csv",
        size_bytes=10,
        sha256="c" * 64,
        created_at=utc_now(),
        artifact_version="1.0.0",
        source_stage="stage",
        lineage_ref="lin",
        validation_status=ArtifactValidationStatus.VALID,
        publication_status=PublicationStatus.PUBLISHED,
        tenant_id=tenant_id,
    )


def _pkg(
    *,
    pid: str,
    job_id: str,
    exec_id: str,
    tenant_id: str | None,
    manifest_key: str,
    artifact_ids: tuple[str, ...] = (),
) -> PackageRecord:
    return PackageRecord(
        package_id=pid,
        package_version="v1",
        version_number=1,
        job_id=job_id,
        execution_id=exec_id,
        delivery_reason=DeliveryReason.ORIGINAL_EXECUTION,
        version_reason="test",
        parent_package_id=None,
        replaced_by_package_id=None,
        directory_key=None,
        zip_key=None,
        manifest_key=manifest_key,
        readme_key=manifest_key,
        content_tree_sha256="d" * 64,
        zip_sha256=None,
        manifest_sha256="e" * 64,
        total_size_bytes=50,
        artifact_ids=artifact_ids,
        publication_status=PublicationStatus.PUBLISHED,
        tenant_id=tenant_id,
    )


def test_p17_construction_requires_verified_context(tmp_path: Path) -> None:
    """Scenarios 1, 2, 3, 18: missing, invalid, forged contexts fail closed."""
    rdir = tmp_path / "reg"

    # Missing keyword-only context raises TypeError (cannot construct unscoped).
    with pytest.raises(TypeError):
        ArtifactRegistry(rdir)  # type: ignore[call-arg]

    # Passing None fails closed with SecurityError.
    with pytest.raises(SecurityError) as e_none:
        ArtifactRegistry(rdir, context=None)  # type: ignore[arg-type]
    assert e_none.value.code is ErrorCode.ACCESS_VIOLATION

    # Forged unverified context rejected.
    with pytest.raises(SecurityError):
        ArtifactRegistry(
            rdir,
            context=TenantExecutionContext(tenant_id="tenant_a", verified_by_auth_layer=False),
        )

    # Invalid/traversal tenant ID rejected.
    for bad in ("", " ", "../evil", "a/b"):
        with pytest.raises(SecurityError):
            ArtifactRegistry(
                rdir,
                context=TenantExecutionContext(tenant_id=bad, verified_by_auth_layer=True),
            )


def test_p17_cross_tenant_crud_publish_download_and_same_id_no_collision(tmp_path: Path) -> None:
    """Scenarios 4–9, 17, 19, 20: CRUD, publish, download, legacy quarantine & ID isolation."""
    rdir = tmp_path / "reg"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    ctx_a_bad_org = _ctx("tenant_a", "org_spoof")

    # Seed legacy unscoped artifact & package on disk.
    job = JobId.generate().value
    exe = ExecutionId.generate().value
    leg_a = _art(aid="leg_art", job_id=job, exec_id=exe, tenant_id=None, key="outputs/l/a.csv")
    leg_p = _pkg(pid="leg_pkg", job_id=job, exec_id=exe, tenant_id=None, manifest_key="o/m.json")
    (rdir / "artifacts").mkdir(parents=True, exist_ok=True)
    (rdir / "packages").mkdir(parents=True, exist_ok=True)
    (rdir / "artifacts" / "leg_art.json").write_text(json.dumps(leg_a.to_dict()), encoding="utf-8")
    (rdir / "packages" / "leg_pkg.json").write_text(json.dumps(leg_p.to_dict()), encoding="utf-8")

    reg_a = ArtifactRegistry(rdir, context=ctx_a)
    reg_b = ArtifactRegistry(rdir, context=ctx_b)

    # 17. Legacy unscoped records remain quarantined & inaccessible.
    assert reg_a.quarantined_legacy_artifact_ids() == ("leg_art",)
    assert reg_a.quarantined_legacy_package_ids() == ("leg_pkg",)
    with pytest.raises(SecurityError):
        reg_a.get_artifact("leg_art")
    with pytest.raises(SecurityError):
        reg_a.get_package("leg_pkg")

    # 19. Same artifact_id and package_id across tenants DO NOT collide!
    art_a = _art(
        aid="shared_art",
        job_id=job,
        exec_id=exe,
        tenant_id="tenant_a",
        key=f"tenants/tenant_a/outputs/{job}/{exe}/out.csv",
    )
    art_b = _art(
        aid="shared_art",
        job_id=job,
        exec_id=exe,
        tenant_id="tenant_b",
        key=f"tenants/tenant_b/outputs/{job}/{exe}/out.csv",
    )
    reg_a.register_artifact(art_a)
    reg_b.register_artifact(art_b)
    assert reg_a.get_artifact("shared_art").tenant_id == "tenant_a"  # type: ignore[union-attr]
    assert reg_b.get_artifact("shared_art").tenant_id == "tenant_b"  # type: ignore[union-attr]

    # Foreign storage key rejected even under matching record.tenant_id!
    with pytest.raises(SecurityError):
        reg_a.register_artifact(
            _art(
                aid="bad_key",
                job_id=job,
                exec_id=exe,
                tenant_id="tenant_a",
                key=f"tenants/tenant_b/outputs/{job}/{exe}/evil.csv",
            )
        )

    # Missing record.tenant_id rejected (no automatic assignment).
    with pytest.raises(SecurityError):
        reg_a.register_artifact(
            _art(aid="no_owner", job_id=job, exec_id=exe, tenant_id=None, key="outputs/x.csv")
        )

    # 4–9. Cross-tenant context overrides denied on every method.
    for fn in (
        lambda: reg_b.get_artifact("shared_art", context=ctx_a),
        lambda: reg_b.list_artifacts(context=ctx_a),
        lambda: reg_b.mark_artifact_replaced("shared_art", "new", context=ctx_a),
        lambda: reg_b.mark_artifact_deleted("shared_art", "evil", context=ctx_a),
        lambda: reg_b.prepare_download("shared_art", context=ctx_a),
        lambda: reg_a.list_artifacts(context=ctx_a_bad_org),
        lambda: reg_b.register_package(
            _pkg(
                pid="p1",
                job_id=job,
                exec_id=exe,
                tenant_id="tenant_a",
                manifest_key="tenants/tenant_a/m.json",
            )
        ),
    ):
        with pytest.raises(SecurityError) as exc:
            fn()
        assert exc.value.code is ErrorCode.ACCESS_VIOLATION

    # 20. Tenant A deleting its own shared_art does NOT affect Tenant B's shared_art!
    reg_a.mark_artifact_deleted("shared_art", "cleanup")
    a_after = reg_a.get_artifact("shared_art")
    b_after = reg_b.get_artifact("shared_art")
    assert a_after is not None and a_after.publication_status is PublicationStatus.DELETED
    assert b_after is not None and b_after.publication_status is PublicationStatus.PUBLISHED


def test_p17_delivery_dex_reporting_and_recovery_isolation(tmp_path: Path) -> None:
    """Scenarios 10–16: DeliveryService, Reporting, retry & recovery enforce tenant isolation."""
    root = tmp_path / "mt"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(root, ctx_a)
    reg_a = ArtifactRegistry(root / "registry", context=ctx_a)
    reg_b = ArtifactRegistry(root / "registry", context=ctx_b)

    # 10. DeliveryService cannot access Tenant B's artifact through Tenant A's service!
    job_b = JobId.generate().value
    exe_b = ExecutionId.generate().value
    art_b = _art(
        aid="b_only_art",
        job_id=job_b,
        exec_id=exe_b,
        tenant_id="tenant_b",
        key=f"tenants/tenant_b/outputs/{job_b}/{exe_b}/b.csv",
    )
    reg_b.register_artifact(art_b)
    svc_a = DeliveryService(st_a.as_isolated_backend(), reg_a, DeliveryPackageConfig())
    with pytest.raises(Exception):
        svc_a.retrieve_artifact("b_only_art")
    assert reg_a.get_artifact("b_only_art") is None

    # 11 & 12. DEX-9/DEX-10 retrieval helper rejects Tenant B's package & artifact via reg_a.
    from workora_engine.services.document_extraction.dex9_packager import (
        retrieve_verified_artifact,
    )

    pkg_b = _pkg(
        pid="b_only_pkg",
        job_id=job_b,
        exec_id=exe_b,
        tenant_id="tenant_b",
        manifest_key=f"tenants/tenant_b/outputs/{job_b}/{exe_b}/manifest.json",
        artifact_ids=("b_only_art",),
    )
    reg_b.register_package(pkg_b)
    with pytest.raises(Exception):
        retrieve_verified_artifact(
            "b_only_pkg", "b_only_art", registry=reg_a, storage=st_a.as_isolated_backend()
        )

    # 13. Reporting engine stamps tenant_id and isolates registered calc artifacts per tenant!
    mreg_a = MetricRegistry(persist_dir=st_a.tenant_root_dir / "metrics", context=ctx_a)
    m = MetricDefinition(
        metric_id=MetricId.generate(),
        name="rev",
        display_name="Rev",
        description="Rev",
        business_definition="Sum amount",
        category=MetricCategory.SALES,
        formula_expression="SUM(amount)",
        formula_version="1.0.0",
        input_bindings=(MetricInputBinding("S", "amount"),),
        aggregation_method=AggregationMethod.SUM,
        additivity=AdditivityClass.ADDITIVE,
        calculation_grain="txn",
        currency_semantics=MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SINGLE_CURRENCY_ASSERTED, source_currency="USD"
        ),
    )
    mreg_a.register_metric(m)
    ma = mreg_a.approve_metric(m.metric_id, approved_by="qa")
    calc_a = ReportingCalculationService(
        mreg_a, storage=st_a, artifact_registry=reg_a
    )
    calc_a.execute(
        CalculationRequest(
            request_id=CalculationRequestId.generate(),
            metric_id=ma.metric_id,
            metric_version="1.0.0",
            reporting_period=PeriodWindow("2026-01", date(2026, 1, 1), date(2026, 1, 31)),
        ),
        [{"amount": "42.00"}],
    )
    a_arts = reg_a.list_artifacts()
    assert len(a_arts) == 1 and a_arts[0].tenant_id == "tenant_a"
    assert all(a.artifact_id != a_arts[0].artifact_id for a in reg_b.list_artifacts())

    # 14. Concurrent multi-tenant registry writes remain strictly isolated.
    barrier = threading.Barrier(6)
    errs: list[Exception] = []
    lock = threading.Lock()

    def _conc(i: int, reg: ArtifactRegistry, tid: str) -> None:
        barrier.wait()
        try:
            reg.register_artifact(
                _art(
                    aid=f"conc_{i}",
                    job_id=job_b,
                    exec_id=exe_b,
                    tenant_id=tid,
                    key=f"tenants/{tid}/outputs/{job_b}/{exe_b}/c_{i}.csv",
                )
            )
        except Exception as exc:  # noqa: BLE001
            with lock:
                errs.append(exc)

    threads = [
        threading.Thread(target=_conc, args=(i, reg_a if i % 2 == 0 else reg_b,
                                             "tenant_a" if i % 2 == 0 else "tenant_b"))
        for i in range(6)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs

    # 15 & 16. Restart / recovery reloads strictly own tenant's records.
    reg_a_reloaded = ArtifactRegistry(root / "registry", context=ctx_a)
    reg_b_reloaded = ArtifactRegistry(root / "registry", context=ctx_b)
    assert all(a.tenant_id == "tenant_a" for a in reg_a_reloaded.list_artifacts())
    assert all(a.tenant_id == "tenant_b" for a in reg_b_reloaded.list_artifacts())
    assert reg_a_reloaded.get_artifact("b_only_art") is None
    assert reg_b_reloaded.get_artifact("b_only_art") is not None
