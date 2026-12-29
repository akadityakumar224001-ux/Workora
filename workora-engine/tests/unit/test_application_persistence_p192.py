from __future__ import annotations

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from workora_engine.application import (
    BusinessStore,
    CustomerApproval,
    IdempotencyConflictError,
    InputFileReference,
    InvalidStateTransitionError,
    OptimisticConcurrencyError,
    Organisation,
    PersistenceError,
    ProcessingJobReference,
    ProcessingPreference,
    RecordNotFoundError,
    RecoveryIntent,
    RecoveryIntentState,
    RequestScopeVersion,
    RequestStatus,
    SchemaVersionError,
    ServiceRequest,
    backup_database,
    canonical_scope,
    new_id,
    utc_now,
    verify_database_backup,
)


def _store(tmp_path: Path) -> BusinessStore:
    root = tmp_path / "control"
    root.mkdir(mode=0o700)
    return BusinessStore.create(root / "business.sqlite")


def _organisation() -> Organisation:
    org_id = new_id("org")
    return Organisation(
        org_id=org_id,
        tenant_id=f"tenant_{org_id[4:]}",
        display_name="Northwind",
    )


def _request(
    organisation: Organisation,
    *,
    scope: dict[str, object] | None = None,
    request_id: str | None = None,
) -> tuple[ServiceRequest, RequestScopeVersion]:
    request_id = request_id or new_id("req")
    scope_json, scope_sha256 = canonical_scope(scope or {"outcome": "monthly sales consolidation"})
    created_at = utc_now()
    scope_version = RequestScopeVersion(
        request_id=request_id,
        org_id=organisation.org_id,
        scope_version=1,
        configuration_version="dpc-config-v1",
        scope_json=scope_json,
        scope_sha256=scope_sha256,
        created_at=created_at,
    )
    request = ServiceRequest(
        request_id=request_id,
        org_id=organisation.org_id,
        requester_ref="account_opaque_01",
        service_code="DPC",
        status=RequestStatus.DRAFT,
        scope_version=1,
        configuration_version="dpc-config-v1",
        processing_preference=ProcessingPreference.PRIVATE,
        processing_policy_version="processing-policy-v1",
        created_at=created_at,
        updated_at=created_at,
    )
    return request, scope_version


def _created_request(
    store: BusinessStore,
) -> tuple[Organisation, ServiceRequest, RequestScopeVersion]:
    organisation = _organisation()
    store.create_organisation(
        organisation, actor_ref="operator_opaque_01", correlation_id="corr-create-org"
    )
    request, scope = _request(organisation)
    store.create_request(
        request,
        scope,
        idempotency_key="idem-key-00000001",
        correlation_id="corr-create-request",
    )
    return organisation, request, scope


def test_file_backed_database_uses_wal_full_sync_and_foreign_keys(tmp_path: Path) -> None:
    store = _store(tmp_path)

    with store.connection() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2

    health = store.health()
    assert health.ready
    assert health.sqlite_threadsafe_mode > 0
    assert health.dbapi_threadsafety > 0
    assert health.schema_version == 6
    assert health.synchronous == 2
    assert health.foreign_keys_enabled
    assert health.busy_timeout_ms == 5_000
    assert health.online_backup_supported
    assert health.integrity == "ok"
    assert health.foreign_key_violations == 0


def test_scope_json_must_be_canonical_and_hash_bound() -> None:
    scope_json, digest = canonical_scope({"b": 2, "a": 1})
    values = {
        "request_id": new_id("req"),
        "org_id": new_id("org"),
        "scope_version": 1,
        "configuration_version": "dpc-v1",
        "scope_json": scope_json,
        "scope_sha256": digest,
    }
    RequestScopeVersion(**values)

    with pytest.raises(ValueError, match="same canonical scope"):
        RequestScopeVersion(**{**values, "scope_sha256": hashlib.sha256(b"wrong").hexdigest()})
    with pytest.raises(ValueError, match="canonical JSON"):
        RequestScopeVersion(**{**values, "scope_json": '{ "a":1,"b":2 }'})
    nested: object = 0
    for _ in range(34):
        nested = [nested]
    with pytest.raises(ValueError, match="nesting depth"):
        canonical_scope({"nested": nested})


def test_create_request_is_atomic_idempotent_and_org_scoped(tmp_path: Path) -> None:
    store = _store(tmp_path)
    organisation, request, scope = _created_request(store)
    duplicate, duplicate_scope = _request(organisation)

    assert (
        store.create_request(
            duplicate,
            duplicate_scope,
            idempotency_key="idem-key-00000001",
            correlation_id="corr-retry-request",
        )
        == request
    )
    assert store.get_request_scope(organisation.org_id, request.request_id, 1) == scope

    changed, changed_scope = _request(organisation, scope={"outcome": "different"})
    with pytest.raises(IdempotencyConflictError):
        store.create_request(
            changed,
            changed_scope,
            idempotency_key="idem-key-00000001",
            correlation_id="corr-conflict",
        )

    another_org = _organisation()
    store.create_organisation(
        another_org, actor_ref="operator_opaque_01", correlation_id="corr-another-org"
    )
    with pytest.raises(RecordNotFoundError):
        store.get_request(another_org.org_id, request.request_id)

    assert len(store.list_audit_events(organisation.org_id)) == 2
    assert len(store.outbox_pending()) == 3


