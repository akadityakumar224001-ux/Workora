"""P1.8.2.11 tests that DEX9 publication is owned by the delivery journal."""

from __future__ import annotations

import multiprocessing
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_dex6_financial_and_rules import _make_record
from workora_engine.core.exceptions import InfrastructureError, ProcessingError, SecurityError
from workora_engine.core.models import ExecutionId, JobId
from workora_engine.delivery import ArtifactRegistry, DeliveryService
from workora_engine.delivery.journal import DeliveryState, list_journals, read_journal
import workora_engine.services.document_extraction.dex9_packager as dex9_module
from workora_engine.services.document_extraction import (
    Dex9DocumentInput,
    package_and_publish_dex9,
    retrieve_verified_artifact,
)
from workora_engine.storage import LocalStorageBackend, TenantExecutionContext


_CONTEXT = TenantExecutionContext(
    tenant_id="dex9_journal_tenant",
    org_id="dex9_journal_org",
    actor_id="pytest",
    verified_by_auth_layer=True,
)


def _inputs() -> tuple[Dex9DocumentInput, ...]:
    record = _make_record(doc_id="dex9_doc", sha256="a" * 64)
    return (
        Dex9DocumentInput(
            batch_id="dex9_batch",
            document_id="dex9_doc",
            source_sha256="a" * 64,
            processing_status="COMPLETED",
            pages_processed=1,
            extraction_method_summary="NATIVE",
            canonical_record=record,
        ),
    )


def _setup(root: Path) -> tuple[LocalStorageBackend, ArtifactRegistry, DeliveryService]:
    tenant_root = root / "tenants" / _CONTEXT.tenant_id
    storage = LocalStorageBackend(tenant_root)
    registry = ArtifactRegistry(tenant_root / "registry", context=_CONTEXT)
    return storage, registry, DeliveryService(storage, registry)


def _terminate_after_dex9_link(root_text: str) -> None:
    root = Path(root_text)
    storage, registry, _service = _setup(root)
    original = DeliveryService._publish_journal_target
    count = 0

    def terminate_after_link(self: DeliveryService, *args: Any, **kwargs: Any) -> dict[str, int]:
        nonlocal count
        result = original(self, *args, **kwargs)
        count += 1
        if count == 1:
            os._exit(79)
        return result

    DeliveryService._publish_journal_target = terminate_after_link  # type: ignore[method-assign]
    package_and_publish_dex9(
        _inputs(),
        job_id=JobId("job_" + "a" * 32),
        execution_id=ExecutionId("exec_" + "b" * 32),
        storage=storage,
        registry=registry,
    )


def test_dex9_publication_is_journaled_and_has_no_direct_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, registry, _service = _setup(tmp_path / "workspace")

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("DEX9 attempted a direct publication or registration bypass")

    monkeypatch.setattr(storage, "publish_output", forbidden)
    result = package_and_publish_dex9(
        _inputs(),
        job_id=JobId("job_" + "c" * 32),
        execution_id=ExecutionId("exec_" + "d" * 32),
        storage=storage,
        registry=registry,
    )
    journal = read_journal(storage.root_dir, _CONTEXT.tenant_id, result.package_id)
    assert journal["state"] == DeliveryState.COMPLETED.value
    assert journal["org_id"] == _CONTEXT.org_id
    assert len(journal["targets"]) > len(result.artifact_records)
    assert registry.get_package(result.package_id) is not None
    assert all(registry.get_artifact(a.artifact_id) == a for a in result.artifact_records)
    assert retrieve_verified_artifact(
        result.package_id,
        result.artifact_records[0].artifact_id,
        registry=registry,
        storage=storage,
    )


def test_repeated_dex9_request_requires_completed_journal_and_is_idempotent(
    tmp_path: Path,
) -> None:
    storage, registry, service = _setup(tmp_path / "workspace")
    args = {
        "job_id": JobId("job_" + "c" * 32),
        "execution_id": ExecutionId("exec_" + "d" * 32),
        "storage": storage,
        "registry": registry,
    }
    inputs = _inputs()
    first = package_and_publish_dex9(inputs, **args)
    repeated = package_and_publish_dex9(inputs, **args)
    assert repeated.reused_existing
    assert repeated.package_id == first.package_id
    assert service.ensure_completed_delivery(first.package_id)[0].package_id == first.package_id
    before = tuple((storage.root_dir / key).read_bytes() for key in [
        *[artifact.storage_key for artifact in first.artifact_records],
        first.manifest_key,
        first.readme_key,
    ])
    service.recover_incomplete_deliveries()
    service.recover_incomplete_deliveries()
    after = tuple((storage.root_dir / key).read_bytes() for key in [
        *[artifact.storage_key for artifact in first.artifact_records],
        first.manifest_key,
        first.readme_key,
    ])
    assert after == before


