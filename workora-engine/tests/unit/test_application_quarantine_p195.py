from __future__ import annotations

import hashlib
import io
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import BinaryIO

import pytest
from tests.fixtures.ooxml_builder import SheetSpec, build_workbook

from workora_engine.application import (
    AuthenticatedPrincipal,
    AuthorizationDeniedError,
    BusinessStore,
    IdentityProvisioner,
    IdentityService,
    IdentityVerificationError,
    MembershipCapability,
    MembershipService,
    Organisation,
    ProcessingPreference,
    QuarantineUpload,
    QuarantineUploadStatus,
    RequestScopeVersion,
    RequestStatus,
    ServiceRequest,
    VerifiedIdentityClaims,
    canonical_scope,
    new_id,
    utc_now,
)
from workora_engine.application.persistence import (
    InvalidStateTransitionError,
    OptimisticConcurrencyError,
    RecordNotFoundError,
)
from workora_engine.application.quarantine import (
    MalwareScanner,
    MalwareScanResult,
    MalwareScanStatus,
    QuarantinePolicy,
    QuarantineService,
)
from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import ErrorCode, InputError, SecurityError
from workora_engine.storage.tenant import TenantExecutionContext
from workora_engine.storage.tenant_local import TenantScopedStorageBackend


class _Verifier:
    def __init__(self) -> None:
        self.assertions: dict[str, VerifiedIdentityClaims] = {}

    def verify(self, provider_response: object) -> VerifiedIdentityClaims:
        if not isinstance(provider_response, str) or provider_response not in self.assertions:
            raise IdentityVerificationError
        return self.assertions[provider_response]


class _Enrollment:
    def allows_account_enrollment(self, claims: VerifiedIdentityClaims) -> bool:
        del claims
        return True

    def allows_organisation_creation(self, claims: VerifiedIdentityClaims) -> bool:
        del claims
        return True


@dataclass
class _Environment:
    store: BusinessStore
    verifier: _Verifier
    identity: IdentityService
    memberships: MembershipService
    provisioner: IdentityProvisioner
    principal: AuthenticatedPrincipal
    organisation: Organisation
    request_id: str
    context: TenantExecutionContext
    storage: TenantScopedStorageBackend
    policy: QuarantinePolicy
    engine_root: Path

    def service(self, scanner: MalwareScanner | None = None) -> QuarantineService:
        return QuarantineService(
            self.store,
            self.memberships,
            self.storage,
            self.policy,
            scanner=scanner,
        )


def _limits() -> LimitsConfig:
    return LimitsConfig(
        max_file_size_bytes=4096,
        max_total_input_bytes=8192,
        max_file_count=8,
        max_archive_entries=16,
        max_archive_decompressed_bytes=8192,
        max_archive_compression_ratio=20.0,
        max_archive_nesting_depth=2,
        max_temp_storage_bytes=8192,
        execution_timeout_seconds=60,
        max_error_rate_percent=5.0,
        csv_chunk_size_rows=100,
    )


