"""Delivery journal restart-recovery and idempotency checks."""

from __future__ import annotations

import multiprocessing
import os
from dataclasses import replace
from pathlib import Path

import pytest

from workora_engine.core.config import load_app_config
from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.delivery import (
    ArtifactRegistry,
    DeliveryPackageConfig,
    DeliveryReason,
    DeliveryService,
    PackageFormat,
)
from workora_engine.delivery.journal import DeliveryState, list_journals
import workora_engine.delivery.service as delivery_service_module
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
from workora_engine.storage import (
    LocalMetadataStore,
    LocalStorageBackend,
    TenantExecutionContext,
)
from workora_engine.validation import load_quality_config


_CONTEXT = TenantExecutionContext(
    tenant_id="journal_test_tenant",
    org_id="journal_test_org",
    actor_id="pytest",
    verified_by_auth_layer=True,
)
_ROOT = Path(__file__).resolve().parents[2]


def _setup(tmp_path: Path) -> tuple[LocalStorageBackend, ArtifactRegistry, DeliveryService, str]:
    root = tmp_path / "workspace"
    storage = LocalStorageBackend(root)
    source = tmp_path / "source.csv"
    source.write_text(
        "customer_id,customer_name,invoice_date,net_amount,currency\n"
        "001,Acme Ltd,2026-03-01,100.00,USD\n"
        "002,Beta Corp,2026-03-02,250.00,USD\n",
        encoding="utf-8",
    )
    app_config = load_app_config(
        _ROOT / "config" / "engine.json", _ROOT / "config" / "limits.json"
    )
    dedup = replace(
        load_deduplication_config(_ROOT / "config" / "deduplication.example.json"),
        business_key_fields=("customer_id", "invoice_date"),
        conflict_check_fields=("net_amount",),
        legitimate_repeat_fields=(),
        fuzzy_enabled=False,
    )
    inputs = DataProcessingPipelineInputs(
        limits=app_config.limits,
        mapping_policy=load_mapping_policy(_ROOT / "config" / "mapping_policy.example.json"),
        consolidation_config=load_consolidation_config(
            _ROOT / "config" / "consolidation.example.json"
        ),
        quality_config=load_quality_config(_ROOT / "config" / "quality_rules.example.json"),
        deduplication_config=dedup,
        dataset_id="journal_sales",
    )
    result = run_data_processing_pipeline(
        (source,),
        inputs,
        PipelineConfig(),
        storage=storage,
        metadata_store=LocalMetadataStore(root / "metadata", context=_CONTEXT),
    )
    assert result.output_manifest_key is not None
    registry = ArtifactRegistry(root / "registry", context=_CONTEXT)
    service = DeliveryService(storage, registry, DeliveryPackageConfig(format=PackageFormat.BOTH))
    return storage, registry, service, result.output_manifest_key


def _terminate_during_publication(
    base_text: str,
    entered: object,
    manifest_result: object,
    continue_event: object,
) -> None:
    storage, _registry, service, manifest_key = _setup(Path(base_text))
    manifest_result.put(manifest_key)  # type: ignore[attr-defined]
    original_publish = service._publish_journal_target
    published_once = False

    def pause_after_link(root: Path, target: dict[str, object]) -> None:
        nonlocal published_once
        original_publish(root, target)  # type: ignore[arg-type]
        if not published_once:
            published_once = True
            entered.set()  # type: ignore[attr-defined]
            continue_event.wait(60)  # type: ignore[attr-defined]

    service._publish_journal_target = pause_after_link  # type: ignore[method-assign]
    service.build_and_publish_from_manifest(manifest_key)


def test_successful_delivery_is_journaled_and_recovery_is_read_only(tmp_path: Path) -> None:
    storage, registry, service, manifest_key = _setup(tmp_path)
    result = service.build_and_publish_from_manifest(manifest_key)

    journals = list_journals(storage.root_dir, _CONTEXT.tenant_id)
    assert len(journals) == 1
    assert journals[0]["state"] == DeliveryState.COMPLETED.value
    before = (storage.root_dir / result.package.zip_key).read_bytes()
    assert service.recover_incomplete_deliveries()[0]["outcome"] == "already_complete"
    assert (storage.root_dir / result.package.zip_key).read_bytes() == before
    assert len(registry.list_artifacts()) == len(result.artifacts)


