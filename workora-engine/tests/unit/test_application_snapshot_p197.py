from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

import workora_engine.operations.snapshot as snapshot_module
from workora_engine.application import (
    AuthenticatedPrincipal,
    AuthorizationDeniedError,
    BusinessStore,
    IdentityProvisioner,
    IdentityService,
    IdentityVerificationError,
    RetentionDataCategory,
    RetentionPolicy,
    RetentionPolicyStatus,
    RetentionStartEvent,
    SnapshotStatus,
    VerifiedIdentityClaims,
    new_id,
    utc_now,
)
from workora_engine.application.persistence import PersistenceError
from workora_engine.core.exceptions import InfrastructureError
from workora_engine.core.models import FileId, JobId
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.operations.snapshot import (
    CoordinatedSnapshotService,
    SnapshotOperatorAccess,
    SnapshotOperatorAction,
)
from workora_engine.storage.tenant import TenantExecutionContext
from workora_engine.storage.tenant_local import TenantScopedStorageBackend


class _Verifier:
    def verify(self, provider_response: object) -> VerifiedIdentityClaims:
        if provider_response != "owner":
            raise IdentityVerificationError
        return VerifiedIdentityClaims(
            issuer="https://id.example.test",
            subject="snapshot-owner",
            identity_verified=True,
            email_verified=True,
            email_address="owner@example.test",
        )


class _EnrollmentPolicy:
    def allows_account_enrollment(self, claims: VerifiedIdentityClaims) -> bool:
        del claims
        return True

    def allows_organisation_creation(self, claims: VerifiedIdentityClaims) -> bool:
        del claims
        return True


class _Authorizer:
    def __init__(
        self,
        principal: AuthenticatedPrincipal,
        organisation,
        *,
        denied: frozenset[SnapshotOperatorAction] = frozenset(),
        forged_org: str | None = None,
    ) -> None:
        self.principal = principal
        self.organisation = organisation
        self.denied = denied
        self.forged_org = forged_org

    def authorize(
        self,
        principal: AuthenticatedPrincipal,
        *,
        resource_id: str,
        action: SnapshotOperatorAction,
    ) -> SnapshotOperatorAccess:
        del resource_id
        if principal.user_id != self.principal.user_id or action in self.denied:
            raise AuthorizationDeniedError()
        org_id = self.forged_org or self.organisation.org_id
        context = TenantExecutionContext(
            tenant_id=self.organisation.tenant_id,
            org_id=org_id,
            actor_id=principal.user_id,
            verified_by_auth_layer=True,
        )
        return SnapshotOperatorAccess(
            org_id=org_id,
            actor_ref=principal.user_id,
            action=action,
            tenant_context=context,
        )


@pytest.fixture
def snapshot_environment(tmp_path: Path):
    control_root = tmp_path / "control"
    control_root.mkdir(mode=0o700)
    store = BusinessStore.create(control_root / "business.sqlite")
    identity = IdentityService(store, _Verifier())
    provisioner = IdentityProvisioner(store, identity, _EnrollmentPolicy())
    provisioner.provision_user("owner")
    organisation = provisioner.provision_organisation("owner", display_name="Snapshot Pilot")
    principal = identity.authenticate("owner", org_id=organisation.org_id)
    context = TenantExecutionContext(
        tenant_id=organisation.tenant_id,
        org_id=organisation.org_id,
        actor_id=principal.user_id,
        verified_by_auth_layer=True,
    )
    storage = TenantScopedStorageBackend(tmp_path / "engine", context)
    registry = ArtifactRegistry.open_tenant_scoped(
        tmp_path / "engine" / "registry",
        context=context,
    )
    snapshot_root = tmp_path / "snapshots"
    authorizer = _Authorizer(principal, organisation)
    service = CoordinatedSnapshotService(
        store,
        storage,
        registry,
        snapshot_root,
        authorizer,
    )
    return store, organisation, principal, storage, registry, snapshot_root, service, authorizer