def _environment(tmp_path: Path) -> _Environment:
    control_root = tmp_path / "control"
    control_root.mkdir(mode=0o700)
    store = BusinessStore.create(control_root / "business.sqlite")
    verifier = _Verifier()
    identity = IdentityService(store, verifier)
    provisioner = IdentityProvisioner(store, identity, _Enrollment())
    memberships = MembershipService(store, identity)

    claims = VerifiedIdentityClaims(
        issuer="https://identity.example.test",
        subject="pilot-owner",
        identity_verified=True,
        email_verified=True,
        email_address="owner@example.test",
    )
    verifier.assertions["owner"] = claims
    owner = provisioner.provision_user("owner")
    organisation = provisioner.provision_organisation("owner", display_name="Pilot")
    principal = identity.authenticate("owner", org_id=organisation.org_id)

    request_id = new_id("req")
    scope_json, scope_sha256 = canonical_scope({"outcome": "synthetic quarterly summary"})
    created_at = utc_now()
    request = ServiceRequest(
        request_id=request_id,
        org_id=organisation.org_id,
        requester_ref=owner.user_id,
        service_code="DPC",
        status=RequestStatus.DRAFT,
        scope_version=1,
        configuration_version="dpc-config-v1",
        processing_preference=ProcessingPreference.PRIVATE,
        processing_policy_version="policy-v1",
        created_at=created_at,
        updated_at=created_at,
    )
    scope = RequestScopeVersion(
        request_id=request_id,
        org_id=organisation.org_id,
        scope_version=1,
        configuration_version="dpc-config-v1",
        scope_json=scope_json,
        scope_sha256=scope_sha256,
        created_at=created_at,
    )
    store.create_request(
        request,
        scope,
        idempotency_key="synthetic-idempotency-key",
        correlation_id="corr-create-request",
    )
    store.transition_request(
        organisation.org_id,
        request_id,
        RequestStatus.SUBMITTED,
        expected_version=0,
        actor_ref=owner.user_id,
        correlation_id="corr-submit-request",
    )
    access = memberships.authorize(principal, MembershipCapability.VIEW_ORGANISATION)
    context = access.tenant_context_for(MembershipCapability.VIEW_ORGANISATION)

    engine_root = tmp_path / "engine"
    engine_root.mkdir(mode=0o700)
    storage = TenantScopedStorageBackend(engine_root, context)
    policy = QuarantinePolicy(
        max_file_bytes=4096,
        max_quarantine_bytes=16_384,
        quarantine_ttl_seconds=3600,
        retention_policy_version="test-retention-v1",
        scan_timeout_seconds=1.0,
        archive_limits=_limits(),
    )
    return _Environment(
        store=store,
        verifier=verifier,
        identity=identity,
        memberships=memberships,
        provisioner=provisioner,
        principal=principal,
        organisation=organisation,
        request_id=request_id,
        context=context,
        storage=storage,
        policy=policy,
        engine_root=engine_root,
    )


def _principal(env: _Environment) -> AuthenticatedPrincipal:
    return env.principal


def _upload(
    env: _Environment,
    *,
    data: bytes = b"account,total\nsynthetic,10\n",
    filename: str = "monthly.csv",
    correlation_id: str = "corr-upload",
    service: QuarantineService | None = None,
):
    active_service = service or env.service()
    return active_service.receive(
        io.BytesIO(data),
        original_filename=filename,
        request_id=env.request_id,
        principal=_principal(env),
        correlation_id=correlation_id,
    )


def _upload_id(store: BusinessStore, correlation_id: str) -> str:
    with store.connection() as connection:
        row = connection.execute(
            """SELECT entity_ref FROM audit_events
               WHERE correlation_id = ? AND event_type = 'QUARANTINE_UPLOAD_TRANSITIONED'
                 AND to_state = 'RECEIVING'""",
            (correlation_id,),
        ).fetchone()
    assert row is not None
    return str(row["entity_ref"])


class _TestOnlyScanner:
    """Test double only; never configured by application bootstrap."""

    def __init__(
        self,
        status: MalwareScanStatus = MalwareScanStatus.CLEAN,
        *,
        mutation_path: Path | None = None,
    ) -> None:
        self.status = status
        self.mutation_path = mutation_path

    def scan(
        self,
        content: BinaryIO,
        *,
        expected_sha256: str,
        expected_size_bytes: int,
        timeout_seconds: float,
    ) -> MalwareScanResult:
        del timeout_seconds
        payload = content.read()
        if self.mutation_path is not None:
            os.chmod(self.mutation_path, 0o600)
            self.mutation_path.write_bytes(b"tampered")
        if self.status is not MalwareScanStatus.CLEAN:
            return MalwareScanResult(self.status, reason_code=self.status.value)
        return MalwareScanResult(
            status=MalwareScanStatus.CLEAN,
            scanned_sha256=hashlib.sha256(payload).hexdigest(),
            scanned_size_bytes=len(payload),
            scanner_name="test-double",
            scanner_version="test-only",
            signature_version="test-only",
        )


class _InvalidScanner:
    def scan(
        self,
        content: BinaryIO,
        *,
        expected_sha256: str,
        expected_size_bytes: int,
        timeout_seconds: float,
    ) -> object:
        del content, expected_sha256, expected_size_bytes, timeout_seconds
        return {"status": "CLEAN"}


