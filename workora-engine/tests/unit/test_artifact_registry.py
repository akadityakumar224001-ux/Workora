"""Unit tests for Milestone E9 ArtifactRegistry, immutability, versioning, and audit."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.models import utc_now
from workora_engine.delivery import (
    ArtifactRecord,
    ArtifactRegistry,
    ArtifactType,
    ArtifactValidationStatus,
    DeliveryReason,
    PackageRecord,
    PublicationStatus,
)
from workora_engine.storage import TenantExecutionContext

_TEST_CTX = TenantExecutionContext(
    tenant_id="test_tenant", org_id="test_org", actor_id="pytest", verified_by_auth_layer=True
)


def _art(
    aid: str,
    *,
    key: str = "outputs/j1/e1/data.csv",
    atype: ArtifactType = ArtifactType.CONSOLIDATED_DATA,
    job_id: str = "job_1",
    exec_id: str = "exec_1",
    sha: str | None = None,
) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=aid,
        execution_id=exec_id,
        job_id=job_id,
        artifact_name="data.csv",
        logical_name="consolidated_csv",
        artifact_type=atype,
        original_filename="data.csv",
        storage_key=key,
        file_format="csv",
        mime_type="text/csv",
        size_bytes=42,
        sha256=sha if sha is not None else "a" * 64,
        created_at=utc_now(),
        artifact_version="v1",
        source_stage="STANDARDISATION_CONSOLIDATION",
        lineage_ref=f"{exec_id}:consolidate",
        validation_status=ArtifactValidationStatus.VALID,
        publication_status=PublicationStatus.PUBLISHED,
        tenant_id=_TEST_CTX.tenant_id,
    )


def _pkg(
    pid: str,
    *,
    ver: int = 1,
    parent: str | None = None,
    job_id: str = "job_1",
    exec_id: str = "exec_1",
) -> PackageRecord:
    return PackageRecord(
        package_id=pid,
        package_version=f"v{ver}",
        version_number=ver,
        job_id=job_id,
        execution_id=exec_id,
        delivery_reason=(
            DeliveryReason.ORIGINAL_EXECUTION
            if parent is None
            else DeliveryReason.CORRECTED_DELIVERY
        ),
        version_reason="test",
        parent_package_id=parent,
        replaced_by_package_id=None,
        directory_key=f"deliveries/{job_id}/{pid}/v{ver}/WORKORA_DELIVERY",
        zip_key=None,
        manifest_key=f"deliveries/{job_id}/{pid}/v{ver}/WORKORA_DELIVERY/DELIVERY_MANIFEST.json",
        readme_key=f"deliveries/{job_id}/{pid}/v{ver}/WORKORA_DELIVERY/README.txt",
        content_tree_sha256="b" * 64,
        zip_sha256=None,
        manifest_sha256="c" * 64,
        total_size_bytes=100,
        artifact_ids=("art_1",),
        publication_status=PublicationStatus.PUBLISHED,
        tenant_id=_TEST_CTX.tenant_id,
    )


def test_registry_crud_duplicates_validation_and_reload(tmp_path: Path) -> None:
    rdir = tmp_path / "registry"
    reg = ArtifactRegistry(rdir, context=_TEST_CTX)
    a1 = _art("art_1")
    reg.register_artifact(a1)

    with pytest.raises(ProcessingError) as exc_info:
        reg.register_artifact(a1)
    assert exc_info.value.code is ErrorCode.DUPLICATE_EXECUTION

    with pytest.raises(SecurityError):
        reg.register_artifact(_art("art_bad", key="../escape.csv"))

    with pytest.raises(ProcessingError):
        reg.register_artifact(_art("art_bad_sha", sha="short"))

    p1 = _pkg("pkg_1", ver=1)
    p2 = _pkg("pkg_2", ver=2, parent="pkg_1")
    reg.register_package(p1)
    with pytest.raises(ProcessingError) as exc_info:
        reg.register_package(p1)
    assert exc_info.value.code is ErrorCode.DUPLICATE_EXECUTION
    reg.register_package(p2)

    old_p = reg.get_package("pkg_1")
    assert old_p is not None
    assert old_p.publication_status is PublicationStatus.SUPERSEDED
    assert old_p.replaced_by_package_id == "pkg_2"

    reg.mark_artifact_replaced("art_1", "art_2")
    a1_after = reg.get_artifact("art_1")
    assert a1_after is not None and a1_after.replaced_by_artifact_id == "art_2"

    # Reload from disk and verify persistence & filters.
    reg2 = ArtifactRegistry(rdir, context=_TEST_CTX)
    assert reg2.get_artifact("art_1") is not None
    assert len(reg2.list_artifacts(artifact_type=ArtifactType.CONSOLIDATED_DATA)) == 1
    assert len(reg2.list_packages(package_version="v2")) == 1
    assert reg2.next_version_number("job_1") == 3
    assert len(reg2.get_audit_log()) >= 4


def test_registry_thread_safety(tmp_path: Path) -> None:
    reg = ArtifactRegistry(tmp_path / "reg_mt", context=_TEST_CTX)
    errors: list[BaseException] = []

    def _add(i: int) -> None:
        try:
            reg.register_artifact(_art(f"art_{i:03d}"))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_add, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(reg.list_artifacts()) == 12
