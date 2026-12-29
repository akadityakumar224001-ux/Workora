from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path

import pytest

import workora_engine.application.dpc as dpc_adapter
from workora_engine.application import (
    AuthenticatedPrincipal,
    AuthorizationDeniedError,
    BusinessStore,
    DpcExecution,
    DpcExecutionState,
    DpcQaStatus,
    DpcReviewDecisionType,
    IdempotencyConflictError,
    InputFileReference,
    InvalidStateTransitionError,
    OptimisticConcurrencyError,
    Organisation,
    ProcessingPreference,
    RecordNotFoundError,
    RequestScopeVersion,
    RequestStatus,
    ServiceRequest,
    canonical_scope,
    new_id,
    utc_now,
)
from workora_engine.application.domain import DomainValidationError
from workora_engine.application.dpc import (
    BoundedDpcOffer,
    DpcExecutionService,
    DpcOperatorAccess,
    DpcOperatorAction,
    build_bounded_dpc_offer,
)
from workora_engine.application.identity import (
    IdentityProvisioner,
    IdentityService,
    IdentityVerificationError,
    VerifiedIdentityClaims,
)
from workora_engine.core.exceptions import ErrorCode, SecurityError
from workora_engine.core.models import FileId, JobId, canonical_sha256
from workora_engine.delivery import ArtifactRegistry, DeliveryService
from workora_engine.storage import (
    LocalMetadataStore,
    TenantExecutionContext,
    TenantScopedStorageBackend,
)


@dataclass(frozen=True)
class _DpcEnvironment:
    store: BusinessStore
    organisation: Organisation
    principal: AuthenticatedPrincipal
    context: TenantExecutionContext
    tenant_storage: TenantScopedStorageBackend
    metadata: LocalMetadataStore
    registry: ArtifactRegistry
    delivery: DeliveryService
    authorizer: _TestAuthorizer
    resolver: _StorageKeyResolver
    offer: BoundedDpcOffer


class _Verifier:
    def verify(self, assertion: object) -> VerifiedIdentityClaims:
        if assertion != "synthetic-operator":
            raise IdentityVerificationError
        return VerifiedIdentityClaims(
            issuer="https://identity.example.test",
            subject="synthetic-operator",
            identity_verified=True,
            email_verified=True,
        )


class _EnrollmentPolicy:
    def allows_account_enrollment(self, claims: VerifiedIdentityClaims) -> bool:
        del claims
        return True

    def allows_organisation_creation(self, claims: VerifiedIdentityClaims) -> bool:
        del claims
        return True


class _TestAuthorizer:
    def __init__(
        self,
        *,
        user_id: str,
        org_id: str,
        tenant_id: str,
        denied_actions: frozenset[DpcOperatorAction] = frozenset(),
        forged_org_id: str | None = None,
    ) -> None:
        self.user_id = user_id
        self.org_id = org_id
        self.tenant_id = tenant_id
        self.denied_actions = denied_actions
        self.forged_org_id = forged_org_id

    def authorize(
        self,
        principal: AuthenticatedPrincipal,
        *,
        resource_id: str,
        action: DpcOperatorAction,
    ) -> DpcOperatorAccess:
        del resource_id
        if (
            principal.user_id != self.user_id
            or principal.org_id != self.org_id
            or action in self.denied_actions
        ):
            raise AuthorizationDeniedError()
        org_id = self.forged_org_id or self.org_id
        context = TenantExecutionContext(
            tenant_id=self.tenant_id,
            org_id=org_id,
            actor_id=principal.user_id,
            verified_by_auth_layer=True,
        )
        return DpcOperatorAccess(
            org_id=org_id,
            actor_ref=principal.user_id,
            action=action,
            tenant_context=context,
        )


class _StorageKeyResolver:
    def __init__(self, *, replacement_key: str | None = None) -> None:
        self.replacement_key = replacement_key
        self.keys_by_reference: dict[str, str] = {}

    def resolve_storage_key(
        self,
        file_reference: InputFileReference,
        *,
        context: TenantExecutionContext,
    ) -> str:
        if context.org_id != file_reference.org_id:
            raise AuthorizationDeniedError()
        return self.replacement_key or self.keys_by_reference[file_reference.storage_ref]