def test_valid_csv_is_stored_only_in_private_quarantine_with_audit_and_reload(
    tmp_path: Path,
) -> None:
    env = _environment(tmp_path)
    upload = _upload(env)

    assert upload.status is QuarantineUploadStatus.SCAN_PENDING
    assert upload.sha256 == hashlib.sha256(b"account,total\nsynthetic,10\n").hexdigest()
    path = env.storage.tenant_root_dir / "quarantine" / f"{upload.upload_id}.bin"
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o400
    assert not (env.storage.tenant_root_dir / "inputs").exists()

    reopened = BusinessStore.open(env.store.path)
    assert reopened.get_quarantine_upload(env.organisation.org_id, upload.upload_id) == upload
    with reopened.connection() as connection:
        events = connection.execute(
            """SELECT event_type, actor_ref, entity_ref, to_state
               FROM audit_events WHERE entity_ref = ? ORDER BY created_at, audit_id""",
            (upload.upload_id,),
        ).fetchall()
        assert [str(row["to_state"]) for row in events] == ["RECEIVING", "SCAN_PENDING"]
        assert all(str(row["actor_ref"]) == env.context.actor_id for row in events)
        assert (
            connection.execute(
                "SELECT count(*) FROM input_file_references WHERE org_id = ?",
                (env.organisation.org_id,),
            ).fetchone()[0]
            == 0
        )


def test_scanner_absence_fails_closed_and_clean_test_double_does_not_promote(
    tmp_path: Path,
) -> None:
    env = _environment(tmp_path)
    upload = _upload(env)
    unavailable = env.service().scan(
        upload.upload_id,
        principal=_principal(env),
        correlation_id="corr-scan-unavailable",
    )
    assert unavailable.status is QuarantineUploadStatus.SCAN_FAILED
    assert unavailable.failure_code == "SCANNER_UNAVAILABLE"

    clean_candidate = _upload(
        env,
        data=b"account,total\nsynthetic,11\n",
        correlation_id="corr-clean-test-double",
    )
    cleaned = env.service(_TestOnlyScanner()).scan(
        clean_candidate.upload_id,
        principal=_principal(env),
        correlation_id="corr-scan-clean",
    )
    assert cleaned.status is QuarantineUploadStatus.SCAN_CLEAN
    assert (env.storage.tenant_root_dir / "quarantine" / f"{cleaned.upload_id}.bin").exists()
    assert not (env.storage.tenant_root_dir / "inputs").exists()
    with env.store.connection() as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM input_file_references WHERE org_id = ?",
                (env.organisation.org_id,),
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize(
    ("scanner_status", "expected_status"),
    [
        (MalwareScanStatus.INFECTED, QuarantineUploadStatus.REJECTED),
        (MalwareScanStatus.UNSUPPORTED, QuarantineUploadStatus.REJECTED),
        (MalwareScanStatus.TIMEOUT, QuarantineUploadStatus.SCAN_FAILED),
        (MalwareScanStatus.UNAVAILABLE, QuarantineUploadStatus.SCAN_FAILED),
        (MalwareScanStatus.ERROR, QuarantineUploadStatus.SCAN_FAILED),
        (MalwareScanStatus.INVALID_RESULT, QuarantineUploadStatus.SCAN_FAILED),
    ],
)
def test_non_clean_scanner_outcomes_never_become_processable(
    tmp_path: Path,
    scanner_status: MalwareScanStatus,
    expected_status: QuarantineUploadStatus,
) -> None:
    env = _environment(tmp_path)
    upload = _upload(env)

    result = env.service(_TestOnlyScanner(scanner_status)).scan(
        upload.upload_id,
        principal=_principal(env),
        correlation_id=f"corr-scan-{scanner_status.value.lower()}",
    )

    assert result.status is expected_status
    assert result.failure_code is not None
    assert not (env.storage.tenant_root_dir / "inputs").exists()


def test_content_replacement_during_scan_is_recovery_required(tmp_path: Path) -> None:
    env = _environment(tmp_path)
    upload = _upload(env)
    path = env.storage.tenant_root_dir / "quarantine" / f"{upload.upload_id}.bin"

    result = env.service(_TestOnlyScanner(mutation_path=path)).scan(
        upload.upload_id,
        principal=_principal(env),
        correlation_id="corr-scan-replaced",
    )

    assert result.status is QuarantineUploadStatus.RECOVERY_REQUIRED
    assert result.failure_code == "CONTENT_INTEGRITY_MISMATCH"


def test_malformed_scanner_result_fails_closed(tmp_path: Path) -> None:
    env = _environment(tmp_path)
    upload = _upload(env)

    result = env.service(_InvalidScanner()).scan(
        upload.upload_id,
        principal=_principal(env),
        correlation_id="corr-scan-invalid-result",
    )

    assert result.status is QuarantineUploadStatus.SCAN_FAILED
    assert result.failure_code == "INVALID_SCAN_RESULT"