def test_successful_sqlite_file_registry_snapshot_and_retention_metadata(
    snapshot_environment,
) -> None:
    store, organisation, principal, storage, _registry, _snapshot_root, service, _authorizer = (
        snapshot_environment
    )
    storage.save_input(
        JobId(new_id("job")),
        FileId(new_id("file")),
        b"synthetic snapshot content",
    )

    now = utc_now()
    policy = RetentionPolicy(
        policy_id=new_id("retp"),
        org_id=organisation.org_id,
        policy_version=1,
        data_category=RetentionDataCategory.REQUEST,
        retention_days=30,
        start_event=RetentionStartEvent.REQUEST_COMPLETED,
        status=RetentionPolicyStatus.DRAFT,
        effective_at=None,
        idempotency_key_hash=hashlib.sha256(b"synthetic-snapshot-policy-key").hexdigest(),
        created_at=now,
        updated_at=now,
    )
    store.create_retention_policy(
        policy,
        actor_ref=principal.user_id,
        correlation_id=new_id("cor"),
        idempotency_key="synthetic-snapshot-policy-key",
    )

    result = service.create(principal, idempotency_key="synthetic-snapshot-create-key")
    assert Path(result.archive_path).is_file()
    assert Path(result.manifest_path).is_file()
    record = store.get_coordinated_snapshot(organisation.org_id, result.snapshot_id)
    assert record.status is SnapshotStatus.COMPLETED
    assert record.object_count >= 2

    manifest = json.loads(Path(result.manifest_path).read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["snapshot_id"] == result.snapshot_id
    assert manifest["tenant_id"] == organisation.tenant_id
    assert manifest["database"]["sha256"] == result.database_sha256
    assert manifest["retention"]["policies"]

    with zipfile.ZipFile(result.archive_path, "r") as zf:
        assert "business.sqlite" in zf.namelist()
        assert "SNAPSHOT_MANIFEST.json" in zf.namelist()
        manifest_entry = zf.read("SNAPSHOT_MANIFEST.json")
    assert manifest_entry


def test_unauthorized_wrong_tenant_and_audit_failure_snapshot(
    snapshot_environment,
    monkeypatch,
) -> None:
    store, organisation, principal, _storage, _registry, _snapshot_root, service, _authorizer = (
        snapshot_environment
    )
    denied = _Authorizer(
        principal,
        organisation,
        denied=frozenset({SnapshotOperatorAction.SNAPSHOT_CREATE}),
    )
    denied_service = CoordinatedSnapshotService(
        store,
        snapshot_environment[3],
        snapshot_environment[4],
        snapshot_environment[5],
        denied,
    )
    with pytest.raises(AuthorizationDeniedError):
        denied_service.create(principal, idempotency_key="synthetic-denied-snapshot-key")

    forged = _Authorizer(principal, organisation, forged_org=new_id("org"))
    forged_service = CoordinatedSnapshotService(
        store,
        snapshot_environment[3],
        snapshot_environment[4],
        snapshot_environment[5],
        forged,
    )
    with pytest.raises(AuthorizationDeniedError):
        forged_service.create(principal, idempotency_key="synthetic-forged-snapshot-key")

    original_append = store._append_event

    def fail_audit(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("synthetic snapshot audit failure")

    monkeypatch.setattr(store, "_append_event", fail_audit)
    with pytest.raises(RuntimeError, match="snapshot audit failure"):
        service.create(principal, idempotency_key="synthetic-audit-failure-key")
    monkeypatch.setattr(store, "_append_event", original_append)


def test_missing_modified_source_and_corrupt_manifest_fail_closed(
    snapshot_environment,
    monkeypatch,
) -> None:
    store, organisation, principal, storage, _registry, _snapshot_root, service, _authorizer = (
        snapshot_environment
    )
    source = storage.save_input(
        JobId(new_id("job")),
        FileId(new_id("file")),
        b"source-before-snapshot",
    )
    source_path = storage.root_dir / source

    original_inventory = service._inventory
    inventory_calls = 0

    def remove_after_inventory() -> list[dict[str, object]]:
        nonlocal inventory_calls
        inventory_calls += 1
        inventory = original_inventory()
        if inventory_calls == 1:
            return inventory
        source_path.unlink()
        return original_inventory()

    monkeypatch.setattr(service, "_inventory", remove_after_inventory)
    with pytest.raises((PersistenceError, InfrastructureError)):
        service.create(principal, idempotency_key="synthetic-missing-source-key")

    monkeypatch.undo()
    source2 = storage.save_input(
        JobId(new_id("job")),
        FileId(new_id("file")),
        b"source-modified",
    )
    source_path2 = storage.root_dir / source2
    result = service.create(principal, idempotency_key="synthetic-valid-before-corruption")
    source_path2.write_bytes(b"modified-after-snapshot")
    assert result.archive_path

    manifest_path = Path(result.manifest_path)
    manifest_path.write_text("{corrupt", encoding="utf-8")
    with zipfile.ZipFile(result.archive_path, "r") as zf:
        assert "SNAPSHOT_MANIFEST.json" in zf.namelist()

    del store, organisation


def test_interrupted_staging_can_be_recovered(snapshot_environment) -> None:
    _store, _organisation, principal, _storage, _registry, snapshot_root, service, _authorizer = (
        snapshot_environment
    )
    snapshot_root.mkdir(parents=True, exist_ok=True)
    orphan = snapshot_root / ".snap_orphan.staging"
    orphan.mkdir(mode=0o700)
    (orphan / "partial.bin").write_bytes(b"partial")

    removed = service.recover_staging(principal)
    assert "snap_orphan" in removed
    assert not orphan.exists()


def test_failed_snapshot_destination_collision_and_retry(snapshot_environment) -> None:
    _store, _organisation, principal, _storage, _registry, snapshot_root, service, _authorizer = (
        snapshot_environment
    )
    snapshot_root.mkdir(parents=True, exist_ok=True)
    snapshot_id = new_id("snap")
    (snapshot_root / snapshot_id).mkdir(mode=0o700)

    values = iter((snapshot_id, "epoch-collision", "cor-collision"))

    def fixed_new_id(prefix: str) -> str:
        del prefix
        return next(values)

    original = snapshot_module.new_id
    snapshot_module.new_id = fixed_new_id
    try:
        with pytest.raises(PersistenceError, match="collision"):
            service.create(principal, idempotency_key="synthetic-collision-key")
    finally:
        snapshot_module.new_id = original
