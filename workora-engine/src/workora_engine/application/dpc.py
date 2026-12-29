"""Synthetic-only application adapter for the first bounded DPC slice.

No production operator authorizer or promoted-input resolver is provided or wired here.
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from threading import Lock
from typing import Protocol

from workora_engine.application.domain import (
    DpcExecution,
    DpcExecutionState,
    DpcQaStatus,
    DpcReviewDecision,
    DpcReviewDecisionReason,
    DpcReviewDecisionType,
    DpcReviewFinding,
    DpcReviewReason,
    InputFileReference,
    RequestScopeVersion,
    RequestStatus,
    ServiceRequest,
    new_id,
)
from workora_engine.application.identity import (
    AuthenticatedPrincipal,
    AuthorizationDeniedError,
)
from workora_engine.application.persistence import (
    BusinessStore,
    InvalidStateTransitionError,
    OptimisticConcurrencyError,
)
from workora_engine.core.config import load_app_config
from workora_engine.core.exceptions import ErrorCode, SecurityError, WorkoraError
from workora_engine.core.models import ExecutionId, JobId, canonical_sha256
from workora_engine.core.status import JobStatus, QualityStatus
from workora_engine.delivery.service import DeliveryService
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.processing.data_processing_pipeline import (
    DataProcessingPipelineInputs,
    run_data_processing_pipeline,
)
from workora_engine.processing.models import PipelineConfig, PipelineExecutionResult
from workora_engine.schema import load_mapping_policy
from workora_engine.services.data_processing import (
    DeduplicationConfig,
    OutputFormat,
    load_consolidation_config,
)
from workora_engine.storage.metadata import LocalMetadataStore
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    assert_registry_context_match,
    require_verified_tenant_context,
)
from workora_engine.storage.tenant_local import TenantScopedStorageBackend
from workora_engine.validation import load_quality_config

P196_DPC_OFFER_VERSION = "p196-dpc-csv-snapshot-v1"
_MAX_INPUT_FILES = 3
_MAX_INPUT_BYTES = 2 * 1024 * 1024
_MAX_INPUT_RECORDS = 20_000
_MAX_OUTPUT_BYTES = 8 * 1024 * 1024
_REQUIRED_HEADERS = frozenset(
    {"customer_id", "customer_name", "invoice_date", "net_amount", "currency"}
)
_CANONICAL_HEADERS = frozenset({"customer_id", "customer_name", "invoice_date", "net_amount"})


class DpcOperatorAction(StrEnum):
    EXECUTE = "EXECUTE"
    REVIEW = "REVIEW"
    PUBLISH = "PUBLISH"
    RECOVER = "RECOVER"


class DpcOfferViolationError(ValueError):
    """A request or input falls outside the single bounded synthetic DPC offer."""


@dataclass(frozen=True, slots=True)
class DpcOperatorAccess:
    """Trusted authorization result supplied by a separately implemented policy."""

    org_id: str
    actor_ref: str
    action: DpcOperatorAction
    tenant_context: TenantExecutionContext

    def __post_init__(self) -> None:
        if not isinstance(self.action, DpcOperatorAction):
            raise AuthorizationDeniedError()
        context = require_verified_tenant_context(self.tenant_context)
        if (
            context.org_id != self.org_id
            or context.actor_id != self.actor_ref
            or not self.org_id
            or not self.actor_ref
        ):
            raise AuthorizationDeniedError()


class DpcOperatorAuthorizer(Protocol):
    """Production implementations must enforce the requested operator capability."""

    def authorize(
        self,
        principal: AuthenticatedPrincipal,
        *,
        resource_id: str,
        action: DpcOperatorAction,
    ) -> DpcOperatorAccess: ...


class DpcInputResolver(Protocol):
    """Resolve only an internally recorded, eligible reference to a tenant storage key."""

    def resolve_storage_key(
        self,
        file_reference: InputFileReference,
        *,
        context: TenantExecutionContext,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class BoundedDpcOffer:
    inputs: DataProcessingPipelineInputs
    pipeline_config: PipelineConfig
    version: str = P196_DPC_OFFER_VERSION

    def __post_init__(self) -> None:
        config = self.inputs.consolidation_config
        if self.version != P196_DPC_OFFER_VERSION:
            raise ValueError("Only the P1.9.6 bounded DPC offer is supported.")
        if (
            config.output_formats != (OutputFormat.CSV,)
            or config.transformation_rules
            or self.inputs.reconciliation_config is not None
            or self.inputs.reconciliation_source_b_csv is not None
            or self.inputs.deduplication_config is None
            or self.inputs.deduplication_config.fuzzy_enabled
            or self.pipeline_config != PipelineConfig()
        ):
            raise ValueError("DPC offer configuration is outside the approved bounded slice.")

    @property
    def configuration_fingerprint(self) -> str:
        mapping = self.inputs.mapping_policy
        return canonical_sha256(
            {
                "offer_version": self.version,
                "inputs": self.inputs.subconfig_fingerprint(),
                "mapping_policy": {
                    "schema_version": mapping.schema_version,
                    "canonical_fields": [
                        {
                            "name": field.name,
                            "expected_type": field.expected_type.value,
                            "required": field.required,
                            "aliases": list(field.aliases),
                            "forbidden_conflicts": list(field.forbidden_conflicts),
                            "description": field.description,
                        }
                        for field in mapping.canonical_fields
                    ],
                    "auto_approve_exact": mapping.auto_approve_exact,
                    "auto_approve_normalised": mapping.auto_approve_normalised,
                    "auto_approve_configured_alias": mapping.auto_approve_configured_alias,
                    "review_token_similarity_threshold": (
                        mapping.review_token_similarity_threshold
                    ),
                    "min_semantic_similarity_threshold": (
                        mapping.min_semantic_similarity_threshold
                    ),
                    "allow_auto_approve_with_type_mismatch": (
                        mapping.allow_auto_approve_with_type_mismatch
                    ),
                    "manual_overrides": dict(mapping.manual_overrides),
                },
                "pipeline_config": self.pipeline_config.to_canonical_dict(),
            }
        )


def build_bounded_dpc_offer(config_root: Path) -> BoundedDpcOffer:
    """Build the CSV-only offer from existing validated engine configuration."""
    if config_root.is_symlink():
        raise ValueError("DPC configuration root must not be a symlink.")
    root = config_root.resolve(strict=True)
    app_config = load_app_config(root / "engine.json", root / "limits.json")
    consolidation = load_consolidation_config(root / "consolidation.example.json")
    consolidation = replace(
        consolidation,
        transformation_rules=(),
        output_formats=(OutputFormat.CSV,),
        include_source_filename_in_output=False,
    )
    inputs = DataProcessingPipelineInputs(
        limits=app_config.limits,
        mapping_policy=load_mapping_policy(root / "mapping_policy.example.json"),
        consolidation_config=consolidation,
        quality_config=load_quality_config(root / "quality_rules.example.json"),
        deduplication_config=DeduplicationConfig(
            exact_match_enabled=True,
            business_key_fields=("customer_id", "invoice_date"),
            conflict_check_fields=("net_amount",),
            numeric_fields=("net_amount",),
            fuzzy_enabled=False,
        ),
        dataset_id="p196_invoice_snapshots",
    )
    return BoundedDpcOffer(inputs=inputs, pipeline_config=PipelineConfig())


@dataclass(frozen=True, slots=True)
class _PreparedInput:
    reference: InputFileReference
    storage_key: str
    path: Path


@dataclass(frozen=True, slots=True)
class _Preflight:
    input_file_count: int
    input_bytes: int
    input_record_count: int
    findings: tuple[tuple[DpcReviewReason, str], ...]


@dataclass(frozen=True, slots=True)
class _QaAssessment:
    target: DpcExecutionState
    status: DpcQaStatus
    output_record_count: int
    exception_count: int
    output_manifest_key: str | None
    findings: tuple[tuple[DpcReviewReason, str], ...]


class DpcExecutionService:
    """Tenant-scoped coordinator; production authorization and input promotion are external."""

    def __init__(
        self,
        store: BusinessStore,
        offer: BoundedDpcOffer,
        authorizer: DpcOperatorAuthorizer,
        input_resolver: DpcInputResolver,
        tenant_storage: TenantScopedStorageBackend,
        metadata_store: LocalMetadataStore,
        delivery_service: DeliveryService,
    ) -> None:
        context = require_verified_tenant_context(tenant_storage.context)
        if context.org_id is None:
            raise ValueError("DPC storage must be bound to one organisation.")
        assert_registry_context_match(context, metadata_store.context, label="DPC metadata store")
        assert_registry_context_match(
            context, delivery_service.registry.context, label="DPC delivery registry"
        )
        self._store = store
        self._offer = offer
        self._authorizer = authorizer
        self._input_resolver = input_resolver
        self._tenant_storage = tenant_storage
        self._storage = tenant_storage.as_isolated_backend()
        self._metadata_store = metadata_store
        self._delivery = delivery_service
        self._execution_lock = Lock()

    def execute(
        self,
        principal: AuthenticatedPrincipal,
        request_id: str,
        *,
        idempotency_key: str,
    ) -> DpcExecution:
        access = self._authorize(principal, request_id, DpcOperatorAction.EXECUTE)
        request, _scope, inputs, preflight, input_digest, request_digest = self._prepare(
            request_id, access
        )
        candidate = self._new_execution(
            request,
            access,
            idempotency_key=idempotency_key,
            input_digest=input_digest,
            request_digest=request_digest,
            engine_job_id=new_id("job"),
            retry_of_execution_id=None,
        )
        saved = self._store.create_dpc_execution(
            candidate,
            actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
        )
        if saved.execution_id != candidate.execution_id:
            return saved
        if preflight.findings:
            findings = self._make_findings(saved, preflight.findings)
            return self._store.transition_dpc_execution(
                saved.org_id,
                saved.execution_id,
                DpcExecutionState.HUMAN_REVIEW_REQUIRED,
                expected_version=saved.version,
                actor_ref=access.actor_ref,
                correlation_id=new_id("cor"),
                qa_status=DpcQaStatus.REVIEW_REQUIRED,
                input_file_count=preflight.input_file_count,
                input_bytes=preflight.input_bytes,
                input_record_count=preflight.input_record_count,
                output_record_count=0,
                exception_count=len(findings),
                findings=findings,
            )
        return self._run(saved, access, inputs, preflight)

    def retry(
        self,
        principal: AuthenticatedPrincipal,
        execution_id: str,
        *,
        idempotency_key: str,
    ) -> DpcExecution:
        access = self._authorize(principal, execution_id, DpcOperatorAction.EXECUTE)
        parent = self._store.get_dpc_execution(access.org_id, execution_id)
        if parent.state is not DpcExecutionState.FAILED:
            raise InvalidStateTransitionError("Only a failed DPC execution can be retried.")
        request, _scope, inputs, preflight, input_digest, request_digest = self._prepare(
            parent.request_id, access
        )
        if preflight.findings:
            raise DpcOfferViolationError("Retry inputs no longer satisfy the bounded DPC offer.")
        if input_digest != parent.input_manifest_sha256 or request_digest != parent.request_sha256:
            raise InvalidStateTransitionError(
                "Retry inputs or approved configuration differ from the failed execution."
            )
        candidate = self._new_execution(
            request,
            access,
            idempotency_key=idempotency_key,
            input_digest=input_digest,
            request_digest=request_digest,
            engine_job_id=parent.engine_job_id,
            retry_of_execution_id=parent.execution_id,
        )
        saved = self._store.create_dpc_execution(
            candidate,
            actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
        )
        if saved.execution_id != candidate.execution_id:
            return saved
        return self._run(saved, access, inputs, preflight, retry_of=parent.engine_execution_id)

    def decide_review(
        self,
        principal: AuthenticatedPrincipal,
        execution_id: str,
        decision: DpcReviewDecisionType,
    ) -> DpcExecution:
        access = self._authorize(principal, execution_id, DpcOperatorAction.REVIEW)
        current = self._store.get_dpc_execution(access.org_id, execution_id)
        findings = self._store.list_dpc_review_findings(access.org_id, execution_id)
        reason = (
            DpcReviewDecisionReason.ACCEPTED_AFTER_REVIEW
            if decision is DpcReviewDecisionType.APPROVE_FOR_DELIVERY
            else DpcReviewDecisionReason.REJECTED_UNRESOLVED
        )
        record = DpcReviewDecision(
            decision_id=new_id("rev"),
            org_id=access.org_id,
            execution_id=execution_id,
            actor_ref=access.actor_ref,
            decision=decision,
            reason=reason,
            exception_refs=tuple(sorted(item.exception_ref for item in findings)),
        )
        return self._store.decide_dpc_review(
            record,
            expected_version=current.version,
            correlation_id=new_id("cor"),
        )

    def publish(
        self,
        principal: AuthenticatedPrincipal,
        execution_id: str,
    ) -> DpcExecution:
        access = self._authorize(principal, execution_id, DpcOperatorAction.PUBLISH)
        current = self._store.get_dpc_execution(access.org_id, execution_id)
        if current.state is DpcExecutionState.DELIVERED:
            self._verify_completed_delivery(current, access)
            return current
        request = self._store.get_request(access.org_id, current.request_id)
        if request.status is not RequestStatus.READY:
            raise InvalidStateTransitionError(
                "DPC delivery requires the parent request to remain READY."
            )
        if current.state is DpcExecutionState.COMPLETED:
            current = self._store.transition_dpc_execution(
                current.org_id,
                current.execution_id,
                DpcExecutionState.DELIVERY_PENDING,
                expected_version=current.version,
                actor_ref=access.actor_ref,
                correlation_id=new_id("cor"),
            )
        if current.state is not DpcExecutionState.DELIVERY_PENDING:
            raise InvalidStateTransitionError(
                "Only QA-complete or explicitly reviewed DPC executions can be published."
            )
        try:
            packages = self._delivery.registry.list_packages(
                job_id=current.engine_job_id,
                execution_id=current.engine_execution_id,
            )
            if len(packages) > 1:
                raise WorkoraError(
                    "More than one delivery package exists for this execution.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            if packages:
                package_id = packages[0].package_id
            else:
                if current.output_manifest_key is None:
                    raise InvalidStateTransitionError(
                        "DPC execution has no verified output manifest."
                    )
                self._storage.resolve_internal_path(current.output_manifest_key)
                result = self._delivery.build_and_publish_from_manifest(current.output_manifest_key)
                package_id = result.package.package_id
            self._verify_package(package_id, current, access)
        except WorkoraError:
            self._store.record_dpc_delivery_failure(
                access.org_id,
                execution_id,
                actor_ref=access.actor_ref,
                correlation_id=new_id("cor"),
            )
            raise
        return self._store.transition_dpc_execution(
            current.org_id,
            current.execution_id,
            DpcExecutionState.DELIVERED,
            expected_version=current.version,
            actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
            delivery_id=package_id,
        )

    def recover_interrupted(
        self,
        principal: AuthenticatedPrincipal,
    ) -> tuple[DpcExecution, ...]:
        access = self._authorize(
            principal,
            principal.org_id if isinstance(principal, AuthenticatedPrincipal) else "",
            DpcOperatorAction.RECOVER,
        )
        with self._execution_lock:
            return self._store.recover_interrupted_dpc_executions(
                access.org_id,
                actor_ref=access.actor_ref,
                correlation_id=new_id("cor"),
            )

    def _authorize(
        self,
        principal: AuthenticatedPrincipal,
        resource_id: str,
        action: DpcOperatorAction,
    ) -> DpcOperatorAccess:
        if not isinstance(principal, AuthenticatedPrincipal):
            raise AuthorizationDeniedError()
        access = self._authorizer.authorize(principal, resource_id=resource_id, action=action)
        if not isinstance(access, DpcOperatorAccess):
            raise AuthorizationDeniedError()
        context = require_verified_tenant_context(access.tenant_context)
        if (
            access.action is not action
            or access.actor_ref != principal.user_id
            or access.org_id != principal.org_id
            or context.actor_id != access.actor_ref
            or context.org_id != access.org_id
        ):
            raise AuthorizationDeniedError()
        assert_registry_context_match(self._tenant_storage.context, context, label="DPC storage")
        with self._store.connection() as connection:
            organisation = connection.execute(
                "SELECT tenant_id, status FROM organisations WHERE org_id = ?",
                (access.org_id,),
            ).fetchone()
        if (
            organisation is None
            or str(organisation["status"]) != "ACTIVE"
            or str(organisation["tenant_id"]) != context.tenant_id
        ):
            raise AuthorizationDeniedError()
        return access

    def _prepare(
        self,
        request_id: str,
        access: DpcOperatorAccess,
    ) -> tuple[
        ServiceRequest,
        RequestScopeVersion,
        tuple[_PreparedInput, ...],
        _Preflight,
        str,
        str,
    ]:
        request = self._store.get_request(access.org_id, request_id)
        if request.status is not RequestStatus.READY:
            raise InvalidStateTransitionError("DPC execution requires a READY request.")
        if request.service_code != "DPC":
            raise DpcOfferViolationError("The bounded offer supports DPC requests only.")
        scope = self._store.get_request_scope(
            access.org_id, request.request_id, request.scope_version
        )
        references = self._store.list_input_file_references(access.org_id, request.request_id)
        if not references:
            raise DpcOfferViolationError("No internally recorded inputs are available.")
        if len(references) > _MAX_INPUT_FILES:
            raise DpcOfferViolationError("The bounded DPC offer accepts at most three CSV files.")
        declared_bytes = sum(reference.size_bytes for reference in references)
        if declared_bytes > _MAX_INPUT_BYTES:
            raise DpcOfferViolationError("Input exceeds the bounded DPC offer's 2 MiB limit.")

        prepared: list[_PreparedInput] = []
        for reference in references:
            if reference.org_id != access.org_id or reference.request_id != request.request_id:
                raise SecurityError(
                    "DPC input reference does not belong to the authorized request.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            storage_key = self._input_resolver.resolve_storage_key(
                reference, context=access.tenant_context
            )
            path = self._tenant_storage.resolve_internal_path(storage_key)
            digest, size_bytes = compute_sha256_file(path, max_bytes=_MAX_INPUT_BYTES)
            if digest != reference.sha256 or size_bytes != reference.size_bytes:
                raise SecurityError(
                    "DPC input content does not match its immutable business reference.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            prepared.append(_PreparedInput(reference, storage_key, path))
        prepared.sort(key=lambda item: item.reference.file_id)
        preflight = self._preflight(tuple(prepared))
        input_digest = canonical_sha256(
            [
                {
                    "file_id": item.reference.file_id,
                    "format": item.reference.detected_format.lower(),
                    "size_bytes": item.reference.size_bytes,
                    "sha256": item.reference.sha256,
                }
                for item in prepared
            ]
        )
        request_digest = canonical_sha256(
            {
                "request_id": request.request_id,
                "scope_version": request.scope_version,
                "scope_sha256": scope.scope_sha256,
                "scope_configuration_version": scope.configuration_version,
                "request_configuration_version": request.configuration_version,
                "processing_preference": request.processing_preference.value,
                "processing_policy_version": request.processing_policy_version,
                "offer_version": self._offer.version,
                "configuration_fingerprint": self._offer.configuration_fingerprint,
                "input_manifest_sha256": input_digest,
            }
        )
        return request, scope, tuple(prepared), preflight, input_digest, request_digest

    @staticmethod
    def _preflight(inputs: tuple[_PreparedInput, ...]) -> _Preflight:
        if not inputs or len(inputs) > _MAX_INPUT_FILES:
            raise DpcOfferViolationError("The bounded DPC offer accepts one to three CSV files.")
        total_bytes = sum(item.reference.size_bytes for item in inputs)
        if total_bytes < 1 or total_bytes > _MAX_INPUT_BYTES:
            raise DpcOfferViolationError("Input exceeds the bounded DPC offer's 2 MiB limit.")
        total_rows = 0
        findings: dict[str, DpcReviewReason] = {}
        seen_keys: dict[tuple[str, str], tuple[str, int]] = {}

        def add_finding(reason: DpcReviewReason, file_id: str, row_number: int) -> None:
            reference = hashlib.sha256(
                f"p196:{file_id}:{row_number}:{reason.value}".encode()
            ).hexdigest()
            findings[reference] = reason

        for item in inputs:
            reference = item.reference
            if reference.detected_format.lower() != "csv":
                add_finding(DpcReviewReason.INVALID_INPUT, reference.file_id, 0)
                continue
            try:
                with item.path.open("r", encoding="utf-8", newline="") as handle:
                    reader = csv.reader(handle, strict=True)
                    header = next(reader, None)
                    if (
                        header is None
                        or len(header) != len(set(header))
                        or frozenset(header) != _REQUIRED_HEADERS
                    ):
                        add_finding(DpcReviewReason.AMBIGUOUS_MAPPING, reference.file_id, 1)
                        for _row in reader:
                            total_rows += 1
                            if total_rows > _MAX_INPUT_RECORDS:
                                raise DpcOfferViolationError(
                                    "Input exceeds the bounded DPC offer's 20,000-row limit."
                                )
                        continue
                    positions = {name: header.index(name) for name in header}
                    rows_in_file = 0
                    for row_number, row in enumerate(reader, start=2):
                        rows_in_file += 1
                        total_rows += 1
                        if total_rows > _MAX_INPUT_RECORDS:
                            raise DpcOfferViolationError(
                                "Input exceeds the bounded DPC offer's 20,000-row limit."
                            )
                        if len(row) != len(header):
                            add_finding(
                                DpcReviewReason.INVALID_INPUT, reference.file_id, row_number
                            )
                            continue
                        if row[positions["currency"]] != "USD":
                            add_finding(
                                DpcReviewReason.UNSUPPORTED_CURRENCY,
                                reference.file_id,
                                row_number,
                            )
                        key = (
                            row[positions["customer_id"]],
                            row[positions["invoice_date"]],
                        )
                        previous = seen_keys.get(key)
                        if previous is not None:
                            add_finding(
                                DpcReviewReason.DUPLICATE_BUSINESS_KEY,
                                previous[0],
                                previous[1],
                            )
                            add_finding(
                                DpcReviewReason.DUPLICATE_BUSINESS_KEY,
                                reference.file_id,
                                row_number,
                            )
                        else:
                            seen_keys[key] = (reference.file_id, row_number)
                    if rows_in_file == 0:
                        add_finding(DpcReviewReason.INVALID_INPUT, reference.file_id, 1)
            except (csv.Error, UnicodeError):
                add_finding(DpcReviewReason.INVALID_INPUT, reference.file_id, 0)
        return _Preflight(
            input_file_count=len(inputs),
            input_bytes=total_bytes,
            input_record_count=total_rows,
            findings=tuple(
                sorted(
                    ((reason, exception_ref) for exception_ref, reason in findings.items()),
                    key=lambda item: item[1],
                )
            ),
        )

    def _new_execution(
        self,
        request: ServiceRequest,
        access: DpcOperatorAccess,
        *,
        idempotency_key: str,
        input_digest: str,
        request_digest: str,
        engine_job_id: str,
        retry_of_execution_id: str | None,
    ) -> DpcExecution:
        if (
            not isinstance(idempotency_key, str)
            or not 16 <= len(idempotency_key) <= 255
            or "\x00" in idempotency_key
        ):
            raise ValueError("idempotency_key must be 16 to 255 characters.")
        return DpcExecution(
            execution_id=new_id("dpc"),
            org_id=access.org_id,
            request_id=request.request_id,
            actor_ref=access.actor_ref,
            offer_version=self._offer.version,
            configuration_fingerprint=self._offer.configuration_fingerprint,
            input_manifest_sha256=input_digest,
            idempotency_key_hash=hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest(),
            request_sha256=request_digest,
            engine_job_id=engine_job_id,
            engine_execution_id=new_id("exec"),
            retry_of_execution_id=retry_of_execution_id,
        )

    def _run(
        self,
        execution: DpcExecution,
        access: DpcOperatorAccess,
        inputs: tuple[_PreparedInput, ...],
        preflight: _Preflight,
        *,
        retry_of: str | None = None,
    ) -> DpcExecution:
        with self._execution_lock:
            return self._run_serialized(
                execution,
                access,
                inputs,
                preflight,
                retry_of=retry_of,
            )

    def _run_serialized(
        self,
        execution: DpcExecution,
        access: DpcOperatorAccess,
        inputs: tuple[_PreparedInput, ...],
        preflight: _Preflight,
        *,
        retry_of: str | None = None,
    ) -> DpcExecution:
        try:
            processing = self._store.transition_dpc_execution(
                execution.org_id,
                execution.execution_id,
                DpcExecutionState.PROCESSING,
                expected_version=execution.version,
                actor_ref=access.actor_ref,
                correlation_id=new_id("cor"),
            )
        except OptimisticConcurrencyError:
            return self._store.get_dpc_execution(execution.org_id, execution.execution_id)
        try:
            result = run_data_processing_pipeline(
                tuple(item.path for item in inputs),
                self._offer.inputs,
                self._offer.pipeline_config,
                storage=self._storage,
                metadata_store=self._metadata_store,
                job_id=JobId(execution.engine_job_id),
                execution_id=ExecutionId(execution.engine_execution_id),
                retry_of_execution_id=ExecutionId(retry_of) if retry_of is not None else None,
            )
        except WorkoraError as exc:
            self._store.transition_dpc_execution(
                processing.org_id,
                processing.execution_id,
                DpcExecutionState.FAILED,
                expected_version=processing.version,
                actor_ref=access.actor_ref,
                correlation_id=new_id("cor"),
                failure_code=exc.code.value,
            )
            raise
        if result.job_record.status not in {
            JobStatus.COMPLETED,
            JobStatus.COMPLETED_WITH_WARNINGS,
        }:
            return self._store.transition_dpc_execution(
                processing.org_id,
                processing.execution_id,
                DpcExecutionState.FAILED,
                expected_version=processing.version,
                actor_ref=access.actor_ref,
                correlation_id=new_id("cor"),
                failure_code=f"ENGINE_{result.job_record.status.value}",
            )
        assessment = self._assess_quality(result, preflight, execution)
        findings = self._make_findings(execution, assessment.findings)
        return self._store.transition_dpc_execution(
            processing.org_id,
            processing.execution_id,
            assessment.target,
            expected_version=processing.version,
            actor_ref=access.actor_ref,
            correlation_id=new_id("cor"),
            qa_status=assessment.status,
            input_file_count=preflight.input_file_count,
            input_bytes=preflight.input_bytes,
            input_record_count=preflight.input_record_count,
            output_record_count=assessment.output_record_count,
            exception_count=assessment.exception_count,
            output_manifest_key=assessment.output_manifest_key,
            findings=findings,
        )

    def _assess_quality(
        self,
        result: PipelineExecutionResult,
        preflight: _Preflight,
        execution: DpcExecution,
    ) -> _QaAssessment:
        findings: dict[str, DpcReviewReason] = {}

        def add_finding(reason: DpcReviewReason, detail: str) -> None:
            reference = hashlib.sha256(
                f"p196:{execution.execution_id}:{reason.value}:{detail}".encode()
            ).hexdigest()
            findings[reference] = reason

        manifest_key = result.output_manifest_key
        manifest = result.manifest
        output_count = 0
        engine_exception_count = 0
        if manifest is None or manifest_key is None:
            add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "manifest-missing")
        else:
            expected_key = (
                f"outputs/{execution.engine_job_id}/{execution.engine_execution_id}/pipeline/"
                "pipeline_manifest.json"
            )
            if manifest_key != expected_key:
                add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "manifest-reference")
                manifest_key = None
            else:
                try:
                    manifest_path = self._storage.resolve_internal_path(manifest_key)
                    persisted_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    if persisted_manifest != manifest.to_dict():
                        add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "manifest-content")
                except (OSError, UnicodeError, json.JSONDecodeError, WorkoraError):
                    add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "manifest-unreadable")
            if set(manifest.source_file_hashes) != {
                item.sha256
                for item in self._store.list_input_file_references(
                    execution.org_id, execution.request_id
                )
            }:
                add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "input-hash-lineage")
            try:
                for count in manifest.exception_counts.values():
                    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                        raise ValueError
                    engine_exception_count += count
            except (TypeError, ValueError):
                add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "exception-count")
                engine_exception_count = 1

        csv_outputs = [
            artifact
            for artifact in result.job_record.output_artifacts
            if artifact.artifact_id == "consolidated_csv" and artifact.format.lower() == "csv"
        ]
        if len(csv_outputs) != 1:
            add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "primary-csv-count")
        else:
            artifact = csv_outputs[0]
            try:
                output_path = self._storage.resolve_internal_path(artifact.storage_key)
                digest, size_bytes = compute_sha256_file(output_path, max_bytes=_MAX_OUTPUT_BYTES)
                if digest != artifact.sha256 or size_bytes != artifact.size_bytes:
                    add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "primary-csv-hash")
                with output_path.open("r", encoding="utf-8", newline="") as handle:
                    reader = csv.reader(handle, strict=True)
                    header = next(reader, None)
                    if (
                        header is None
                        or len(header) != len(set(header))
                        or not _CANONICAL_HEADERS.issubset(header)
                    ):
                        add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "primary-csv-schema")
                    else:
                        for row in reader:
                            if len(row) != len(header):
                                add_finding(
                                    DpcReviewReason.OUTPUT_INTEGRITY, "primary-csv-row-shape"
                                )
                            output_count += 1
                if artifact.record_count is not None and artifact.record_count != output_count:
                    add_finding(DpcReviewReason.ROW_COUNT_MISMATCH, "artifact-record-count")
            except (OSError, UnicodeError, csv.Error, WorkoraError):
                add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "primary-csv-unreadable")

        if output_count != preflight.input_record_count:
            add_finding(DpcReviewReason.ROW_COUNT_MISMATCH, "input-output-count")
        if engine_exception_count:
            add_finding(DpcReviewReason.EXCEPTION_PRESENT, "engine-exceptions")
        if result.job_record.quality_status is QualityStatus.PASS_WITH_WARNINGS:
            add_finding(DpcReviewReason.QUALITY_WARNING, "engine-warning")
        elif result.job_record.quality_status is QualityStatus.REVIEW_REQUIRED:
            add_finding(DpcReviewReason.QUALITY_WARNING, "engine-review")
        elif result.job_record.quality_status is not QualityStatus.PASS:
            add_finding(DpcReviewReason.OUTPUT_INTEGRITY, "quality-status")
        if result.warnings or result.errors or (manifest is not None and manifest.warning_summary):
            add_finding(DpcReviewReason.QUALITY_WARNING, "pipeline-warning")

        ordered_findings = tuple(
            sorted(
                ((reason, exception_ref) for exception_ref, reason in findings.items()),
                key=lambda item: item[1],
            )
        )
        if any(reason is DpcReviewReason.OUTPUT_INTEGRITY for reason, _ in ordered_findings):
            status = DpcQaStatus.REJECTED
            target = DpcExecutionState.QA_REJECTED
        elif ordered_findings:
            status = DpcQaStatus.REVIEW_REQUIRED
            target = DpcExecutionState.HUMAN_REVIEW_REQUIRED
        else:
            status = DpcQaStatus.PASSED
            target = DpcExecutionState.COMPLETED
        return _QaAssessment(
            target=target,
            status=status,
            output_record_count=output_count,
            exception_count=engine_exception_count + len(ordered_findings),
            output_manifest_key=manifest_key,
            findings=ordered_findings,
        )

    @staticmethod
    def _make_findings(
        execution: DpcExecution,
        findings: tuple[tuple[DpcReviewReason, str], ...],
    ) -> tuple[DpcReviewFinding, ...]:
        return tuple(
            DpcReviewFinding(
                finding_id=new_id("fin"),
                org_id=execution.org_id,
                execution_id=execution.execution_id,
                reason=reason,
                exception_ref=exception_ref,
            )
            for reason, exception_ref in findings
        )

    def _verify_package(
        self,
        package_id: str,
        execution: DpcExecution,
        access: DpcOperatorAccess,
    ) -> None:
        package, artifacts = self._delivery.ensure_completed_delivery(package_id)
        if (
            package.package_id != package_id
            or package.job_id != execution.engine_job_id
            or package.execution_id != execution.engine_execution_id
            or package.tenant_id != access.tenant_context.tenant_id
            or not artifacts
            or any(item.tenant_id != access.tenant_context.tenant_id for item in artifacts)
        ):
            raise SecurityError(
                "Published DPC package ownership does not match the authorized execution.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )

    def _verify_completed_delivery(
        self,
        execution: DpcExecution,
        access: DpcOperatorAccess,
    ) -> None:
        if execution.delivery_id is None:
            raise InvalidStateTransitionError("Delivered execution has no delivery reference.")
        self._verify_package(execution.delivery_id, execution, access)