def test_extension_signature_mismatch_and_oversize_are_rejected(tmp_path: Path) -> None:
    env = _environment(tmp_path)
    with pytest.raises(SecurityError) as mismatch:
        _upload(
            env,
            data=b"%PDF-1.7\nsynthetic",
            filename="mismatch.csv",
            correlation_id="corr-mismatch",
        )
    assert mismatch.value.code is ErrorCode.INVALID_FILE_SIGNATURE
    mismatch_id = _upload_id(env.store, "corr-mismatch")
    assert (
        env.store.get_quarantine_upload(env.organisation.org_id, mismatch_id).status
        is QuarantineUploadStatus.VALIDATION_FAILED
    )

    small_policy = replace(env.policy, max_file_bytes=8, max_quarantine_bytes=16_384)
    small_service = QuarantineService(env.store, env.memberships, env.storage, small_policy)
    with pytest.raises(InputError) as oversized:
        _upload(
            env,
            service=small_service,
            correlation_id="corr-oversized",
        )
    assert oversized.value.code is ErrorCode.FILE_TOO_LARGE
    oversized_id = _upload_id(env.store, "corr-oversized")
    assert (
        env.store.get_quarantine_upload(env.organisation.org_id, oversized_id).status
        is QuarantineUploadStatus.VALIDATION_FAILED
    )


def test_xlsx_archive_validation_reuses_existing_bounded_detector(tmp_path: Path) -> None:
    env = _environment(tmp_path)
    workbook = build_workbook(
        tmp_path / "synthetic.xlsx",
        [SheetSpec(name="Sheet1", rows=[["value"], ["synthetic"]])],
    )
    with workbook.open("rb") as stream:
        upload = env.service().receive(
            stream,
            original_filename="synthetic.xlsx",
            request_id=env.request_id,
            principal=_principal(env),
            correlation_id="corr-xlsx",
        )
    assert upload.detected_format == "xlsx"
    assert upload.status is QuarantineUploadStatus.SCAN_PENDING


def test_cross_tenant_and_non_principal_access_are_denied(tmp_path: Path) -> None:
    env = _environment(tmp_path)
    other_org = env.provisioner.provision_organisation("owner", display_name="Other pilot")
    other_principal = env.identity.authenticate("owner", org_id=other_org.org_id)

    with pytest.raises(SecurityError):
        env.service().receive(
            io.BytesIO(b"a,b\n1,2\n"),
            original_filename="other.csv",
            request_id=env.request_id,
            principal=other_principal,
            correlation_id="corr-cross-tenant-two",
        )
    with pytest.raises(AuthorizationDeniedError):
        env.service().receive(
            io.BytesIO(b"a,b\n1,2\n"),
            original_filename="forged.csv",
            request_id=env.request_id,
            principal=env.memberships.authorize(
                _principal(env), MembershipCapability.VIEW_ORGANISATION
            ),
            correlation_id="corr-forged-access",
        )