def test_injected_failure_after_first_dex9_link_recovers_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, registry, service = _setup(tmp_path / "workspace")
    original = DeliveryService._publish_journal_target
    count = 0

    def fail_after_link(self: DeliveryService, *args: Any, **kwargs: Any) -> dict[str, int]:
        nonlocal count
        result = original(self, *args, **kwargs)
        count += 1
        if count == 1:
            raise InfrastructureError("injected interruption after DEX9 link")
        return result

    monkeypatch.setattr(DeliveryService, "_publish_journal_target", fail_after_link)
    with pytest.raises(InfrastructureError):
        package_and_publish_dex9(
            _inputs(),
            job_id=JobId("job_" + "e" * 32),
            execution_id=ExecutionId("exec_" + "f" * 32),
            storage=storage,
            registry=registry,
        )
    journal = list_journals(storage.root_dir, _CONTEXT.tenant_id)[0]
    assert journal["state"] == DeliveryState.PUBLISHING.value
    monkeypatch.setattr(DeliveryService, "_publish_journal_target", original)
    outcomes = service.recover_incomplete_deliveries()
    assert outcomes[0]["state"] == DeliveryState.COMPLETED.value
    assert service.ensure_completed_delivery(journal["delivery_id"])[0].package_id == journal[
        "delivery_id"
    ]


def test_partial_metadata_registration_resumes_through_same_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, registry, service = _setup(tmp_path / "workspace")
    original = registry.ensure_package
    failed = False

    def fail_once(record: Any) -> Any:
        nonlocal failed
        if not failed:
            failed = True
            raise InfrastructureError("injected package-record interruption")
        return original(record)

    monkeypatch.setattr(registry, "ensure_package", fail_once)
    with pytest.raises(InfrastructureError):
        package_and_publish_dex9(
            _inputs(),
            job_id=JobId("job_" + "a" * 32),
            execution_id=ExecutionId("exec_" + "b" * 32),
            storage=storage,
            registry=registry,
        )
    journal = list_journals(storage.root_dir, _CONTEXT.tenant_id)[0]
    assert journal["state"] == DeliveryState.REGISTERING_METADATA.value
    monkeypatch.setattr(registry, "ensure_package", original)
    assert service.recover_incomplete_deliveries()[0]["state"] == DeliveryState.COMPLETED.value


def test_corrupt_journal_blocks_repeat_request(tmp_path: Path) -> None:
    storage, registry, _service = _setup(tmp_path / "workspace")
    args = {
        "job_id": JobId("job_" + "c" * 32),
        "execution_id": ExecutionId("exec_" + "d" * 32),
        "storage": storage,
        "registry": registry,
    }
    inputs = _inputs()
    result = package_and_publish_dex9(inputs, **args)
    path = storage.root_dir / "delivery_journal" / _CONTEXT.tenant_id / f"{result.package_id}.json"
    path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError):
        package_and_publish_dex9(inputs, **args)


def test_concurrent_identical_dex9_requests_cannot_duplicate_publication(
    tmp_path: Path,
) -> None:
    storage, registry, _service = _setup(tmp_path / "workspace")
    barrier = threading.Barrier(2)

    def publish() -> str:
        barrier.wait()
        return package_and_publish_dex9(
            _inputs(),
            job_id=JobId("job_" + "e" * 32),
            execution_id=ExecutionId("exec_" + "f" * 32),
            storage=storage,
            registry=registry,
        ).package_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(publish) for _ in range(2)]
        package_ids: list[str] = []
        errors: list[Exception] = []
        for future in results:
            try:
                package_ids.append(future.result(timeout=10))
            except Exception as exc:
                errors.append(exc)
    assert len(package_ids) == 1
    assert len(errors) == 1
    assert len(registry.list_packages()) == 1
    assert list_journals(storage.root_dir, _CONTEXT.tenant_id)[0]["state"] == (
        DeliveryState.COMPLETED.value
    )


