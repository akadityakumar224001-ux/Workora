"""Direct DEX-10 storage isolation & P1.7.1 scenario 11/12/15/16 verification tests.

Exercises actual DEX-8 retry/resume, DEX-9 end-to-end packaging, and DEX-10
inspect_dex_batch_diagnostics() / scan_and_clean_orphan_staging() execution paths.
Strictly synthetic data, isolated temporary directories, zero network/AI access.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from tests.fixtures.pdf_extraction_builders import (
    PdfPageSpec,
    build_rich_pdf,
    hline_cmd,
    text_cmd,
    vline_cmd,
)
from tests.unit.test_dex6_financial_and_rules import _make_record
from workora_engine.core.config import RetryConfig
from workora_engine.core.exceptions import ErrorCode, InfrastructureError, SecurityError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.delivery import ArtifactRegistry
from workora_engine.services.document_extraction import (
    BatchDocumentInput,
    BatchStatus,
    Dex8BatchConfig,
    Dex8BatchOrchestrator,
    Dex8Stage,
    Dex9DocumentInput,
    Dex9ExportConfig,
    ExportFormat,
    inspect_dex_batch_diagnostics,
    package_and_publish_dex9,
    scan_and_clean_orphan_staging,
    validate_invoice_record,
)
from workora_engine.storage import (
    LocalStorageBackend,
    TenantExecutionContext,
    TenantScopedStorageBackend,
)


def _ctx(tenant: str, org: str = "org_1") -> TenantExecutionContext:
    return TenantExecutionContext(
        tenant_id=tenant,
        org_id=org,
        actor_id="p171_qa",
        verified_by_auth_layer=True,
    )


def _pdf(inv_no: str) -> bytes:
    p1 = (
        text_cmd(50, 750, "TAX INVOICE")
        + text_cmd(50, 725, "Vendor: Alpha Ltd")
        + text_cmd(50, 685, "Bill To: Beta LLC")
        + text_cmd(50, 645, f"Invoice No: {inv_no}")
        + text_cmd(50, 605, "Invoice Date: 2026-02-14")
        + text_cmd(50, 585, "Due Date: 2026-03-16")
        + hline_cmd(40, 520, 540)
        + text_cmd(50, 500, "Description")
        + text_cmd(320, 500, "Total")
        + text_cmd(50, 478, "Hosting")
        + text_cmd(320, 478, "100.00")
        + hline_cmd(40, 465, 540)
        + vline_cmd(40, 465, 520)
        + text_cmd(50, 380, "Subtotal: GBP 100.00")
        + text_cmd(50, 360, "VAT @ 20%: GBP 20.00")
        + text_cmd(50, 340, "Grand Total: GBP 120.00")
        + text_cmd(50, 40, "Page 1 of 1")
    )
    return build_rich_pdf([PdfPageSpec(p1)])


def test_dex10_storage_ownership_rejects_generic_shared_and_mismatched(tmp_path: Path) -> None:
    """Scenario 12 + all 10 required direct DEX-10 adversarial ownership checks."""
    root = tmp_path / "mt"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    ctx_a_bad_org = _ctx("tenant_a", "org_spoof")

    st_a = TenantScopedStorageBackend(root, ctx_a)
    st_b = TenantScopedStorageBackend(root, ctx_b)
    reg_a = ArtifactRegistry(root / "reg", context=ctx_a)
    reg_b = ArtifactRegistry(root / "reg", context=ctx_b)
    shared_generic = LocalStorageBackend(root)

    # Create a real batch inside Tenant A's isolated storage.
    orch_a = Dex8BatchOrchestrator(st_a.as_isolated_backend(), tenant_context=ctx_a)
    b_a = orch_a.create_batch(
        (BatchDocumentInput("a.pdf", _pdf("INV-A")),),
        customer_id="tenant_a",
        batch_reference="ba",
        idempotency_key="idem_a",
    )
    res_a = orch_a.run_batch(b_a.batch_id, customer_id="tenant_a")

    # Drop an orphan staging dir strictly inside Tenant B's namespace.
    orphan_b = st_b.tenant_root_dir / ".dex9_stage_b_orphan"
    orphan_b.mkdir(parents=True)
    (orphan_b / "secret.csv").write_text("tenant_b_secret", encoding="utf-8")

    # Drop an orphan staging dir strictly inside Tenant A's namespace.
    orphan_a = st_a.tenant_root_dir / ".dex9_stage_a_orphan"
    orphan_a.mkdir(parents=True)
    (orphan_a / "mine.csv").write_text("tenant_a_temp", encoding="utf-8")

    # 1. Valid same-tenant diagnostics & cleanup succeed and NEVER touch Tenant B!
    diag_ok = inspect_dex_batch_diagnostics(res_a, storage=st_a, context=ctx_a, registry=reg_a)
    assert diag_ok.orphan_staging_dirs == (".dex9_stage_a_orphan",)
    cln_a = scan_and_clean_orphan_staging(st_a, context=ctx_a, dry_run=False)
    assert cln_a.deleted_count == 1
    assert not orphan_a.exists()
    assert orphan_b.exists()  # Tenant B's orphan untouched!

    # 2. Missing context rejected.
    with pytest.raises((TypeError, SecurityError)):
        scan_and_clean_orphan_staging(st_a, context=None)  # type: ignore[arg-type]
    with pytest.raises((TypeError, SecurityError)):
        inspect_dex_batch_diagnostics(res_a, storage=st_a, context=None)  # type: ignore[arg-type]

    # 3. Generic unscoped storage (shared root) rejected.
    with pytest.raises(SecurityError) as e_gen1:
        scan_and_clean_orphan_staging(shared_generic, context=ctx_a)  # type: ignore[arg-type]
    assert e_gen1.value.code is ErrorCode.ACCESS_VIOLATION
    with pytest.raises(SecurityError) as e_gen2:
        inspect_dex_batch_diagnostics(
            res_a,
            storage=shared_generic,  # type: ignore[arg-type]
            context=ctx_a,
        )
    assert e_gen2.value.code is ErrorCode.ACCESS_VIOLATION

    # 4. Tenant A context with Tenant B storage rejected (cannot inspect or delete B's orphan).
    with pytest.raises(SecurityError):
        scan_and_clean_orphan_staging(st_b, context=ctx_a, dry_run=False)
    assert orphan_b.exists()
    with pytest.raises(SecurityError):
        inspect_dex_batch_diagnostics(res_a, storage=st_b, context=ctx_a)

    # 5. Tenant A registry with Tenant B storage rejected.
    with pytest.raises(SecurityError):
        inspect_dex_batch_diagnostics(res_a, storage=st_b, context=ctx_a, registry=reg_a)

    # 6. Tenant A storage with Tenant B registry rejected.
    with pytest.raises(SecurityError):
        inspect_dex_batch_diagnostics(res_a, storage=st_a, context=ctx_a, registry=reg_b)

    # 7. Organisation mismatch rejected.
    with pytest.raises(SecurityError):
        scan_and_clean_orphan_staging(st_a, context=ctx_a_bad_org)
    with pytest.raises(SecurityError):
        inspect_dex_batch_diagnostics(
            res_a, storage=st_a, context=ctx_a_bad_org, registry=reg_a
        )


def test_scenario_11_dex9_packager_isolates_foreign_tenant_packages(tmp_path: Path) -> None:
    """Scenario 11: package_and_publish_dex9() end-to-end never leaks/exposes foreign tenant."""
    root = tmp_path / "mt"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(root, ctx_a)
    st_b = TenantScopedStorageBackend(root, ctx_b)
    reg_a = ArtifactRegistry(root / "reg", context=ctx_a)
    reg_b = ArtifactRegistry(root / "reg", context=ctx_b)

    rec = _make_record()
    rep = validate_invoice_record(rec, reference_today=date(2026, 3, 1))
    shared_job = JobId.generate()
    exec_a = ExecutionId.generate()
    exec_b = ExecutionId.generate()

    pkg_b = package_and_publish_dex9(
        (Dex9DocumentInput("bb", "doc_b", "b" * 64, "COMPLETED", 1, "NATIVE", rec, rep),),
        job_id=shared_job,
        execution_id=exec_b,
        storage=st_b.as_isolated_backend(),
        registry=reg_b,
        config=Dex9ExportConfig(formats=(ExportFormat.CSV,)),
    )
    # Tenant A packages same job_id end-to-end; must start at v1 and never see Tenant B's pkg!
    pkg_a = package_and_publish_dex9(
        (Dex9DocumentInput("ba", "doc_a", "a" * 64, "COMPLETED", 1, "NATIVE", rec, rep),),
        job_id=shared_job,
        execution_id=exec_a,
        storage=st_a.as_isolated_backend(),
        registry=reg_a,
        config=Dex9ExportConfig(formats=(ExportFormat.CSV,)),
    )
    assert pkg_b.version_number == 1
    assert pkg_a.version_number == 1
    assert pkg_a.package_id != pkg_b.package_id
    assert all(a.tenant_id == "tenant_a" for a in pkg_a.artifact_records)
    assert reg_a.get_package(pkg_b.package_id) is None

    # Passing Tenant B's package_id into Tenant A's diagnostics never exposes Tenant B's artifacts!
    orch_a = Dex8BatchOrchestrator(st_a.as_isolated_backend(), tenant_context=ctx_a)
    b_a = orch_a.create_batch(
        (BatchDocumentInput("a.pdf", _pdf("INV-11")),),
        customer_id="tenant_a",
        batch_reference="b11",
        idempotency_key="idem_11",
    )
    res_a = orch_a.run_batch(b_a.batch_id, customer_id="tenant_a")
    diag_cross = inspect_dex_batch_diagnostics(
        res_a, storage=st_a, context=ctx_a, registry=reg_a, package_id=pkg_b.package_id
    )
    assert diag_cross.package_integrity_passed is False
    assert all(f.status == "MISSING" for f in diag_cross.artifact_findings)


def test_scenarios_15_and_16_actual_retry_and_checkpoint_recovery_isolation(
    tmp_path: Path,
) -> None:
    """Scenarios 15 & 16: actual retry loop & checkpoint resume keep strict tenant isolation."""
    root = tmp_path / "mt"
    ctx_a = _ctx("tenant_a", "org_a")
    ctx_b = _ctx("tenant_b", "org_b")
    st_a = TenantScopedStorageBackend(root, ctx_a)
    st_b = TenantScopedStorageBackend(root, ctx_b)
    reg_a = ArtifactRegistry(root / "reg", context=ctx_a)

    # Scenario 15: actual transient failure retry inside Tenant A's isolated storage.
    attempts = 0

    def _fail_once(stage: Dex8Stage, _doc_id: str) -> None:
        nonlocal attempts
        if stage is Dex8Stage.INVOICE_EXTRACTION and attempts == 0:
            attempts += 1
            raise InfrastructureError("transient blip", code=ErrorCode.STORAGE_UNAVAILABLE)

    orch_retry = Dex8BatchOrchestrator(
        st_a.as_isolated_backend(),
        tenant_context=ctx_a,
        config=Dex8BatchConfig(
            max_concurrent_documents=1,
            retry_config=RetryConfig(
                max_retries=2,
                base_delay_seconds=0.0,
                max_delay_seconds=0.0,
                jitter_ratio=0.0,
                retry_window_seconds=10.0,
            ),
        ),
        sleep_fn=lambda _d: None,
        stage_hook=_fail_once,
    )
    b_r = orch_retry.create_batch(
        (BatchDocumentInput("r1.pdf", _pdf("INV-R1")),),
        customer_id="tenant_a",
        batch_reference="retry_a",
        idempotency_key="idem_retry_a",
    )
    res_r = orch_retry.run_batch(b_r.batch_id, customer_id="tenant_a")
    assert attempts == 1
    assert res_r.batch_status is BatchStatus.COMPLETED
    assert res_r.documents[0].retry_count == 1
    # Verify Tenant B has zero checkpoints/files created by Tenant A's retry!
    assert not list(st_b.tenant_root_dir.rglob("checkpoint_json"))

    # Scenario 16: actual cancel + resume=True checkpoint recovery stays tenant-isolated.
    orch_a = Dex8BatchOrchestrator(
        st_a.as_isolated_backend(),
        tenant_context=ctx_a,
        config=Dex8BatchConfig(max_concurrent_documents=1),
    )
    b_c = orch_a.create_batch(
        (
            BatchDocumentInput("c1.pdf", _pdf("INV-C1")),
            BatchDocumentInput("c2.pdf", _pdf("INV-C2")),
        ),
        customer_id="tenant_a",
        batch_reference="rec_a",
        idempotency_key="idem_rec_a",
    )
    orch_a.request_cancellation(b_c.batch_id, customer_id="tenant_a")
    cancelled = orch_a.run_batch(b_c.batch_id, customer_id="tenant_a")
    assert cancelled.batch_status is BatchStatus.CANCELLED

    resumed = orch_a.run_batch(b_c.batch_id, customer_id="tenant_a", resume=True)
    assert resumed.batch_status is BatchStatus.COMPLETED
    assert resumed.completed_documents == 2

    # Tenant B orchestrator cannot access/resume Tenant A's batch!
    orch_b = Dex8BatchOrchestrator(st_b.as_isolated_backend(), tenant_context=ctx_b)
    with pytest.raises(Exception):
        orch_b.run_batch(b_c.batch_id, customer_id="tenant_a", resume=True)

    # Tenant B context rejected when inspecting Tenant A's recovered batch diagnostics!
    with pytest.raises(SecurityError):
        inspect_dex_batch_diagnostics(resumed, storage=st_a, context=ctx_b, registry=reg_a)

    # Same-tenant diagnostics confirms recovered checkpoints & zero orphans.
    diag_ok = inspect_dex_batch_diagnostics(resumed, storage=st_a, context=ctx_a, registry=reg_a)
    assert diag_ok.total_documents == 2
    assert not diag_ok.orphan_staging_dirs
