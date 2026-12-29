"""Independent audit regressions for delivery recovery and publication boundaries."""

from __future__ import annotations

import errno
import hashlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
import stat

import pytest

from workora_engine.core.exceptions import InfrastructureError, ProcessingError, SecurityError
from workora_engine.core.models import utc_now
from workora_engine.delivery import (
    ArtifactRecord,
    ArtifactRegistry,
    ArtifactType,
    ArtifactValidationStatus,
    DeliveryPackageConfig,
    DeliveryReason,
    DeliveryService,
    PublicationStatus,
)
from workora_engine.delivery.journal import (
    DeliveryState,
    read_journal,
    transition,
    write_journal,
)
from workora_engine.storage import LocalStorageBackend, TenantExecutionContext
from workora_engine.delivery.service import _delivery_identity
from workora_engine.operations.recovery import cleanup_orphaned_temp_resources


_CONTEXT = TenantExecutionContext(
    tenant_id="audit_tenant",
    org_id="audit_org",
    actor_id="pytest",
    verified_by_auth_layer=True,
)


def _service(root: Path) -> DeliveryService:
    storage = LocalStorageBackend(root)
    registry = ArtifactRegistry(root / "registry", context=_CONTEXT)
    return DeliveryService(storage, registry, DeliveryPackageConfig())


def _target(root: Path, content: bytes = b"expected") -> tuple[DeliveryService, dict[str, object]]:
    service = _service(root)
    source = root / "tmp" / "job_a" / "exec_a" / "delivery_staging" / "pkg_a" / "file.txt"
    destination = root / "deliveries" / "job_a" / "pkg_a" / "v1" / "file.txt"
    source.parent.mkdir(parents=True)
    source.write_bytes(content)
    target: dict[str, object] = {
        "source": source.relative_to(root).as_posix(),
        "destination": destination.relative_to(root).as_posix(),
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    return service, target


def test_transition_matrix_rejects_invalid_and_backward_transitions() -> None:
    expected = {
        DeliveryState.PREPARING: {DeliveryState.STAGED, DeliveryState.RECOVERY_REQUIRED},
        DeliveryState.STAGED: {DeliveryState.PUBLISHING, DeliveryState.RECOVERY_REQUIRED},
        DeliveryState.PUBLISHING: {
            DeliveryState.FILES_PUBLISHED,
            DeliveryState.RECOVERY_REQUIRED,
        },
        DeliveryState.FILES_PUBLISHED: {
            DeliveryState.REGISTERING_METADATA,
            DeliveryState.RECOVERY_REQUIRED,
        },
        DeliveryState.REGISTERING_METADATA: {
            DeliveryState.COMPLETED,
            DeliveryState.RECOVERY_REQUIRED,
        },
        DeliveryState.COMPLETED: {DeliveryState.RECOVERY_REQUIRED},
        DeliveryState.RECOVERY_REQUIRED: set(),
    }
    for state, allowed in expected.items():
        journal = {"state": state.value}
        for next_state in DeliveryState:
            if next_state in allowed:
                assert transition(journal, next_state)["state"] == next_state.value
            else:
                with pytest.raises(ValueError):
                    transition(journal, next_state)


def test_journal_checksum_tamper_and_truncated_json_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    journal = {
        "schema_version": 1,
        "tenant_id": _CONTEXT.tenant_id,
        "org_id": _CONTEXT.org_id,
        "delivery_id": "pkg_a",
        "job_id": "job_a",
        "execution_id": "exec_a",
        "package_version": "v1",
        "state": DeliveryState.PREPARING.value,
        "stage_dir": "tmp/job_a/exec_a/delivery_staging/pkg_a",
        "destination_dir": "deliveries/job_a/pkg_a/v1",
        "targets": [],
    }
    path = write_journal(root, _CONTEXT.tenant_id, journal)
    path.write_text("{truncated", encoding="utf-8")
    with pytest.raises(ValueError):
        read_journal(root, _CONTEXT.tenant_id, "pkg_a")
    path = write_journal(root, _CONTEXT.tenant_id, journal)
    raw = path.read_text(encoding="utf-8").replace('"job_a"', '"job_b"', 1)
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError):
        read_journal(root, _CONTEXT.tenant_id, "pkg_a")