def test_partial_file_publication_recovers_after_service_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, registry, service, manifest_key = _setup(tmp_path)
    original_publish = service._publish_journal_target
    count = 0

    def fail_after_one(root: Path, target: dict[str, object]) -> None:
        nonlocal count
        original_publish(root, target)  # type: ignore[arg-type]
        count += 1
        if count == 1:
            raise RuntimeError("injected interruption after first file link")

    monkeypatch.setattr(service, "_publish_journal_target", fail_after_one)
    with pytest.raises(RuntimeError):
        service.build_and_publish_from_manifest(manifest_key)
    monkeypatch.undo()

    restarted_registry = ArtifactRegistry(storage.root_dir / "registry", context=_CONTEXT)
    restarted = DeliveryService(storage, restarted_registry)
    recovered = restarted.recover_incomplete_deliveries()
    assert recovered[0]["state"] == DeliveryState.COMPLETED.value
    assert recovered[0]["outcome"] == "recovered"
    assert len(restarted_registry.list_packages()) == 1
    assert len(restarted_registry.list_artifacts()) > 0
    assert restarted.recover_incomplete_deliveries()[0]["outcome"] == "already_complete"


def test_actual_process_termination_during_publication_recovers(
    tmp_path: Path,
) -> None:
    context = multiprocessing.get_context("spawn")
    entered = context.Event()
    continue_event = context.Event()
    manifest_result = context.Queue()
    worker = context.Process(
        target=_terminate_during_publication,
        args=(str(tmp_path), entered, manifest_result, continue_event),
    )
    worker.start()
    manifest_key = manifest_result.get(timeout=30)
    assert entered.wait(30)
    worker.terminate()
    worker.join(10)
    assert not worker.is_alive()
    assert worker.exitcode is not None and worker.exitcode != 0

    root = tmp_path / "workspace"
    storage = LocalStorageBackend(root)
    registry = ArtifactRegistry(root / "registry", context=_CONTEXT)
    service = DeliveryService(storage, registry)
    journal = list_journals(root, _CONTEXT.tenant_id)[0]
    assert journal["state"] == DeliveryState.PUBLISHING.value
    recovered = service.recover_incomplete_deliveries()
    assert recovered[0]["state"] == DeliveryState.COMPLETED.value
    assert recovered[0]["outcome"] == "recovered"
    assert manifest_key
    assert len(registry.list_packages()) == 1


def test_staged_state_recovers_before_first_destination_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, registry, service, manifest_key = _setup(tmp_path)
    original_transition = delivery_service_module.transition

    def stop_before_publishing(
        journal: dict[str, object], state: DeliveryState
    ) -> dict[str, object]:
        if state is DeliveryState.PUBLISHING:
            raise RuntimeError("injected before first publication")
        return original_transition(journal, state)  # type: ignore[arg-type]

    monkeypatch.setattr(delivery_service_module, "transition", stop_before_publishing)
    with pytest.raises(RuntimeError):
        service.build_and_publish_from_manifest(manifest_key)
    monkeypatch.undo()
    journal = list_journals(storage.root_dir, _CONTEXT.tenant_id)[0]
    assert journal["state"] == DeliveryState.STAGED.value
    assert registry.list_packages() == ()

    restarted = DeliveryService(
        storage, ArtifactRegistry(storage.root_dir / "registry", context=_CONTEXT)
    )
    outcome = restarted.recover_incomplete_deliveries()
    assert outcome[0]["outcome"] == "recovered"
    assert outcome[0]["state"] == DeliveryState.COMPLETED.value


@pytest.mark.parametrize("tamper", ["missing_stage", "modified_stage", "destination_symlink"])
def test_ambiguous_file_state_is_preserved_and_escalated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper: str,
) -> None:
    storage, _registry, service, manifest_key = _setup(tmp_path)
    original_transition = delivery_service_module.transition

    def stop_before_publishing(
        journal: dict[str, object], state: DeliveryState
    ) -> dict[str, object]:
        if state is DeliveryState.PUBLISHING:
            raise RuntimeError("injected before first publication")
        return original_transition(journal, state)  # type: ignore[arg-type]

    monkeypatch.setattr(delivery_service_module, "transition", stop_before_publishing)
    with pytest.raises(RuntimeError):
        service.build_and_publish_from_manifest(manifest_key)
    monkeypatch.undo()
    journal = list_journals(storage.root_dir, _CONTEXT.tenant_id)[0]
    target = journal["targets"][0]
    source = storage.root_dir / target["source"]
    destination = storage.root_dir / target["destination"]
    outside = tmp_path / "outside"
    if tamper == "missing_stage":
        source.unlink()
    elif tamper == "modified_stage":
        source.write_bytes(b"modified staged data")
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        outside.write_bytes(b"outside target")
        destination.symlink_to(outside)

    outcome = service.recover_incomplete_deliveries()
    assert outcome[0]["state"] == DeliveryState.RECOVERY_REQUIRED.value
    if tamper == "destination_symlink":
        assert outside.read_bytes() == b"outside target"


