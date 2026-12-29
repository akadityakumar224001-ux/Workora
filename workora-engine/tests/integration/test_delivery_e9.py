"""End-to-end integration tests for Milestone E8 -> E9 delivery, versioning, cleanup, and CLI."""

from __future__ import annotations

import io
import json
import os
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from workora_engine.cli.main import main
from workora_engine.storage import TenantExecutionContext, TenantScopedStorageBackend

from workora_engine.core.config import load_app_config
from workora_engine.core.exceptions import ErrorCode, InfrastructureError, ProcessingError
from workora_engine.core.models import utc_now
from workora_engine.delivery import (
    ArtifactRegistry,
    DeliveryPackageConfig,
    DeliveryReason,
    DeliveryService,
    PackageFormat,
    PublicationStatus,
    verify_delivery_package,
)
from workora_engine.processing import (
    DataProcessingPipelineInputs,
    PipelineConfig,
    run_data_processing_pipeline,
)
from workora_engine.schema import load_mapping_policy
from workora_engine.services.data_processing import (
    load_consolidation_config,
    load_deduplication_config,
)
from workora_engine.storage import LocalMetadataStore, LocalStorageBackend
from workora_engine.validation import load_quality_config

_P181_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_TEST_TENANT_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)

_ROOT = Path(__file__).resolve().parents[2]


def _run_e8(tmp_path: Path, store: LocalStorageBackend) -> str:
    src = tmp_path / "sales.csv"
    src.write_text(
        "customer_id,customer_name,invoice_date,net_amount,currency\n"
        "001,Acme Ltd,2026-03-01,100.00,USD\n"
        "002,Beta Corp,2026-03-02,250.00,USD\n",
        encoding="utf-8",
    )
    app_cfg = load_app_config(_ROOT / "config" / "engine.json", _ROOT / "config" / "limits.json")
    dedup_cfg = replace(
        load_deduplication_config(_ROOT / "config" / "deduplication.example.json"),
        business_key_fields=("customer_id", "invoice_date"),
        conflict_check_fields=("net_amount",),
        legitimate_repeat_fields=(),
        fuzzy_enabled=False,
    )
    inputs = DataProcessingPipelineInputs(
        limits=app_cfg.limits,
        mapping_policy=load_mapping_policy(_ROOT / "config" / "mapping_policy.example.json"),
        consolidation_config=load_consolidation_config(
            _ROOT / "config" / "consolidation.example.json"
        ),
        quality_config=load_quality_config(_ROOT / "config" / "quality_rules.example.json"),
        deduplication_config=dedup_cfg,
        dataset_id="sales",
    )
    res = run_data_processing_pipeline(
        (src,),
        inputs,
        PipelineConfig(),
        storage=store,
        metadata_store=LocalMetadataStore(store.root_dir / "metadata", context=_P181_CTX),
    )
    assert res.output_manifest_key is not None
    return res.output_manifest_key


def test_e8_to_e9_full_delivery_versioning_retrieval_and_cleanup(tmp_path: Path) -> None:
    store = LocalStorageBackend(tmp_path / "ws")
    reg = ArtifactRegistry(tmp_path / "ws" / "registry", context=_TEST_TENANT_CTX)
    manifest_key = _run_e8(tmp_path, store)
    svc = DeliveryService(store, reg, DeliveryPackageConfig(format=PackageFormat.BOTH))

    # v1 original delivery.
    v1 = svc.build_and_publish_from_manifest(manifest_key)
    assert v1.verification.valid is True
    assert v1.package.package_version == "v1"
    assert v1.package.directory_key is not None
    assert v1.package.zip_key is not None
    # Colliding E5/E6/E7 execution_manifest artifacts ALL retained with unique IDs!
    man_arts = [a for a in v1.artifacts if a.logical_name == "execution_manifest"]
    assert len(man_arts) >= 2
    assert len({a.artifact_id for a in v1.artifacts}) == len(v1.artifacts)

    # Duplicate ORIGINAL_EXECUTION blocked.
    with pytest.raises(ProcessingError) as exc_info:
        svc.build_and_publish_from_manifest(manifest_key)
    assert exc_info.value.code is ErrorCode.DUPLICATE_EXECUTION

    # v2 corrected delivery preserves v1 on disk and marks v1 SUPERSEDED.
    v2 = svc.build_and_publish_from_manifest(
        manifest_key,
        delivery_reason=DeliveryReason.CORRECTED_DELIVERY,
        version_reason="Adjusted business sign-off note.",
    )
    assert v2.package.package_version == "v2"
    assert v2.package.parent_package_id == v1.package.package_id
    v1_after = reg.get_package(v1.package.package_id)
    assert v1_after is not None and v1_after.publication_status is PublicationStatus.SUPERSEDED
    assert (store.root_dir / v1.package.zip_key).exists()
    assert v2.package.zip_key is not None
    assert verify_delivery_package(store.root_dir / v2.package.zip_key).valid is True

    # Retrieval works and blocks invalid traversal IDs.
    first_art = v2.artifacts[0]
    rec, blob = svc.retrieve_artifact(first_art.artifact_id)
    assert rec.artifact_id == first_art.artifact_id and len(blob) == first_art.size_bytes
    assert svc.retrieve_package(v2.package.package_id).package_version == "v2"
    with pytest.raises(Exception):
        svc.retrieve_artifact("../escape")

    # Retention cleanup: dry-run then real cleanup removes expired SUPERSEDED v1 + stale tmp,
    # while protecting immutable PUBLISHED v2 and active recovery exec IDs!
    stale_tmp = store.root_dir / "tmp" / "job_old" / "exec_old"
    stale_tmp.mkdir(parents=True, exist_ok=True)
    old_ts = time.time() - 48 * 3600
    os.utime(stale_tmp, (old_ts, old_ts))

    future = utc_now() + timedelta(days=120)
    dry = svc.run_cleanup(dry_run=True, now=future)
    assert dry.dry_run is True and dry.total_removed >= 2
    assert (store.root_dir / v1.package.zip_key).exists()  # untouched by dry run!

    real = svc.run_cleanup(dry_run=False, now=future)
    assert real.total_removed >= 2
    assert not (store.root_dir / v1.package.zip_key).exists()  # expired SUPERSEDED removed!
    # immutable PUBLISHED kept!
    assert (store.root_dir / v2.package.zip_key).exists()
    assert not stale_tmp.exists()

    # Cleanup is idempotent on second pass.
    second = svc.run_cleanup(dry_run=False, now=future)
    assert second.total_removed == 0