def test_journal_parent_symlink_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    journal = {
        "schema_version": 1,
        "tenant_id": _CONTEXT.tenant_id,
        "org_id": _CONTEXT.org_id,
        "delivery_id": "pkg_a",
        "job_id": "job_a",
        "execution_id": "exec_a",
        "package_version": "v1",
        "state": DeliveryState.PREPARING.value,
        "stage_dir": "tmp/job_a/exec_a/delivery_staging/pkg_a",
        "destination_dir": "deliveries/job_a/pkg_a/v1",
        "targets": [],
    }
    write_journal(root, _CONTEXT.tenant_id, journal)
    base = root / "delivery_journal"
    moved = root / "journal_saved"
    base.rename(moved)
    outside = tmp_path / "outside"
    outside.mkdir()
    base.symlink_to(outside, target_is_directory=True)
    with pytest.raises(SecurityError):
        read_journal(root, _CONTEXT.tenant_id, "pkg_a")


def test_publication_is_atomic_no_overwrite_and_links_expected_inode(tmp_path: Path) -> None:
    service, target = _target(tmp_path / "root")
    source = tmp_path / "root" / str(target["source"])
    destination = tmp_path / "root" / str(target["destination"])
    service._publish_journal_target(tmp_path / "root", target)
    assert destination.read_bytes() == b"expected"
    assert os.stat(source).st_ino == os.stat(destination).st_ino

    destination.write_bytes(b"unrelated")
    with pytest.raises(ProcessingError):
        service._publish_journal_target(tmp_path / "root", target)
    assert destination.read_bytes() == b"unrelated"


def test_identical_unowned_destination_is_not_adopted(tmp_path: Path) -> None:
    root = tmp_path / "root"
    service, target = _target(root)
    destination = root / str(target["destination"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"expected")
    source = root / str(target["source"])
    assert os.stat(source).st_ino != os.stat(destination).st_ino
    with pytest.raises(ProcessingError):
        service._publish_journal_target(root, target)
    assert destination.read_bytes() == b"expected"


@pytest.mark.parametrize("substitution", ["staging", "destination"])
def test_symlink_directory_substitution_fails_closed(
    tmp_path: Path,
    substitution: str,
) -> None:
    root = tmp_path / "root"
    service, target = _target(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    if substitution == "staging":
        source_parent = root / "tmp" / "job_a" / "exec_a" / "delivery_staging"
        source_parent.rename(source_parent.with_name("saved_staging"))
        source_parent.symlink_to(outside, target_is_directory=True)
    else:
        destination_parent = root / "deliveries" / "job_a" / "pkg_a" / "v1"
        destination_parent.parent.mkdir(parents=True, exist_ok=True)
        destination_parent.symlink_to(outside, target_is_directory=True)

    with pytest.raises(SecurityError):
        service._publish_journal_target(root, target)
    assert list(outside.iterdir()) == []


def test_source_mutation_between_hash_and_link_never_completes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    service, target = _target(root)
    source = root / str(target["source"])
    real_link = os.link
    changed = False

    def mutate_then_link(*args: object, **kwargs: object) -> None:
        nonlocal changed
        if not changed:
            changed = True
            source.write_bytes(b"changed after verification")
        real_link(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "link", mutate_then_link)
    monkeypatch.setattr(os, "supports_dir_fd", set(os.supports_dir_fd) | {mutate_then_link})
    with pytest.raises(ProcessingError):
        service._publish_journal_target(root, target)
    assert changed
    assert (root / str(target["destination"])).read_bytes() == b"changed after verification"


@pytest.mark.parametrize("error_number", [errno.EOPNOTSUPP, errno.EXDEV])
def test_unsupported_or_cross_filesystem_link_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_number: int,
) -> None:
    root = tmp_path / "root"
    service, target = _target(root)

    def unsupported(*_args: object, **_kwargs: object) -> None:
        raise OSError(error_number, "injected hard-link limitation")

    monkeypatch.setattr(os, "link", unsupported)
    monkeypatch.setattr(os, "supports_dir_fd", set(os.supports_dir_fd) | {unsupported})
    if error_number == errno.EXDEV:
        with pytest.raises(InfrastructureError):
            service._publish_journal_target(root, target)
    else:
        with pytest.raises(OSError):
            service._publish_journal_target(root, target)
    assert not (root / str(target["destination"])).exists()


def test_concurrent_identical_publications_converge_without_overwrite(tmp_path: Path) -> None:
    root = tmp_path / "root"
    service, target = _target(root)
    barrier = threading.Barrier(2)

    def publish() -> None:
        barrier.wait()
        service._publish_journal_target(root, target)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(publish) for _ in range(2)]
        for future in futures:
            future.result(timeout=5)
    assert (root / str(target["destination"])).read_bytes() == b"expected"