@pytest.mark.parametrize(
    "failure_point", ["before_metadata", "during_metadata", "before_completed"]
)
def test_metadata_boundaries_resume_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
) -> None:
    storage, registry, service, manifest_key = _setup(tmp_path)
    if failure_point == "before_metadata":
        def fail_ensure(_record: object) -> None:
            raise RuntimeError("injected before artifact metadata")

        monkeypatch.setattr(registry, "ensure_artifact", fail_ensure)
    elif failure_point == "during_metadata":
        original_ensure = registry.ensure_artifact
        count = 0

        def fail_after_one(record: object) -> object:
            nonlocal count
            value = original_ensure(record)  # type: ignore[arg-type]
            count += 1
            if count == 1:
                raise RuntimeError("injected during artifact metadata")
            return value

        monkeypatch.setattr(registry, "ensure_artifact", fail_after_one)
    else:
        original_package = registry.ensure_package

        def fail_before_complete(package: object) -> object:
            original_package(package)  # type: ignore[arg-type]
            raise RuntimeError("injected before journal completion")

        monkeypatch.setattr(registry, "ensure_package", fail_before_complete)

    with pytest.raises(RuntimeError):
        service.build_and_publish_from_manifest(manifest_key)
    monkeypatch.undo()
    result = service.recover_incomplete_deliveries()
    assert result[0]["state"] == DeliveryState.COMPLETED.value
    artifact_count = len(registry.list_artifacts())
    package_count = len(registry.list_packages())
    audit_count = len(registry.get_audit_log())
    assert len(registry.list_artifacts()) == artifact_count
    assert len(registry.list_packages()) == package_count == 1
    assert service.recover_incomplete_deliveries()[0]["outcome"] == "already_complete"
    assert len(registry.get_audit_log()) == audit_count


def test_staging_failure_cleans_only_owned_stage_and_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, _registry, service, manifest_key = _setup(tmp_path)

    def fail_staging(**_kwargs: object) -> object:
        raise OSError("injected staging failure")

    monkeypatch.setattr("workora_engine.delivery.service.stage_delivery_package", fail_staging)
    with pytest.raises(InfrastructureError):
        service.build_and_publish_from_manifest(manifest_key)
    monkeypatch.undo()
    outcome = service.recover_incomplete_deliveries()
    assert outcome[0]["outcome"] == "retry_ready"
    result = service.build_and_publish_from_manifest(manifest_key)
    assert result.package.package_id


def test_corrupt_journal_fails_closed_and_cross_tenant_is_not_enumerated(
    tmp_path: Path,
) -> None:
    storage, _registry, service, _manifest_key = _setup(tmp_path)
    tenant_dir = storage.root_dir / "delivery_journal" / _CONTEXT.tenant_id
    tenant_dir.mkdir(parents=True)
    corrupt = tenant_dir / "pkg_corrupt.json"
    corrupt.write_text('{"state":', encoding="utf-8")
    with pytest.raises((ValueError, OSError)):
        service.recover_incomplete_deliveries()

    foreign = TenantExecutionContext(
        tenant_id="journal_other_tenant",
        org_id="journal_other_org",
        actor_id="pytest",
        verified_by_auth_layer=True,
    )
    foreign_registry = ArtifactRegistry(context=foreign)
    foreign_service = DeliveryService(storage, foreign_registry)
    assert foreign_service.recover_incomplete_deliveries() == ()


def test_cross_tenant_journal_cannot_be_replayed_by_other_service(tmp_path: Path) -> None:
    storage, _registry, service, manifest_key = _setup(tmp_path)
    result = service.build_and_publish_from_manifest(manifest_key)
    journal = list_journals(storage.root_dir, _CONTEXT.tenant_id)[0]
    foreign = TenantExecutionContext(
        tenant_id="journal_other_tenant",
        org_id="journal_other_org",
        actor_id="pytest",
        verified_by_auth_layer=True,
    )
    other_service = DeliveryService(storage, ArtifactRegistry(context=foreign))
    with pytest.raises(SecurityError) as error:
        other_service._recover_journal(journal)
    assert error.value.code is ErrorCode.ACCESS_VIOLATION
    assert result.package.tenant_id == _CONTEXT.tenant_id

    other_org = TenantExecutionContext(
        tenant_id=_CONTEXT.tenant_id,
        org_id="different_org",
        actor_id="pytest",
        verified_by_auth_layer=True,
    )
    wrong_org = DeliveryService(storage, ArtifactRegistry(context=other_org))
    with pytest.raises(SecurityError):
        wrong_org._recover_journal(journal)