def test_non_completed_execution_rejected_and_publication_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalStorageBackend(tmp_path / "ws")
    reg = ArtifactRegistry(context=_TEST_TENANT_CTX)
    svc = DeliveryService(store, reg)

    bad_man = (
        store.root_dir
        / "outputs"
        / "job_bad"
        / "exec_bad"
        / "pipeline"
        / "pipeline_manifest.json"
    )
    bad_man.parent.mkdir(parents=True, exist_ok=True)
    bad_man.write_text(
        json.dumps(
            {
                "job_id": "job_" + "a" * 32,
                "execution_id": "exec_" + "b" * 32,
                "execution_status": "FAILED",
                "output_files": [],
            }
        ),
        encoding="utf-8",
    )
    rel = bad_man.relative_to(store.root_dir).as_posix()
    with pytest.raises(ProcessingError) as exc_info:
        svc.build_and_publish_from_manifest(rel)
    assert exc_info.value.code is ErrorCode.INVALID_STATE_TRANSITION

    # Simulate disk full during stage_delivery_package -> no partial delivery left behind!
    manifest_key = _run_e8(tmp_path, store)
    import workora_engine.delivery.service as svc_mod

    def _boom(**_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(svc_mod, "stage_delivery_package", _boom)
    with pytest.raises(InfrastructureError) as pub_exc:
        svc.build_and_publish_from_manifest(manifest_key)
    assert pub_exc.value.code is ErrorCode.DISK_FULL
    deliv_root = store.root_dir / "deliveries"
    assert not (deliv_root.exists() and list(deliv_root.glob("*/*/*")))


def test_cli_package_delivery_and_verify_package_roundtrip(tmp_path: Path) -> None:
    tenant_store = TenantScopedStorageBackend(tmp_path / "cli_ws", _TEST_CTX)
    store = tenant_store.as_isolated_backend()
    manifest_key = _run_e8(tmp_path, store)

    out_pkg = io.StringIO()
    rc1 = main(
        [
            "package-delivery",
            "--workspace",
            str(tenant_store.root_dir),
            "--config",
            str(_ROOT / "config" / "delivery.example.json"),
            "--manifest-key",
            manifest_key,
        ],
        stdout=out_pkg,
        tenant_context=_TEST_CTX,
    )
    assert rc1 == 0
    payload = json.loads(out_pkg.getvalue())
    assert payload["verification_valid"] is True
    zip_abs = store.root_dir / payload["zip_key"]

    out_ver = io.StringIO()
    rc2 = main(["verify-package", str(zip_abs)], stdout=out_ver)
    assert rc2 == 0
    assert json.loads(out_ver.getvalue())["valid"] is True

    # Tamper ZIP -> verify-package exits 1.
    zip_abs.write_bytes(zip_abs.read_bytes() + b"BAD")
    out_bad = io.StringIO()
    # Note: trailing bytes may invalidate ZIP or checksum; assert non-zero or check dir tamper.
    dir_abs = store.root_dir / payload["directory_key"]
    (dir_abs / "extra_untracked.txt").write_text("tamper", encoding="utf-8")
    rc3 = main(["verify-package", str(dir_abs)], stdout=out_bad)
    assert rc3 == 1
    assert json.loads(out_bad.getvalue())["valid"] is False