def test_identity_digest_uses_canonical_json_and_changes_with_source_hash() -> None:
    sources = [
        {"storage_key": "inputs/b", "logical_name": "b", "size_bytes": 8, "sha256": "a" * 64},
        {"storage_key": "inputs/a", "logical_name": "a", "size_bytes": 4, "sha256": "b" * 64},
    ]

    def identity(
        *,
        tenant_id: str = "tenant_a",
        config: str = "config_a",
        parent: str | None = None,
        items: list[dict[str, object]] = sources,
    ) -> str:
        return _delivery_identity(
            tenant_id=tenant_id,
            job_id="job_a",
            execution_id="exec_a",
            reason=DeliveryReason.ORIGINAL_EXECUTION,
            config_fingerprint=config,
            explicit_parent_package_id=parent,
            source_entries=items,
        )

    assert identity() == identity(items=list(reversed(sources)))
    assert identity() != identity(tenant_id="tenant_b")
    assert identity() != identity(config="config_b")
    assert identity() != identity(parent="pkg_parent")
    changed = [*sources]
    changed[0] = {**changed[0], "sha256": "c" * 64}
    assert identity() != identity(items=changed)


def test_registry_post_replace_directory_sync_error_is_reconcilable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "registry"
    registry = ArtifactRegistry(root, context=_CONTEXT)
    record = ArtifactRecord(
        artifact_id="artifact_sync_test",
        execution_id="exec_a",
        job_id="job_a",
        artifact_name="data.csv",
        logical_name="data",
        artifact_type=ArtifactType.PROCESSED_DATA,
        original_filename="data.csv",
        storage_key="outputs/job_a/exec_a/data.csv",
        file_format="csv",
        mime_type="text/csv",
        size_bytes=8,
        sha256="a" * 64,
        created_at=utc_now(),
        artifact_version="v1",
        source_stage="test",
        lineage_ref="exec_a:test",
        validation_status=ArtifactValidationStatus.VALID,
        publication_status=PublicationStatus.PUBLISHED,
        tenant_id=_CONTEXT.tenant_id,
    )
    real_fsync = os.fsync
    directory_failed = False

    def fail_directory_sync(fd: int) -> None:
        nonlocal directory_failed
        if stat.S_ISDIR(os.fstat(fd).st_mode) and not directory_failed:
            directory_failed = True
            raise OSError(errno.EIO, "injected parent-directory sync failure")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory_sync)
    with pytest.raises(InfrastructureError):
        registry.ensure_artifact(record)
    monkeypatch.undo()
    restarted = ArtifactRegistry(root, context=_CONTEXT)
    assert restarted.ensure_artifact(record) == record
    assert restarted.get_artifact(record.artifact_id) == record


def test_orphan_cleanup_preserves_delivery_staging(tmp_path: Path) -> None:
    root = tmp_path / "root"
    storage = LocalStorageBackend(root)
    execution = root / "tmp" / "job_a" / "exec_a"
    delivery_stage = execution / "delivery_staging" / "pkg_a"
    delivery_stage.mkdir(parents=True)
    stale = (utc_now() - timedelta(days=3)).timestamp()
    os.utime(execution, (stale, stale))

    result = cleanup_orphaned_temp_resources(
        storage,
        retention_hours=1,
        dry_run=False,
        now=utc_now(),
    )
    assert delivery_stage.exists()
    assert any(action.action == "SKIP_DELIVERY_RECOVERY" for action in result.actions)