def test_existing_delivery_identity_is_not_overwritten(tmp_path: Path) -> None:
    _storage, registry, service, manifest_key = _setup(tmp_path)
    first = service.build_and_publish_from_manifest(manifest_key)
    with pytest.raises(ProcessingError):
        service.build_and_publish_from_manifest(manifest_key)
    assert first.package.package_version == "v1"
    corrected = service.build_and_publish_from_manifest(
        manifest_key,
        delivery_reason=DeliveryReason.CORRECTED_DELIVERY,
        version_reason="Reviewed correction",
    )
    with pytest.raises(ProcessingError):
        service.build_and_publish_from_manifest(
            manifest_key,
            delivery_reason=DeliveryReason.CORRECTED_DELIVERY,
            version_reason="Reviewed correction",
        )
    assert corrected.package.package_version == "v2"
    assert len(registry.list_packages()) == 2


def test_completed_delivery_with_missing_published_file_is_escalated(
    tmp_path: Path,
) -> None:
    storage, _registry, service, manifest_key = _setup(tmp_path)
    result = service.build_and_publish_from_manifest(manifest_key)
    assert result.package.zip_key is not None
    (storage.root_dir / result.package.zip_key).unlink()

    outcome = service.recover_incomplete_deliveries()
    assert outcome[0]["state"] == DeliveryState.RECOVERY_REQUIRED.value
    assert outcome[0]["outcome"] == "escalation_required"


def test_completed_delivery_rejects_same_content_replaced_inode(tmp_path: Path) -> None:
    storage, _registry, service, manifest_key = _setup(tmp_path)
    result = service.build_and_publish_from_manifest(manifest_key)
    assert result.package.zip_key is not None
    destination = storage.root_dir / result.package.zip_key
    replacement = tmp_path / "replacement.zip"
    replacement.write_bytes(destination.read_bytes())
    os.replace(replacement, destination)

    outcome = service.recover_incomplete_deliveries()
    assert outcome[0]["state"] == DeliveryState.RECOVERY_REQUIRED.value
    assert outcome[0]["outcome"] == "escalation_required"


def test_conflicting_destination_is_preserved_and_journal_escalates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, _registry, service, manifest_key = _setup(tmp_path)
    original_transition = delivery_service_module.transition
    collision_path: Path | None = None

    def create_conflict(journal: dict[str, object], state: DeliveryState) -> dict[str, object]:
        nonlocal collision_path
        if state is DeliveryState.PUBLISHING:
            first_target = journal["targets"][0]  # type: ignore[index]
            collision_path = storage.root_dir / first_target["destination"]  # type: ignore[index]
            collision_path.parent.mkdir(parents=True, exist_ok=True)
            collision_path.write_bytes(b"unrelated existing content")
        return original_transition(journal, state)  # type: ignore[arg-type]

    monkeypatch.setattr(delivery_service_module, "transition", create_conflict)
    with pytest.raises(ProcessingError):
        service.build_and_publish_from_manifest(manifest_key)
    monkeypatch.undo()
    assert collision_path is not None
    original = collision_path.read_bytes()
    outcome = service.recover_incomplete_deliveries()
    assert outcome[0]["state"] == DeliveryState.RECOVERY_REQUIRED.value
    assert collision_path.read_bytes() == original


def test_journal_path_traversal_is_rejected(tmp_path: Path) -> None:
    storage, _registry, service, _manifest_key = _setup(tmp_path)
    with pytest.raises(SecurityError):
        service._journal_path(storage.root_dir, "../outside")


def test_cleanup_preserves_staging_owned_by_incomplete_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, _registry, service, manifest_key = _setup(tmp_path)
    original_transition = delivery_service_module.transition

    def stop_before_publishing(
        journal: dict[str, object], state: DeliveryState
    ) -> dict[str, object]:
        if state is DeliveryState.PUBLISHING:
            raise RuntimeError("injected before first publication")
        return original_transition(journal, state)  # type: ignore[arg-type]

    monkeypatch.setattr(delivery_service_module, "transition", stop_before_publishing)
    with pytest.raises(RuntimeError):
        service.build_and_publish_from_manifest(manifest_key)
    monkeypatch.undo()
    journal = list_journals(storage.root_dir, _CONTEXT.tenant_id)[0]
    stage = storage.root_dir / journal["stage_dir"]
    report = service.run_cleanup(dry_run=False)
    assert stage.exists()
    assert any(action.action == "SKIP_DELIVERY_RECOVERY" for action in report.actions)