def test_symlinked_quarantine_directory_is_rejected_without_escape(tmp_path: Path) -> None:
    env = _environment(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (env.storage.tenant_root_dir / "quarantine").symlink_to(outside, target_is_directory=True)

    with pytest.raises(SecurityError):
        _upload(env, correlation_id="corr-symlink")
    assert tuple(outside.iterdir()) == ()
    upload_id = _upload_id(env.store, "corr-symlink")
    assert (
        env.store.get_quarantine_upload(env.organisation.org_id, upload_id).status
        is QuarantineUploadStatus.RECOVERY_REQUIRED
    )


def test_duplicate_content_is_rejected_and_exact_object_removed(tmp_path: Path) -> None:
    env = _environment(tmp_path)
    first = _upload(env, correlation_id="corr-duplicate-first")
    duplicate = _upload(env, correlation_id="corr-duplicate-second")

    assert first.status is QuarantineUploadStatus.SCAN_PENDING
    assert duplicate.status is QuarantineUploadStatus.REJECTED
    assert duplicate.sha256 is None
    assert not (env.storage.tenant_root_dir / "quarantine" / f"{duplicate.upload_id}.bin").exists()


def test_quarantine_transition_audit_failure_rolls_back_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _environment(tmp_path)
    original_append = env.store._append_event

    def fail_on_complete(connection, **kwargs):
        if kwargs.get("to_state") == QuarantineUploadStatus.SCAN_PENDING.value:
            raise RuntimeError("synthetic audit failure")
        original_append(connection, **kwargs)

    monkeypatch.setattr(env.store, "_append_event", fail_on_complete)
    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        _upload(env, correlation_id="corr-audit-rollback")

    upload_id = _upload_id(env.store, "corr-audit-rollback")
    assert (
        env.store.get_quarantine_upload(env.organisation.org_id, upload_id).status
        is QuarantineUploadStatus.RECEIVING
    )
    assert (env.storage.tenant_root_dir / "quarantine" / f"{upload_id}.bin").exists()


def test_duplicate_identifier_foreign_key_and_concurrent_transition_protection(
    tmp_path: Path,
) -> None:
    env = _environment(tmp_path)
    created_at = utc_now()
    initial_upload_id = new_id("upl")
    initial = QuarantineUpload(
        upload_id=initial_upload_id,
        org_id=env.organisation.org_id,
        request_id=env.request_id,
        storage_ref=initial_upload_id,
        declared_extension=".csv",
        status=QuarantineUploadStatus.RECEIVING,
        created_at=created_at,
        updated_at=created_at,
        expires_at=created_at + timedelta(seconds=3600),
        retention_policy_version="test-retention-v1",
    )
    env.store.create_quarantine_upload(
        initial,
        actor_ref=env.context.actor_id,
        correlation_id="corr-initial-receiving",
    )
    with pytest.raises(InvalidStateTransitionError):
        env.store.start_quarantine_scan(
            env.organisation.org_id,
            initial.upload_id,
            expected_version=initial.version,
            actor_ref=env.context.actor_id,
            correlation_id="corr-invalid-state",
        )
    with pytest.raises(sqlite3.IntegrityError):
        env.store.create_quarantine_upload(
            initial,
            actor_ref=env.context.actor_id,
            correlation_id="corr-duplicate-id",
        )

    invalid_request_id = new_id("upl")
    invalid_request = replace(
        initial,
        upload_id=invalid_request_id,
        storage_ref=invalid_request_id,
        request_id=new_id("req"),
    )
    with pytest.raises(RecordNotFoundError):
        env.store.create_quarantine_upload(
            invalid_request,
            actor_ref=env.context.actor_id,
            correlation_id="corr-invalid-request",
        )

    upload = _upload(env)

    def start_scan() -> str:
        try:
            env.store.start_quarantine_scan(
                env.organisation.org_id,
                upload.upload_id,
                expected_version=upload.version,
                actor_ref=env.context.actor_id,
                correlation_id="corr-concurrent-scan",
            )
        except OptimisticConcurrencyError:
            return "stale"
        return "started"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(lambda _index: start_scan(), range(2)))
    assert sorted(results) == ["stale", "started"]


def test_recovery_marks_interrupted_receive_and_scan_without_promoting(tmp_path: Path) -> None:
    env = _environment(tmp_path)
    upload = _upload(env)
    env.store.start_quarantine_scan(
        env.organisation.org_id,
        upload.upload_id,
        expected_version=upload.version,
        actor_ref=env.context.actor_id,
        correlation_id="corr-start-scan",
    )
    recovered = env.store.recover_interrupted_quarantine_uploads(
        env.organisation.org_id,
        actor_ref="system:quarantine-recovery",
        correlation_id="corr-recover",
    )
    assert len(recovered) == 1
    assert recovered[0].status is QuarantineUploadStatus.RECOVERY_REQUIRED
    assert not (env.storage.tenant_root_dir / "inputs").exists()


def test_unsupported_extension_is_rejected_before_recording(tmp_path: Path) -> None:
    env = _environment(tmp_path)
    with pytest.raises(InputError) as unsupported:
        _upload(env, filename="payload.zip", correlation_id="corr-unsupported")
    assert unsupported.value.code is ErrorCode.UNSUPPORTED_FORMAT
    with env.store.connection() as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM quarantine_uploads WHERE org_id = ?",
                (env.organisation.org_id,),
            ).fetchone()[0]
            == 0
        )


def test_record_requires_future_expiration_and_valid_domain_state(tmp_path: Path) -> None:
    env = _environment(tmp_path)
    upload = _upload(env)
    assert upload.expires_at > upload.created_at
    assert upload.retention_policy_version == "test-retention-v1"
    assert not hasattr(upload, "original_filename")