def test_transaction_rolls_back_and_audit_is_append_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    organisation = _organisation()
    with pytest.raises(RuntimeError, match="injected failure"), store.transaction() as connection:
        connection.execute(
            "INSERT INTO organisations "
            "(org_id, tenant_id, display_name, created_at) VALUES (?, ?, ?, ?)",
            (
                organisation.org_id,
                organisation.tenant_id,
                organisation.display_name,
                utc_now().isoformat(),
            ),
        )
        raise RuntimeError("injected failure")

    with store.connection() as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM organisations WHERE org_id = ?", (organisation.org_id,)
            ).fetchone()
            is None
        )
    store.create_organisation(
        organisation, actor_ref="operator_opaque_01", correlation_id="corr-audit"
    )
    with store.connection() as connection:
        audit_id = connection.execute("SELECT audit_id FROM audit_events").fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE audit_events SET event_type = 'modified' WHERE audit_id = ?",
                (audit_id,),
            )
        event_id = connection.execute("SELECT event_id FROM outbox_events").fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE outbox_events SET event_type = 'modified' WHERE event_id = ?",
                (event_id,),
            )


def test_unavailable_audit_rolls_back_business_mutation_and_idempotency(tmp_path: Path) -> None:
    store = _store(tmp_path)
    organisation = _organisation()
    store.create_organisation(
        organisation, actor_ref="operator_opaque_01", correlation_id="corr-org"
    )
    request, scope = _request(organisation)
    with store.transaction() as connection:
        connection.execute(
            """CREATE TRIGGER reject_audit_insert BEFORE INSERT ON audit_events
               BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"""
        )

    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
        store.create_request(
            request,
            scope,
            idempotency_key="idem-key-00000001",
            correlation_id="corr-request",
        )

    with store.connection() as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM service_requests WHERE request_id = ?", (request.request_id,)
            ).fetchone()
            is None
        )
        assert (
            connection.execute(
                "SELECT 1 FROM idempotency_records WHERE entity_ref = ?", (request.request_id,)
            ).fetchone()
            is None
        )


def test_sqlite_full_rolls_back_transaction_without_silent_fallback(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.connection() as connection:
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        limited_pages = int(
            connection.execute(f"PRAGMA max_page_count = {page_count + 3}").fetchone()[0]
        )
        assert limited_pages == page_count + 3
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute("CREATE TABLE disk_full_probe (payload TEXT) STRICT")
            for _ in range(100):
                connection.execute(
                    "INSERT INTO disk_full_probe (payload) VALUES (?)", ("x" * 3_900,)
                )
        except sqlite3.OperationalError as exc:
            assert "full" in str(exc).lower()
            connection.rollback()
        else:
            connection.rollback()
            pytest.fail("bounded SQLite page limit did not produce SQLITE_FULL")

    with store.connection() as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'disk_full_probe'"
            ).fetchone()
            is None
        )
    assert store.health().ready


def test_concurrent_wal_reader_does_not_block_writer(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = _organisation()
    store.create_organisation(first, actor_ref="operator_opaque_01", correlation_id="corr-first")

    with store.connection() as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM organisations").fetchone()
        second = _organisation()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                store.create_organisation,
                second,
                actor_ref="operator_opaque_02",
                correlation_id="corr-second",
            )
            assert future.result(timeout=3) == second
        reader.rollback()

    assert store.health().ready