def test_staging_failure_creates_no_publication_or_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, registry, _service = _setup(tmp_path / "workspace")

    def fail_staging(*_args: Any, **_kwargs: Any) -> Any:
        raise ProcessingError("injected DEX9 staging failure")

    monkeypatch.setattr(dex9_module, "write_csv_dataset", fail_staging)
    with pytest.raises(ProcessingError):
        package_and_publish_dex9(
            _inputs(),
            job_id=JobId("job_" + "m" * 32),
            execution_id=ExecutionId("exec_" + "n" * 32),
            storage=storage,
            registry=registry,
        )
    assert not list_journals(storage.root_dir, _CONTEXT.tenant_id)
    assert not registry.list_packages()


def test_cross_tenant_and_wrong_organisation_recovery_are_denied(tmp_path: Path) -> None:
    storage, registry, _service = _setup(tmp_path / "workspace")
    result = package_and_publish_dex9(
        _inputs(),
        job_id=JobId("job_" + "1" * 32),
        execution_id=ExecutionId("exec_" + "2" * 32),
        storage=storage,
        registry=registry,
    )
    foreign_context = TenantExecutionContext(
        tenant_id="dex9_other_tenant",
        org_id="dex9_other_org",
        actor_id="pytest",
        verified_by_auth_layer=True,
    )
    foreign_registry = ArtifactRegistry(
        storage.root_dir / "foreign_registry", context=foreign_context
    )
    foreign_service = DeliveryService(storage, foreign_registry)
    assert not list_journals(storage.root_dir, foreign_context.tenant_id)
    with pytest.raises(FileNotFoundError):
        foreign_service.ensure_completed_delivery(result.package_id)

    wrong_org = TenantExecutionContext(
        tenant_id=_CONTEXT.tenant_id,
        org_id="different_org",
        actor_id="pytest",
        verified_by_auth_layer=True,
    )
    wrong_org_registry = ArtifactRegistry(registry._persist_root, context=wrong_org)
    with pytest.raises(SecurityError):
        DeliveryService(storage, wrong_org_registry).ensure_completed_delivery(result.package_id)


def test_destination_mutation_demotes_completed_dex9_delivery(tmp_path: Path) -> None:
    storage, registry, service = _setup(tmp_path / "workspace")
    result = package_and_publish_dex9(
        _inputs(),
        job_id=JobId("job_" + "3" * 32),
        execution_id=ExecutionId("exec_" + "4" * 32),
        storage=storage,
        registry=registry,
    )
    target = storage.root_dir / result.artifact_records[0].storage_key
    target.write_bytes(b"modified after journal completion")
    with pytest.raises(ProcessingError):
        service.ensure_completed_delivery(result.package_id)
    journal = read_journal(storage.root_dir, _CONTEXT.tenant_id, result.package_id)
    assert journal["state"] == DeliveryState.RECOVERY_REQUIRED.value


def test_generic_storage_and_unverified_context_are_rejected(tmp_path: Path) -> None:
    shared = LocalStorageBackend(tmp_path / "shared")
    (shared.root_dir / "tenants").mkdir()
    registry = ArtifactRegistry(tmp_path / "registry", context=_CONTEXT)
    with pytest.raises(SecurityError):
        package_and_publish_dex9(
            (),
            job_id=JobId("job_" + "e" * 32),
            execution_id=ExecutionId("exec_" + "f" * 32),
            storage=shared,
            registry=registry,
        )
    with pytest.raises(SecurityError):
        unverified = TenantExecutionContext(
            tenant_id="dex9_other", org_id="dex9_other_org", actor_id="pytest",
            verified_by_auth_layer=False,
        )
        ArtifactRegistry(tmp_path / "unverified", context=unverified)


def test_actual_subprocess_termination_and_new_process_recovery(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    child = multiprocessing.get_context("fork").Process(
        target=_terminate_after_dex9_link,
        args=(str(root),),
    )
    child.start()
    child.join(timeout=20)
    if child.is_alive():
        child.kill()
        child.join()
        pytest.fail("DEX9 subprocess did not reach the publication boundary")
    assert child.exitcode == 79

    storage, registry, service = _setup(root)
    journals = list_journals(storage.root_dir, _CONTEXT.tenant_id)
    assert len(journals) == 1
    assert journals[0]["state"] == DeliveryState.PUBLISHING.value
    outcome = service.recover_incomplete_deliveries()
    assert outcome[0]["state"] == DeliveryState.COMPLETED.value
    package, artifacts = service.ensure_completed_delivery(journals[0]["delivery_id"])
    assert package.package_id == journals[0]["delivery_id"]
    assert artifacts