@pytest.fixture
def dpc_environment(tmp_path: Path) -> _DpcEnvironment:
    control_root = tmp_path / "control"
    control_root.mkdir(mode=0o700)
    store = BusinessStore.create(control_root / "business.sqlite")
    identity = IdentityService(store, _Verifier())
    provisioner = IdentityProvisioner(store, identity, _EnrollmentPolicy())
    user = provisioner.provision_user("synthetic-operator")
    organisation = provisioner.provision_organisation(
        "synthetic-operator", display_name="Synthetic DPC"
    )
    principal = identity.authenticate("synthetic-operator", org_id=organisation.org_id)
    context = TenantExecutionContext(
        tenant_id=organisation.tenant_id,
        org_id=organisation.org_id,
        actor_id=user.user_id,
        verified_by_auth_layer=True,
    )
    tenant_storage = TenantScopedStorageBackend(tmp_path / "engine", context)
    metadata = LocalMetadataStore(
        tenant_storage.tenant_root_dir / "metadata",
        context=context,
    )
    registry = ArtifactRegistry.open_tenant_scoped(
        tenant_storage.tenant_root_dir / "registry",
        context=context,
    )
    delivery = DeliveryService(tenant_storage.as_isolated_backend(), registry)
    authorizer = _TestAuthorizer(
        user_id=user.user_id,
        org_id=organisation.org_id,
        tenant_id=organisation.tenant_id,
    )
    resolver = _StorageKeyResolver()
    config_root = Path(__file__).resolve().parents[2] / "config"
    offer = build_bounded_dpc_offer(config_root)
    return _DpcEnvironment(
        store=store,
        organisation=organisation,
        principal=principal,
        context=context,
        tenant_storage=tenant_storage,
        metadata=metadata,
        registry=registry,
        delivery=delivery,
        authorizer=authorizer,
        resolver=resolver,
        offer=offer,
    )


def _new_request(
    environment: _DpcEnvironment,
    *,
    ready: bool = True,
) -> tuple[ServiceRequest, RequestScopeVersion]:
    store = environment.store
    organisation = environment.organisation
    request_id = new_id("req")
    scope_json, scope_sha256 = canonical_scope(
        {
            "business_outcome": "reconcile synthetic monthly invoices",
            "synthetic_only": True,
        }
    )
    now = utc_now()
    scope = RequestScopeVersion(
        request_id=request_id,
        org_id=organisation.org_id,
        scope_version=1,
        configuration_version="p196-synthetic-v1",
        scope_json=scope_json,
        scope_sha256=scope_sha256,
        created_at=now,
    )
    request = ServiceRequest(
        request_id=request_id,
        org_id=organisation.org_id,
        requester_ref="synthetic_requester",
        service_code="DPC",
        status=RequestStatus.DRAFT,
        scope_version=1,
        configuration_version="p196-synthetic-v1",
        processing_preference=ProcessingPreference.PRIVATE,
        processing_policy_version="p196-synthetic-policy-v1",
        created_at=now,
        updated_at=now,
    )
    store.create_request(
        request,
        scope,
        idempotency_key=f"request-{request_id}",
        correlation_id=new_id("cor"),
    )
    if ready:
        for target in (
            RequestStatus.SUBMITTED,
            RequestStatus.TRIAGE,
            RequestStatus.QUOTED,
            RequestStatus.ACCEPTED,
            RequestStatus.INTAKE_PENDING,
            RequestStatus.READY,
        ):
            request = store.transition_request(
                organisation.org_id,
                request.request_id,
                target,
                expected_version=request.version,
                actor_ref=request.requester_ref,
                correlation_id=new_id("cor"),
            )
    return request, scope


