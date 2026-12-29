"""Central single-egress AI Data Gateway boundary (P1.2 ADV-002 & ADV-007).

Remediations:
- ADV-002: Rejects duplicate provider registration by default; validates safe provider IDs;
  explicit `replace_provider()` requires actor & reason and logs an audit event.
- ADV-007: Enforces bounded abandoned-worker bulkhead (`max_abandoned_workers`); late results
  from timed-out calls are strictly discarded; opens circuit when bulkhead is saturated.
  Note: Python daemon threads cannot be forcibly terminated in-process; subprocess isolation
  is recommended if hard termination of untrusted code is ever required.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Mapping
from typing import Any, Final

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.security import validate_identifier
from workora_engine.privacy.audit import PrivacyAuditLog
from workora_engine.privacy.consent import ConsentStore
from workora_engine.privacy.models import (
    DATA_CLASSIFICATION_RANK,
    AiGatewayRequest,
    AiGatewayResponse,
    ProcessingMode,
)
from workora_engine.privacy.policy import PrivacyPolicyEngine
from workora_engine.privacy.redaction import scrub_free_text_mapping

GatewayProviderCallable = Callable[[Mapping[str, Any]], tuple[Any, str | None]]
_DEFAULT_MAX_PAYLOAD_BYTES: Final[int] = 256 * 1024  # 256 KiB
_DEFAULT_MAX_ABANDONED_WORKERS: Final[int] = 4


def run_with_daemon_timeout(
    fn: Callable[[], Any],
    *,
    timeout_seconds: float,
    on_start: Callable[[], None] | None = None,
    on_finish: Callable[[], None] | None = None,
) -> tuple[bool, Any, Exception | None]:
    """Run `fn` in a daemon thread so a hung call NEVER blocks caller shutdown."""
    done = threading.Event()
    result_box: dict[str, Any] = {"value": None, "error": None}

    def _target() -> None:
        if on_start is not None:
            on_start()
        try:
            result_box["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            result_box["error"] = exc
        finally:
            result_box["value"] = None if done.is_set() else result_box["value"]
            if on_finish is not None:
                on_finish()
            done.set()

    worker = threading.Thread(target=_target, daemon=True, name="workora-ai-gateway-worker")
    worker.start()
    finished = done.wait(timeout=timeout_seconds)
    if not finished:
        # Mark timed out so worker drops late result reference on exit.
        done.set()
        return False, None, TimeoutError(f"Operation exceeded {timeout_seconds}s timeout.")
    return True, result_box["value"], result_box["error"]


class AiDataGateway:
    """Central enforcement boundary mediating every future external AI request."""

    def __init__(
        self,
        *,
        policy_engine: PrivacyPolicyEngine,
        consent_store: ConsentStore,
        audit_log: PrivacyAuditLog | None = None,
        max_payload_bytes: int = _DEFAULT_MAX_PAYLOAD_BYTES,
        max_abandoned_workers: int = _DEFAULT_MAX_ABANDONED_WORKERS,
    ) -> None:
        self._policy_engine = policy_engine
        self._consent_store = consent_store
        self._audit = audit_log or PrivacyAuditLog()
        self._max_payload_bytes = max_payload_bytes
        self._max_abandoned_workers = max(1, max_abandoned_workers)
        self._lock = threading.RLock()
        self._active_workers = 0
        self._abandoned_workers = 0
        self._registered_providers: dict[str, GatewayProviderCallable] = {}

    @property
    def audit_log(self) -> PrivacyAuditLog:
        return self._audit

    @property
    def active_worker_count(self) -> int:
        with self._lock:
            return self._active_workers

    @property
    def abandoned_worker_count(self) -> int:
        with self._lock:
            return self._abandoned_workers

    def register_provider(
        self,
        provider_id: str,
        handler: GatewayProviderCallable,
        *,
        authorised_by: str = "system_bootstrap",
    ) -> None:
        """Register an approved provider handler; rejects duplicates (ADV-002)."""
        validate_identifier(provider_id, label="provider_id")
        if not authorised_by.strip():
            raise ProcessingError(
                "authorised_by must be non-empty for provider registration.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not callable(handler):
            raise ProcessingError(
                "Provider handler must be callable.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        with self._lock:
            if provider_id in self._registered_providers:
                raise SecurityError(
                    f"Provider '{provider_id}' is already registered; silent overwrite denied.",
                    code=ErrorCode.UNSAFE_CONFIGURATION,
                )
            self._registered_providers[provider_id] = handler
            self._audit.record(
                event_type="PROVIDER_REGISTERED",
                tenant_id="*",
                service_code="*",
                actor_ref=authorised_by,
                decision="INFO",
                reason_code="PROVIDER_REGISTERED",
                provider_id=provider_id,
            )

    def replace_provider(
        self,
        provider_id: str,
        handler: GatewayProviderCallable,
        *,
        authorised_by: str,
        reason: str,
    ) -> None:
        """Explicit audited administrative replacement of an existing provider (ADV-002)."""
        validate_identifier(provider_id, label="provider_id")
        if not authorised_by.strip() or not reason.strip():
            raise ProcessingError(
                "authorised_by and reason are required to replace a provider.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        if not callable(handler):
            raise ProcessingError(
                "Provider handler must be callable.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        with self._lock:
            if provider_id not in self._registered_providers:
                raise ProcessingError(
                    f"Provider '{provider_id}' is not registered; use register_provider().",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
            self._registered_providers[provider_id] = handler
            self._audit.record(
                event_type="PROVIDER_REPLACED",
                tenant_id="*",
                service_code="*",
                actor_ref=authorised_by,
                decision="INFO",
                reason_code="PROVIDER_REPLACED",
                provider_id=provider_id,
            )

    def _deny(
        self,
        req: AiGatewayRequest,
        reason_code: str,
        *,
        policy_fp: str | None = None,
        consent_ref: str | None = None,
        redaction_summary: Any = None,
    ) -> AiGatewayResponse:
        ev = self._audit.record(
            event_type="AI_TRANSFER_DENIED",
            tenant_id=req.tenant_id,
            service_code=req.service_code,
            job_id=req.job_id,
            correlation_id=req.correlation_id,
            actor_ref="ai_gateway",
            decision="DENY",
            reason_code=reason_code,
            provider_id=req.provider_id,
            task_purpose=req.task_purpose.value,
            policy_fingerprint=policy_fp,
            consent_id=consent_ref,
        )
        return AiGatewayResponse(
            allowed=False,
            status="DENIED",
            reason_code=reason_code,
            provider_id=req.provider_id,
            model_version=None,
            response_payload=None,
            redaction_summary=redaction_summary,
            audit_id=ev.audit_id,
        )

    def submit(self, req: AiGatewayRequest) -> AiGatewayResponse:
        """Evaluate audit health, policy, live consent, allowlist & PII before invocation."""
        # P14-001: Fail closed if mandatory privacy audit storage is corrupted/unhealthy.
        if not self._audit.storage_healthy:
            return AiGatewayResponse(
                allowed=False,
                status="DENIED",
                reason_code="AUDIT_STORAGE_UNAVAILABLE",
                provider_id=req.provider_id,
                model_version=None,
                response_payload=None,
                redaction_summary=None,
                audit_id="",
                warnings=("Audit storage is unhealthy; external AI execution denied.",),
            )
        try:
            eff_policy = self._policy_engine.evaluate(
                tenant_id=req.tenant_id,
                service_code=req.service_code,
                org_id=req.org_id,
                job_id=req.job_id,
                requested_job_mode=req.requested_mode,
            )
        except Exception:  # noqa: BLE001
            return self._deny(req, "POLICY_EVALUATION_ERROR")

        policy_fp = eff_policy.fingerprint()
        if eff_policy.processing_mode is ProcessingMode.PRIVATE_NO_EXTERNAL_AI:
            return self._deny(req, "PRIVATE_MODE_ACTIVE", policy_fp=policy_fp)
        if req.provider_id not in eff_policy.allowed_providers:
            return self._deny(req, "PROVIDER_NOT_ALLOWLISTED", policy_fp=policy_fp)
        if req.task_purpose not in eff_policy.allowed_purposes:
            return self._deny(req, "PURPOSE_NOT_PERMITTED", policy_fp=policy_fp)
        if not req.data_categories.issubset(eff_policy.allowed_data_categories):
            return self._deny(req, "DATA_CATEGORY_NOT_PERMITTED", policy_fp=policy_fp)
        if (
            DATA_CLASSIFICATION_RANK[req.classification]
            > DATA_CLASSIFICATION_RANK[eff_policy.max_classification_for_ai]
        ):
            return self._deny(req, "DATA_CLASSIFICATION_RESTRICTED", policy_fp=policy_fp)
        if req.includes_sample_values and not eff_policy.allow_sample_values:
            return self._deny(req, "SAMPLE_VALUES_NOT_PERMITTED", policy_fp=policy_fp)

        # Live consent check immediately before invocation (ADV-005).
        try:
            consent, consent_code = self._consent_store.check_active_consent(
                tenant_id=req.tenant_id,
                service_code=req.service_code,
                task_purpose=req.task_purpose,
                provider_id=req.provider_id,
                data_categories=req.data_categories,
                classification=req.classification,
                requires_sample_values=req.includes_sample_values,
            )
        except Exception:  # noqa: BLE001
            return self._deny(req, "CONSENT_STORE_ERROR", policy_fp=policy_fp)

        if consent is None:
            return self._deny(req, consent_code, policy_fp=policy_fp)
        consent_ref = f"{consent.consent_id}@v{consent.consent_version}"

        scrubbed_text, redaction_summary = scrub_free_text_mapping(req.free_text_fields)
        outbound: dict[str, Any] = dict(req.payload_data)
        if scrubbed_text:
            outbound["free_text_fields"] = scrubbed_text
        serialized = json.dumps(outbound, sort_keys=True, default=str).encode("utf-8")
        if len(serialized) > self._max_payload_bytes:
            return self._deny(
                req,
                "PAYLOAD_SIZE_EXCEEDED",
                policy_fp=policy_fp,
                consent_ref=consent_ref,
                redaction_summary=redaction_summary,
            )
        payload_sha = hashlib.sha256(serialized).hexdigest()

        # Atomically reserve a worker slot BEFORE spawning (P1.3 burst bulkhead).
        with self._lock:
            handler = self._registered_providers.get(req.provider_id)
            if handler is None:
                return self._deny(
                    req, "PROVIDER_UNREGISTERED", policy_fp=policy_fp, consent_ref=consent_ref
                )
            if self._active_workers >= self._max_abandoned_workers:
                ev = self._audit.record(
                    event_type="AI_TRANSFER_CIRCUIT_OPEN",
                    tenant_id=req.tenant_id,
                    service_code=req.service_code,
                    job_id=req.job_id,
                    correlation_id=req.correlation_id,
                    actor_ref="ai_gateway",
                    decision="DENY",
                    reason_code="PROVIDER_CIRCUIT_OPEN",
                    provider_id=req.provider_id,
                    task_purpose=req.task_purpose.value,
                    policy_fingerprint=policy_fp,
                    consent_id=consent_ref,
                )
                return AiGatewayResponse(
                    allowed=True,
                    status="UNAVAILABLE_FALLBACK",
                    reason_code="PROVIDER_CIRCUIT_OPEN",
                    provider_id=req.provider_id,
                    model_version=None,
                    response_payload=None,
                    redaction_summary=redaction_summary,
                    audit_id=ev.audit_id,
                    warnings=("Worker bulkhead saturated; deterministic fallback used.",),
                )
            self._active_workers += 1

        state = {"timed_out": False, "worker_finished": False}

        def _dec_worker() -> None:
            with self._lock:
                state["worker_finished"] = True
                self._active_workers = max(0, self._active_workers - 1)
                if state["timed_out"]:
                    self._abandoned_workers = max(0, self._abandoned_workers - 1)

        finished, raw_out, err = run_with_daemon_timeout(
            lambda: handler(outbound),
            timeout_seconds=req.timeout_seconds,
            on_finish=_dec_worker,
        )
        if not finished:
            with self._lock:
                if not state["worker_finished"]:
                    state["timed_out"] = True
                    self._abandoned_workers += 1
        if not finished or err is not None:
            reason = "PROVIDER_TIMEOUT" if not finished else "PROVIDER_UNAVAILABLE"
            ev = self._audit.record(
                event_type="AI_TRANSFER_FAILED",
                tenant_id=req.tenant_id,
                service_code=req.service_code,
                job_id=req.job_id,
                correlation_id=req.correlation_id,
                actor_ref="ai_gateway",
                decision="DENY",
                reason_code=reason,
                provider_id=req.provider_id,
                task_purpose=req.task_purpose.value,
                policy_fingerprint=policy_fp,
                consent_id=consent_ref,
                payload_sha256=payload_sha,
                byte_count=len(serialized),
            )
            return AiGatewayResponse(
                allowed=True,
                status="UNAVAILABLE_FALLBACK",
                reason_code=reason,
                provider_id=req.provider_id,
                model_version=None,
                response_payload=None,
                redaction_summary=redaction_summary,
                audit_id=ev.audit_id,
                warnings=(f"Gateway provider failed ({reason}); deterministic fallback required.",),
            )

        if not isinstance(raw_out, tuple) or len(raw_out) != 2:
            ev = self._audit.record(
                event_type="AI_TRANSFER_INVALID_RESPONSE",
                tenant_id=req.tenant_id,
                service_code=req.service_code,
                job_id=req.job_id,
                correlation_id=req.correlation_id,
                actor_ref="ai_gateway",
                decision="DENY",
                reason_code="INVALID_PROVIDER_ENVELOPE",
                provider_id=req.provider_id,
                task_purpose=req.task_purpose.value,
                policy_fingerprint=policy_fp,
                consent_id=consent_ref,
                payload_sha256=payload_sha,
                byte_count=len(serialized),
            )
            return AiGatewayResponse(
                allowed=True,
                status="INVALID_RESPONSE_FALLBACK",
                reason_code="INVALID_PROVIDER_ENVELOPE",
                provider_id=req.provider_id,
                model_version=None,
                response_payload=None,
                redaction_summary=redaction_summary,
                audit_id=ev.audit_id,
            )

        body, model_version = raw_out
        ev = self._audit.record(
            event_type="AI_TRANSFER_ALLOWED",
            tenant_id=req.tenant_id,
            service_code=req.service_code,
            job_id=req.job_id,
            correlation_id=req.correlation_id,
            actor_ref="ai_gateway",
            decision="ALLOW",
            reason_code="POLICY_AND_CONSENT_VALID",
            provider_id=req.provider_id,
            task_purpose=req.task_purpose.value,
            policy_fingerprint=policy_fp,
            consent_id=consent_ref,
            payload_sha256=payload_sha,
            byte_count=len(serialized),
        )
        warnings = (
            ("Uncertain PII patterns detected during free-text scrubbing; review recommended.",)
            if redaction_summary.review_required
            else ()
        )
        return AiGatewayResponse(
            allowed=True,
            status="ALLOWED",
            reason_code="POLICY_AND_CONSENT_VALID",
            provider_id=req.provider_id,
            model_version=model_version,
            response_payload=body,
            redaction_summary=redaction_summary,
            audit_id=ev.audit_id,
            warnings=warnings,
        )