def test_foreign_keys_enabled_on_each_connection(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(sqlite3.IntegrityError), store.transaction() as connection:
        connection.execute(
            """INSERT INTO processing_job_references (
                    job_ref, org_id, request_id, scope_version, configuration_version,
                    engine_tenant_id, created_at
                ) VALUES (?, ?, ?, 1, ?, ?, ?)""",
            (
                new_id("job"),
                new_id("org"),
                new_id("req"),
                "config-v1",
                "tenant_wrong",
                utc_now().isoformat(),
            ),
        )


def test_request_transitions_use_state_machine_and_optimistic_version(tmp_path: Path) -> None:
    store = _store(tmp_path)
    organisation, request, _scope = _created_request(store)

    submitted = store.transition_request(
        organisation.org_id,
        request.request_id,
        RequestStatus.SUBMITTED,
        expected_version=0,
        actor_ref="account_opaque_01",
        correlation_id="corr-submit",
    )
    assert submitted.version == 1
    transition_audit = next(
        event
        for event in store.list_audit_events(organisation.org_id)
        if event["event_type"] == "REQUEST_TRANSITIONED"
    )
    assert transition_audit["from_state"] == "DRAFT"
    assert transition_audit["to_state"] == "SUBMITTED"
    with pytest.raises(OptimisticConcurrencyError):
        store.transition_request(
            organisation.org_id,
            request.request_id,
            RequestStatus.TRIAGE,
            expected_version=0,
            actor_ref="operator_opaque_01",
            correlation_id="corr-stale",
        )
    with pytest.raises(InvalidStateTransitionError):
        store.transition_request(
            organisation.org_id,
            request.request_id,
            RequestStatus.COMPLETED,
            expected_version=1,
            actor_ref="operator_opaque_01",
            correlation_id="corr-invalid",
        )


def test_approval_and_engine_reference_are_immutable_and_tenant_bound(tmp_path: Path) -> None:
    store = _store(tmp_path)
    organisation, request, scope = _created_request(store)
    approval = CustomerApproval(
        approval_id=new_id("apr"),
        org_id=organisation.org_id,
        request_id=request.request_id,
        scope_version=1,
        scope_sha256=scope.scope_sha256,
        terms_version="terms-v1",
        terms_sha256=hashlib.sha256(b"terms-v1").hexdigest(),
        actor_ref="account_opaque_01",
        accepted=True,
    )
    store.record_approval(approval, correlation_id="corr-approval")

    job = ProcessingJobReference(
        job_ref=new_id("job"),
        org_id=organisation.org_id,
        request_id=request.request_id,
        scope_version=1,
        configuration_version="dpc-config-v1",
        engine_tenant_id=organisation.tenant_id,
    )
    store.record_processing_job_reference(
        job, actor_ref="operator_opaque_01", correlation_id="corr-job"
    )
    wrong_tenant = ProcessingJobReference(
        job_ref=new_id("job"),
        org_id=organisation.org_id,
        request_id=request.request_id,
        scope_version=1,
        configuration_version="dpc-config-v1",
        engine_tenant_id="tenant_other",
    )
    with pytest.raises(RecordNotFoundError):
        store.record_processing_job_reference(
            wrong_tenant, actor_ref="operator_opaque_01", correlation_id="corr-wrong-tenant"
        )
    wrong_config = ProcessingJobReference(
        job_ref=new_id("job"),
        org_id=organisation.org_id,
        request_id=request.request_id,
        scope_version=1,
        configuration_version="dpc-config-other",
        engine_tenant_id=organisation.tenant_id,
    )
    with pytest.raises(RecordNotFoundError):
        store.record_processing_job_reference(
            wrong_config, actor_ref="operator_opaque_01", correlation_id="corr-wrong-config"
        )
    with (
        store.connection() as connection,
        pytest.raises(sqlite3.IntegrityError, match="append-only"),
    ):
        connection.execute(
            "UPDATE customer_approvals SET accepted = 0 WHERE approval_id = ?",
            (approval.approval_id,),
        )


def test_recovery_intent_is_idempotent_hash_bound_and_tenant_scoped(tmp_path: Path) -> None:
    store = _store(tmp_path)
    organisation = _organisation()
    store.create_organisation(
        organisation, actor_ref="operator_opaque_01", correlation_id="corr-org"
    )
    expected_hash = hashlib.sha256(b"expected file bytes").hexdigest()
    key_hash = hashlib.sha256(b"promotion-idempotency-key").hexdigest()
    intent = RecoveryIntent(
        intent_id=new_id("int"),
        org_id=organisation.org_id,
        operation="FILE_PROMOTION",
        aggregate_ref=new_id("fil"),
        idempotency_key_hash=key_hash,
        expected_sha256=expected_hash,
        source_ref="quarantine-object",
        destination_ref="validated-input",
    )
    created = store.create_recovery_intent(
        intent, actor_ref="operator_opaque_01", correlation_id="corr-intent"
    )
    restarted_store = BusinessStore.open(store.path)
    assert restarted_store.pending_recovery_intents(organisation.org_id) == (created,)
    retry = RecoveryIntent(
        intent_id=new_id("int"),
        org_id=organisation.org_id,
        operation=intent.operation,
        aggregate_ref=intent.aggregate_ref,
        idempotency_key_hash=key_hash,
        expected_sha256=expected_hash,
        source_ref=intent.source_ref,
        destination_ref=intent.destination_ref,
    )
    assert (
        store.create_recovery_intent(
            retry, actor_ref="operator_opaque_01", correlation_id="corr-intent-retry"
        )
        == created
    )
    with pytest.raises(PersistenceError, match="matching content evidence"):
        store.transition_recovery_intent(
            organisation.org_id,
            intent.intent_id,
            RecoveryIntentState.FILESYSTEM_APPLIED,
            expected_version=0,
            observed_sha256=hashlib.sha256(b"wrong").hexdigest(),
            actor_ref="operator_opaque_01",
            correlation_id="corr-mismatch",
        )

    applied = store.transition_recovery_intent(
        organisation.org_id,
        intent.intent_id,
        RecoveryIntentState.FILESYSTEM_APPLIED,
        expected_version=0,
        observed_sha256=expected_hash,
        actor_ref="operator_opaque_01",
        correlation_id="corr-applied",
    )
    completed = store.transition_recovery_intent(
        organisation.org_id,
        intent.intent_id,
        RecoveryIntentState.COMPLETED,
        expected_version=applied.version,
        observed_sha256=expected_hash,
        actor_ref="operator_opaque_01",
        correlation_id="corr-completed",
    )
    assert completed.state is RecoveryIntentState.COMPLETED
    assert store.pending_recovery_intents(organisation.org_id) == ()
    with pytest.raises(RecordNotFoundError):
        store.get_recovery_intent(new_id("org"), intent.intent_id)


def test_online_backup_verifies_snapshot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _created_request(store)
    backup_path = tmp_path / "control" / "verified.sqlite"

    result = backup_database(store.path, backup_path)

    assert result == verify_database_backup(backup_path)
    assert result.integrity == "ok"
    assert result.foreign_key_violations == 0
    assert result.size_bytes > 0
    assert store.checkpoint_wal().mode == "PASSIVE"


def test_online_backup_captures_committed_wal_pages_with_active_reader(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = _organisation()
    store.create_organisation(first, actor_ref="operator_opaque_01", correlation_id="corr-first")
    backup_path = tmp_path / "control" / "active-wal.sqlite"

    with store.connection() as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM organisations").fetchone()
        second = _organisation()
        store.create_organisation(
            second, actor_ref="operator_opaque_02", correlation_id="corr-second"
        )
        backup_database(store.path, backup_path)
        with sqlite3.connect(backup_path) as backup:
            assert backup.execute("SELECT count(*) FROM organisations").fetchone()[0] == 2
        reader.rollback()


def test_open_refuses_newer_schema_without_automatic_migration(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with sqlite3.connect(store.path) as connection:
        connection.execute("PRAGMA user_version = 999")

    with pytest.raises(SchemaVersionError, match="not current"):
        BusinessStore.open(store.path)


def test_corrupt_database_fails_closed_without_replacing_evidence(tmp_path: Path) -> None:
    root = tmp_path / "control"
    root.mkdir(mode=0o700)
    database_path = root / "business.sqlite"
    database_path.write_bytes(b"not a SQLite database")
    database_path.chmod(0o600)

    with pytest.raises(PersistenceError, match="corrupt or unavailable"):
        BusinessStore.open(database_path)
    assert database_path.read_bytes() == b"not a SQLite database"


def test_database_and_backup_paths_must_be_private_and_not_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "control"
    root.mkdir(mode=0o700)
    store = BusinessStore.create(root / "business.sqlite")
    alias = tmp_path / "control-alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(PersistenceError, match="symlink"):
        BusinessStore.open(alias / "business.sqlite")

    database_path = root / "linked.sqlite"
    database_path.symlink_to(root / "missing.sqlite")

    with pytest.raises(PersistenceError, match="symlink"):
        BusinessStore.create(database_path)

    missing_path = root / "missing.sqlite"
    with pytest.raises(PersistenceError, match="does not exist"):
        BusinessStore.open(missing_path)
    assert not missing_path.exists()
    assert store.health().ready


def test_input_file_reference_stores_metadata_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    organisation, request, _scope = _created_request(store)
    file_ref = InputFileReference(
        file_id=new_id("fil"),
        org_id=organisation.org_id,
        request_id=request.request_id,
        storage_ref="opaque-storage-reference",
        display_name="sales.csv",
        detected_format="CSV",
        size_bytes=12,
        sha256=hashlib.sha256(b"csv bytes").hexdigest(),
    )

    assert (
        store.record_input_file(
            file_ref, actor_ref="operator_opaque_01", correlation_id="corr-file"
        )
        == file_ref
    )
    with store.connection() as connection:
        assert connection.execute("SELECT count(*) FROM input_file_references").fetchone()[0] == 1

    with pytest.raises(ValueError, match="safe filename"):
        InputFileReference(
            file_id=new_id("fil"),
            org_id=organisation.org_id,
            request_id=request.request_id,
            storage_ref="opaque-storage-reference-2",
            display_name="../outside.csv",
            detected_format="CSV",
            size_bytes=12,
            sha256=hashlib.sha256(b"csv bytes").hexdigest(),
        )