def _add_csv_input(
    environment: _DpcEnvironment,
    request: ServiceRequest,
    *,
    rows: tuple[str, ...] = (
        "synthetic-001,Northwind,2026-01-01,10.00,USD",
        "synthetic-002,Contoso,2026-01-02,20.00,USD",
    ),
) -> InputFileReference:
    store = environment.store
    tenant_storage = environment.tenant_storage
    context = environment.context
    content = (
        "customer_id,customer_name,invoice_date,net_amount,currency\n" + "\n".join(rows) + "\n"
    ).encode("utf-8")
    file_id = new_id("file")
    job_id = new_id("job")
    storage_ref = tenant_storage.save_input(JobId(job_id), FileId(file_id), content)
    reference = InputFileReference(
        file_id=file_id,
        org_id=request.org_id,
        request_id=request.request_id,
        storage_ref=file_id,
        display_name="synthetic-invoices.csv",
        detected_format="csv",
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    store.record_input_file(
        reference,
        actor_ref=context.actor_id,
        correlation_id=new_id("cor"),
    )
    environment.resolver.keys_by_reference[file_id] = storage_ref
    return reference


def _service(
    environment: _DpcEnvironment,
    *,
    authorizer: _TestAuthorizer | None = None,
    resolver: _StorageKeyResolver | None = None,
) -> DpcExecutionService:
    return DpcExecutionService(
        environment.store,
        environment.offer,
        authorizer or environment.authorizer,
        resolver or environment.resolver,
        environment.tenant_storage,
        environment.metadata,
        environment.delivery,
    )


def test_synthetic_dpc_execute_publish_audit_and_restart(
    dpc_environment: _DpcEnvironment,
) -> None:
    request, _scope = _new_request(dpc_environment)
    _add_csv_input(dpc_environment, request)
    service = _service(dpc_environment)
    principal = dpc_environment.principal

    execution = service.execute(
        principal, request.request_id, idempotency_key="synthetic-idempotency-key-01"
    )
    assert execution.state is DpcExecutionState.COMPLETED
    assert execution.qa_status is DpcQaStatus.PASSED
    assert execution.input_record_count == 2
    assert execution.output_record_count == 2
    assert execution.output_manifest_key is not None

    duplicate = service.execute(
        principal, request.request_id, idempotency_key="synthetic-idempotency-key-01"
    )
    assert duplicate.execution_id == execution.execution_id

    denied_publisher = _TestAuthorizer(
        user_id=dpc_environment.authorizer.user_id,
        org_id=dpc_environment.authorizer.org_id,
        tenant_id=dpc_environment.authorizer.tenant_id,
        denied_actions=frozenset({DpcOperatorAction.PUBLISH}),
    )
    with pytest.raises(AuthorizationDeniedError):
        _service(dpc_environment, authorizer=denied_publisher).publish(
            principal, execution.execution_id
        )
    assert (
        dpc_environment.store.get_dpc_execution(request.org_id, execution.execution_id).state
        is DpcExecutionState.COMPLETED
    )

    delivered = service.publish(principal, execution.execution_id)
    assert delivered.state is DpcExecutionState.DELIVERED
    assert delivered.delivery_id is not None

    restarted = BusinessStore.open(dpc_environment.store.path)
    assert restarted.get_dpc_execution(request.org_id, execution.execution_id) == delivered
    event_types = {
        str(event["event_type"]) for event in restarted.list_audit_events(request.org_id)
    }
    assert {
        "DPC_EXECUTION_CREATED",
        "DPC_EXECUTION_TRANSITIONED",
    }.issubset(event_types)
    assert "DPC_DELIVERY_ATTEMPT_FAILED" not in event_types


def test_operator_and_tenant_boundaries_fail_closed(
    dpc_environment: _DpcEnvironment,
) -> None:
    request, _scope = _new_request(dpc_environment)
    _add_csv_input(dpc_environment, request)
    principal = dpc_environment.principal
    environment_authorizer = dpc_environment.authorizer

    denied = _TestAuthorizer(
        user_id=environment_authorizer.user_id,
        org_id=environment_authorizer.org_id,
        tenant_id=environment_authorizer.tenant_id,
        denied_actions=frozenset({DpcOperatorAction.EXECUTE}),
    )
    with pytest.raises(AuthorizationDeniedError):
        _service(dpc_environment, authorizer=denied).execute(
            principal,
            request.request_id,
            idempotency_key="synthetic-denied-operation-01",
        )

    forged = _TestAuthorizer(
        user_id=environment_authorizer.user_id,
        org_id=environment_authorizer.org_id,
        tenant_id=environment_authorizer.tenant_id,
        forged_org_id=new_id("org"),
    )
    with pytest.raises(AuthorizationDeniedError):
        _service(dpc_environment, authorizer=forged).execute(
            principal,
            request.request_id,
            idempotency_key="synthetic-forged-tenant-01",
        )

    foreign_key = f"tenants/{new_id('tenant')}/inputs/{new_id('job')}/{new_id('file')}"
    with pytest.raises(SecurityError) as error:
        _service(
            dpc_environment,
            resolver=_StorageKeyResolver(replacement_key=foreign_key),
        ).execute(
            principal,
            request.request_id,
            idempotency_key="synthetic-cross-tenant-key-01",
        )
    assert error.value.code is ErrorCode.ACCESS_VIOLATION


def test_dpc_requires_ready_request_for_execution_and_publication(
    dpc_environment: _DpcEnvironment,
) -> None:
    draft, _scope = _new_request(dpc_environment, ready=False)
    _add_csv_input(dpc_environment, draft)
    service = _service(dpc_environment)
    with pytest.raises(InvalidStateTransitionError, match="READY"):
        service.execute(
            dpc_environment.principal,
            draft.request_id,
            idempotency_key="synthetic-draft-execution-01",
        )

    request, _scope = _new_request(dpc_environment)
    _add_csv_input(dpc_environment, request)
    execution = service.execute(
        dpc_environment.principal,
        request.request_id,
        idempotency_key="synthetic-ready-execution-01",
    )
    assert execution.state is DpcExecutionState.COMPLETED
    cancelled = dpc_environment.store.transition_request(
        request.org_id,
        request.request_id,
        RequestStatus.CANCELLED,
        expected_version=request.version,
        actor_ref=request.requester_ref,
        correlation_id=new_id("cor"),
    )
    assert cancelled.status is RequestStatus.CANCELLED
    with pytest.raises(InvalidStateTransitionError, match="remain READY"):
        service.publish(dpc_environment.principal, execution.execution_id)
    assert (
        dpc_environment.store.get_dpc_execution(request.org_id, execution.execution_id).state
        is DpcExecutionState.COMPLETED
    )


def test_invalid_review_and_lifecycle_transitions_are_rejected(
    dpc_environment: _DpcEnvironment,
) -> None:
    request, _scope = _new_request(dpc_environment)
    _add_csv_input(
        dpc_environment,
        request,
        rows=(
            "synthetic-001,Northwind,2026-01-01,10.00,USD",
            "synthetic-001,Northwind Duplicate,2026-01-01,10.00,USD",
        ),
    )
    service = _service(dpc_environment)
    principal = dpc_environment.principal
    execution = service.execute(
        principal, request.request_id, idempotency_key="synthetic-review-case-01"
    )
    assert execution.state is DpcExecutionState.HUMAN_REVIEW_REQUIRED
    assert execution.output_manifest_key is None

    with pytest.raises(InvalidStateTransitionError):
        service.publish(principal, execution.execution_id)
    with pytest.raises(InvalidStateTransitionError):
        service.retry(
            principal,
            execution.execution_id,
            idempotency_key="synthetic-invalid-retry-01",
        )
    with pytest.raises(InvalidStateTransitionError):
        service.decide_review(
            principal,
            execution.execution_id,
            DpcReviewDecisionType.APPROVE_FOR_DELIVERY,
        )
    denied_reviewer = _TestAuthorizer(
        user_id=dpc_environment.authorizer.user_id,
        org_id=dpc_environment.authorizer.org_id,
        tenant_id=dpc_environment.authorizer.tenant_id,
        denied_actions=frozenset({DpcOperatorAction.REVIEW}),
    )
    with pytest.raises(AuthorizationDeniedError):
        _service(dpc_environment, authorizer=denied_reviewer).decide_review(
            principal,
            execution.execution_id,
            DpcReviewDecisionType.REJECT,
        )
    rejected = service.decide_review(
        principal,
        execution.execution_id,
        DpcReviewDecisionType.REJECT,
    )
    assert rejected.state is DpcExecutionState.QA_REJECTED


def test_interrupted_execution_is_audited_and_can_be_retried(
    dpc_environment: _DpcEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _scope = _new_request(dpc_environment)
    _add_csv_input(dpc_environment, request)
    service = _service(dpc_environment)

    def interrupted(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise RuntimeError("synthetic process interruption")

    with monkeypatch.context() as patch:
        patch.setattr(dpc_adapter, "run_data_processing_pipeline", interrupted)
        with pytest.raises(RuntimeError, match="synthetic process interruption"):
            service.execute(
                dpc_environment.principal,
                request.request_id,
                idempotency_key="synthetic-interrupted-run-01",
            )

    with dpc_environment.store.connection() as connection:
        row = connection.execute(
            """SELECT execution_id FROM dpc_executions
               WHERE org_id = ? AND request_id = ?""",
            (request.org_id, request.request_id),
        ).fetchone()
    assert row is not None
    interrupted_execution = dpc_environment.store.get_dpc_execution(
        request.org_id, str(row["execution_id"])
    )
    assert interrupted_execution.state is DpcExecutionState.PROCESSING

    recovered = service.recover_interrupted(dpc_environment.principal)
    assert len(recovered) == 1
    assert recovered[0].execution_id == interrupted_execution.execution_id
    assert recovered[0].state is DpcExecutionState.FAILED
    assert recovered[0].failure_code == "INTERRUPTED_OPERATION"

    retried = service.retry(
        dpc_environment.principal,
        recovered[0].execution_id,
        idempotency_key="synthetic-retry-run-01",
    )
    assert retried.state is DpcExecutionState.COMPLETED
    assert retried.retry_of_execution_id == recovered[0].execution_id
    assert (
        service.retry(
            dpc_environment.principal,
            recovered[0].execution_id,
            idempotency_key="synthetic-retry-run-01",
        ).execution_id
        == retried.execution_id
    )
    event_types = {
        str(event["event_type"])
        for event in dpc_environment.store.list_audit_events(request.org_id)
    }
    assert "DPC_EXECUTION_RECOVERED" in event_types


def test_persistence_duplicate_concurrency_rollback_and_tenant_scoping(
    dpc_environment: _DpcEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = dpc_environment.store
    request, _scope = _new_request(dpc_environment)
    org_id = request.org_id
    empty_digest = canonical_sha256({"synthetic": True})
    candidate = DpcExecution(
        execution_id=new_id("dpc"),
        org_id=org_id,
        request_id=request.request_id,
        actor_ref="synthetic-operator",
        offer_version="p196-dpc-csv-snapshot-v1",
        configuration_fingerprint=empty_digest,
        input_manifest_sha256=empty_digest,
        idempotency_key_hash=empty_digest,
        request_sha256=empty_digest,
        engine_job_id=new_id("job"),
        engine_execution_id=new_id("exec"),
    )

    draft_request, _draft_scope = _new_request(dpc_environment, ready=False)
    draft_candidate = replace(
        candidate,
        execution_id=new_id("dpc"),
        request_id=draft_request.request_id,
        idempotency_key_hash=canonical_sha256({"draft-key": True}),
    )
    with pytest.raises(InvalidStateTransitionError, match="READY"):
        store.create_dpc_execution(
            draft_candidate,
            actor_ref="synthetic-operator",
            correlation_id=new_id("cor"),
        )

    original_append = store._append_event

    def fail_audit(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr(store, "_append_event", fail_audit)
    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        store.create_dpc_execution(
            candidate,
            actor_ref="synthetic-operator",
            correlation_id=new_id("cor"),
        )
    with pytest.raises(RecordNotFoundError):
        store.get_dpc_execution(org_id, candidate.execution_id)
    monkeypatch.setattr(store, "_append_event", original_append)

    created = store.create_dpc_execution(
        candidate,
        actor_ref="synthetic-operator",
        correlation_id=new_id("cor"),
    )
    with pytest.raises(IdempotencyConflictError, match="retry lineage"):
        store.create_dpc_execution(
            replace(
                candidate,
                execution_id=new_id("dpc"),
                engine_job_id=new_id("job"),
                engine_execution_id=new_id("exec"),
                retry_of_execution_id=new_id("dpc"),
            ),
            actor_ref="synthetic-operator",
            correlation_id=new_id("cor"),
        )
    with pytest.raises(IdempotencyConflictError):
        store.create_dpc_execution(
            replace(
                candidate,
                execution_id=new_id("dpc"),
                engine_job_id=new_id("job"),
                engine_execution_id=new_id("exec"),
                request_sha256=canonical_sha256({"different": True}),
            ),
            actor_ref="synthetic-operator",
            correlation_id=new_id("cor"),
        )
    with pytest.raises(sqlite3.IntegrityError):
        store.create_dpc_execution(
            replace(
                candidate,
                actor_ref="synthetic-second-operator",
                idempotency_key_hash=canonical_sha256({"different-key": True}),
            ),
            actor_ref="synthetic-second-operator",
            correlation_id=new_id("cor"),
        )

    with pytest.raises(InvalidStateTransitionError):
        store.transition_dpc_execution(
            org_id,
            created.execution_id,
            DpcExecutionState.DELIVERED,
            expected_version=created.version,
            actor_ref="synthetic-operator",
            correlation_id=new_id("cor"),
            delivery_id="delivery_synthetic",
        )

    def transition() -> str:
        try:
            store.transition_dpc_execution(
                org_id,
                created.execution_id,
                DpcExecutionState.PROCESSING,
                expected_version=created.version,
                actor_ref="synthetic-operator",
                correlation_id=new_id("cor"),
            )
            return "updated"
        except (InvalidStateTransitionError, OptimisticConcurrencyError):
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(pool.map(lambda _: transition(), range(2)))
    assert outcomes.count("updated") == 1
    assert outcomes.count("conflict") == 1

    other_org = Organisation(
        org_id=new_id("org"),
        tenant_id=new_id("tenant"),
        display_name="Other synthetic organisation",
    )
    store.create_organisation(
        other_org,
        actor_ref="synthetic-operator",
        correlation_id=new_id("cor"),
    )
    with pytest.raises(RecordNotFoundError):
        store.get_dpc_execution(other_org.org_id, created.execution_id)


def test_offer_rejects_unbounded_pipeline_configuration(
    dpc_environment: _DpcEnvironment,
) -> None:
    offer = dpc_environment.offer
    with pytest.raises(ValueError, match="outside the approved bounded slice"):
        BoundedDpcOffer(
            inputs=offer.inputs,
            pipeline_config=type(offer.pipeline_config)(reject_on_any_input_rejection=True),
        )
    changed_mapping = replace(
        offer.inputs.mapping_policy,
        schema_version=f"{offer.inputs.mapping_policy.schema_version}-changed",
    )
    changed_inputs = replace(offer.inputs, mapping_policy=changed_mapping)
    changed_offer = BoundedDpcOffer(
        inputs=changed_inputs,
        pipeline_config=offer.pipeline_config,
    )
    assert changed_offer.configuration_fingerprint != offer.configuration_fingerprint


@pytest.mark.parametrize("record_count", (100, 1_000, 5_000))
def test_bounded_dpc_capacity_measurement(
    dpc_environment: _DpcEnvironment,
    record_count: int,
) -> None:
    rows = tuple(
        f"synthetic-{index:08d},Synthetic Customer {index},"
        f"{date(2026, 1, 1) + timedelta(days=index % 365):%Y-%m-%d},"
        f"{index + 1}.00,USD"
        for index in range(record_count)
    )
    request, _scope = _new_request(dpc_environment)
    reference = _add_csv_input(dpc_environment, request, rows=rows)
    service = _service(dpc_environment)

    tracemalloc.start()
    started = time.perf_counter()
    execution = service.execute(
        dpc_environment.principal,
        request.request_id,
        idempotency_key=f"synthetic-capacity-{record_count:05d}",
    )
    delivered = service.publish(dpc_environment.principal, execution.execution_id)
    duration_seconds = time.perf_counter() - started
    _, peak_memory_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert delivered.state is DpcExecutionState.DELIVERED
    assert delivered.qa_status is DpcQaStatus.PASSED
    assert delivered.input_record_count == record_count
    assert delivered.output_record_count == record_count
    assert delivered.delivery_id is not None
    _, artifacts = dpc_environment.delivery.ensure_completed_delivery(delivered.delivery_id)
    output_bytes = sum(artifact.size_bytes for artifact in artifacts)
    measurement = {
        "records": record_count,
        "input_bytes": reference.size_bytes,
        "output_bytes": output_bytes,
        "duration_seconds": round(duration_seconds, 6),
        "peak_tracemalloc_bytes": peak_memory_bytes,
        "qa_status": delivered.qa_status.value,
        "exception_count": delivered.exception_count,
        "delivered": delivered.state is DpcExecutionState.DELIVERED,
    }
    print(json.dumps(measurement, sort_keys=True))


def test_request_domain_rejects_unapproved_service_selection() -> None:
    with pytest.raises(DomainValidationError, match="only the DPC service code"):
        ServiceRequest(
            request_id=new_id("req"),
            org_id=new_id("org"),
            requester_ref="synthetic",
            service_code="RBI",
            status=RequestStatus.DRAFT,
            scope_version=1,
            configuration_version="p196-v1",
            processing_preference=ProcessingPreference.PRIVATE,
            processing_policy_version="p196-policy-v1",
        )
