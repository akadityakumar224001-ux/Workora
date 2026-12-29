"""Central Privacy Policy Engine (P1.2 remediations: ADV-003 & ADV-004).

Remediations:
- ADV-003: Organisation-level policies bound to `tenant_id` are ALWAYS enforced even when
  the caller omits `org_id`. Conflicting supplied `org_id` raises `SecurityError`.
- ADV-004: Corrupted JSON persistence files never crash startup; they are preserved untouched,
  `storage_healthy` becomes `False`, and `evaluate()` fails closed to `PRIVATE_NO_EXTERNAL_AI`.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import DataError, ErrorCode, SecurityError
from workora_engine.core.security import resolve_safe_path, validate_identifier
from workora_engine.privacy.audit import PrivacyAuditLog
from workora_engine.privacy.models import (
    DATA_CLASSIFICATION_RANK,
    AiTaskPurpose,
    DataClassification,
    EffectivePrivacyPolicy,
    PrivacyPolicyLevel,
    PrivacyPolicyScope,
    ProcessingMode,
)


def _policy_from_dict(raw: dict[str, Any]) -> PrivacyPolicyScope:
    return PrivacyPolicyScope(
        policy_id=str(raw["policy_id"]),
        level=PrivacyPolicyLevel(str(raw["level"])),
        scope_ref=str(raw["scope_ref"]),
        tenant_id=str(raw["tenant_id"]),
        policy_version=int(raw["policy_version"]),
        processing_mode=ProcessingMode(str(raw["processing_mode"])),
        allowed_providers=frozenset(str(p) for p in raw.get("allowed_providers", ())),
        allowed_data_categories=frozenset(str(c) for c in raw.get("allowed_data_categories", ())),
        allowed_purposes=frozenset(AiTaskPurpose(str(p)) for p in raw.get("allowed_purposes", ())),
        max_classification_for_ai=DataClassification(str(raw["max_classification_for_ai"])),
        allow_sample_values=bool(raw.get("allow_sample_values", False)),
        allow_cloud_ocr=bool(raw.get("allow_cloud_ocr", False)),
        created_by=str(raw.get("created_by", "system")),
        created_at=datetime.fromisoformat(str(raw["created_at"])),
        reason=str(raw.get("reason", "")),
    )


def _fail_closed_policy(
    *,
    tenant_id: str,
    org_id: str | None,
    service_code: str,
    job_id: str | None,
    ref: str,
) -> EffectivePrivacyPolicy:
    return EffectivePrivacyPolicy(
        tenant_id=tenant_id,
        org_id=org_id,
        service_code=service_code,
        job_id=job_id,
        processing_mode=ProcessingMode.PRIVATE_NO_EXTERNAL_AI,
        allowed_providers=frozenset(),
        allowed_data_categories=frozenset(),
        allowed_purposes=frozenset(),
        max_classification_for_ai=DataClassification.PUBLIC,
        allow_sample_values=False,
        allow_cloud_ocr=False,
        source_policy_refs=(ref,),
    )


def resolve_effective_policy(
    *,
    tenant_id: str,
    service_code: str,
    policies: Sequence[PrivacyPolicyScope],
    org_id: str | None = None,
    job_id: str | None = None,
    requested_job_mode: ProcessingMode | None = None,
) -> EffectivePrivacyPolicy:
    """Resolve the most restrictive effective privacy policy across all applicable levels."""
    if not policies:
        return _fail_closed_policy(
            tenant_id=tenant_id,
            org_id=org_id,
            service_code=service_code,
            job_id=job_id,
            ref="NO_POLICY_DEFAULT_PRIVATE",
        )

    for pol in policies:
        if pol.tenant_id != tenant_id:
            raise SecurityError(
                "Cross-tenant privacy policy supplied to resolver.",
                code=ErrorCode.ACCESS_VIOLATION,
            )

    mode = ProcessingMode.AI_ASSISTED_OPT_IN
    for pol in policies:
        if pol.processing_mode is ProcessingMode.PRIVATE_NO_EXTERNAL_AI:
            mode = ProcessingMode.PRIVATE_NO_EXTERNAL_AI
    if requested_job_mode is ProcessingMode.PRIVATE_NO_EXTERNAL_AI:
        mode = ProcessingMode.PRIVATE_NO_EXTERNAL_AI

    providers = set(policies[0].allowed_providers)
    categories = set(policies[0].allowed_data_categories)
    purposes = set(policies[0].allowed_purposes)
    max_class = policies[0].max_classification_for_ai
    allow_samples = policies[0].allow_sample_values
    allow_cloud_ocr = policies[0].allow_cloud_ocr

    for pol in policies[1:]:
        providers &= pol.allowed_providers
        categories &= pol.allowed_data_categories
        purposes &= pol.allowed_purposes
        if DATA_CLASSIFICATION_RANK[pol.max_classification_for_ai] < DATA_CLASSIFICATION_RANK[
            max_class
        ]:
            max_class = pol.max_classification_for_ai
        allow_samples = allow_samples and pol.allow_sample_values
        allow_cloud_ocr = allow_cloud_ocr and pol.allow_cloud_ocr

    if mode is ProcessingMode.PRIVATE_NO_EXTERNAL_AI:
        providers = set()
        purposes = set()
        allow_samples = False
        allow_cloud_ocr = False

    refs = tuple(f"{p.level.value}:{p.policy_id}@v{p.policy_version}" for p in policies)
    return EffectivePrivacyPolicy(
        tenant_id=tenant_id,
        org_id=org_id,
        service_code=service_code,
        job_id=job_id,
        processing_mode=mode,
        allowed_providers=frozenset(providers),
        allowed_data_categories=frozenset(categories),
        allowed_purposes=frozenset(purposes),
        max_classification_for_ai=max_class,
        allow_sample_values=allow_samples,
        allow_cloud_ocr=allow_cloud_ocr,
        source_policy_refs=refs,
    )


class PrivacyPolicyEngine:
    """Thread-safe persistent central policy registry & fail-closed evaluator."""

    def __init__(
        self,
        *,
        persist_dir: Path | None = None,
        audit_log: PrivacyAuditLog | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._policies: dict[tuple[str, int], PrivacyPolicyScope] = {}
        self._tenant_org_bindings: dict[str, str] = {}
        self._audit = audit_log
        self._base_dir: Path | None = None
        self._storage_healthy: bool = True
        self._corrupted_files: list[str] = []
        if persist_dir is not None:
            if persist_dir.exists() and persist_dir.is_symlink():
                raise SecurityError(
                    "Policy persist_dir must not be a symlink.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
            base = persist_dir / "registry" / "privacy_policies"
            base.mkdir(parents=True, exist_ok=True)
            os.chmod(base, 0o700)
            self._base_dir = base.resolve()
            self._hydrate()

    @property
    def storage_healthy(self) -> bool:
        return self._storage_healthy

    @property
    def corrupted_files(self) -> tuple[str, ...]:
        return tuple(self._corrupted_files)

    def register_tenant_organisation(self, tenant_id: str, org_id: str) -> None:
        """Bind a tenant to its trusted organisation identifier (ADV-003)."""
        with self._lock:
            existing = self._tenant_org_bindings.get(tenant_id)
            if existing is not None and existing != org_id:
                raise SecurityError(
                    f"Conflicting organisation binding for tenant '{tenant_id}'.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            self._tenant_org_bindings[tenant_id] = org_id

    def _hydrate(self) -> None:
        if self._base_dir is None:
            return
        for jf in sorted(self._base_dir.glob("*.json")):
            if jf.is_symlink() or not jf.is_file():
                self._storage_healthy = False
                self._corrupted_files.append(jf.name)
                continue
            try:
                raw = json.loads(jf.read_text(encoding="utf-8"))
                pol = _policy_from_dict(raw)
                self._policies[(pol.policy_id, pol.policy_version)] = pol
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                KeyError,
                ValueError,
                TypeError,
            ):
                # Preserve corrupted file untouched & fail closed (ADV-004).
                self._storage_healthy = False
                self._corrupted_files.append(jf.name)

    def _write_atomic(self, pol: PrivacyPolicyScope) -> None:
        if self._base_dir is None:
            return
        validate_identifier(pol.policy_id, label="policy_id")
        target = resolve_safe_path(self._base_dir, f"{pol.policy_id}_v{pol.policy_version}.json")
        payload = json.dumps(pol.to_dict(), indent=2, sort_keys=True).encode("utf-8")
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=target.parent, prefix=".ppol_", delete=False
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def save_policy(self, policy: PrivacyPolicyScope) -> PrivacyPolicyScope:
        """Persist an immutable versioned policy scope (never silently overwrites)."""
        with self._lock:
            key = (policy.policy_id, policy.policy_version)
            existing = self._policies.get(key)
            if existing is not None:
                if existing.tenant_id != policy.tenant_id:
                    raise SecurityError(
                        "Cross-tenant privacy policy overwrite rejected.",
                        code=ErrorCode.ACCESS_VIOLATION,
                    )
                raise DataError(
                    f"Privacy policy '{policy.policy_id}' v{policy.policy_version} is immutable.",
                    code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                )
            self._write_atomic(policy)
            self._policies[key] = policy
            if self._audit is not None:
                self._audit.record(
                    event_type="POLICY_SAVED",
                    tenant_id=policy.tenant_id,
                    service_code=(
                        policy.scope_ref
                        if policy.level is PrivacyPolicyLevel.SERVICE
                        else "*"
                    ),
                    actor_ref=policy.created_by,
                    decision="INFO",
                    reason_code=f"POLICY_{policy.level.value}_{policy.processing_mode.value}",
                )
            return policy

    def evaluate(
        self,
        *,
        tenant_id: str,
        service_code: str,
        org_id: str | None = None,
        job_id: str | None = None,
        requested_job_mode: ProcessingMode | None = None,
    ) -> EffectivePrivacyPolicy:
        """Collect all applicable latest-version policies and resolve most restrictive wins.

        ADV-003: Never skips ORGANISATION policies bound to `tenant_id` even when `org_id`
        is omitted; rejects conflicting supplied `org_id`.
        ADV-004: Fails closed to `PRIVATE_NO_EXTERNAL_AI` if disk storage is corrupted.
        """
        try:
            with self._lock:
                if not self._storage_healthy:
                    return _fail_closed_policy(
                        tenant_id=tenant_id,
                        org_id=org_id,
                        service_code=service_code,
                        job_id=job_id,
                        ref="CORRUPT_STORAGE_FAIL_CLOSED",
                    )

                bound_org = self._tenant_org_bindings.get(tenant_id)
                if bound_org is not None and org_id is not None and org_id != bound_org:
                    raise SecurityError(
                        "Supplied organisation ID conflicts with trusted tenant binding.",
                        code=ErrorCode.ACCESS_VIOLATION,
                    )
                effective_org = bound_org or org_id

                latest_by_id: dict[str, PrivacyPolicyScope] = {}
                for pol in self._policies.values():
                    if pol.tenant_id != tenant_id:
                        continue
                    # Include ALL ORGANISATION policies owned by tenant_id even if org_id omitted!
                    applies = (
                        pol.level is PrivacyPolicyLevel.ORGANISATION
                        or (pol.level is PrivacyPolicyLevel.CUSTOMER and pol.scope_ref == tenant_id)
                        or (
                            pol.level is PrivacyPolicyLevel.SERVICE
                            and pol.scope_ref == service_code
                        )
                        or (
                            pol.level is PrivacyPolicyLevel.JOB
                            and job_id
                            and pol.scope_ref == job_id
                        )
                    )
                    if not applies:
                        continue
                    prev = latest_by_id.get(pol.policy_id)
                    if prev is None or pol.policy_version > prev.policy_version:
                        latest_by_id[pol.policy_id] = pol
                return resolve_effective_policy(
                    tenant_id=tenant_id,
                    service_code=service_code,
                    org_id=effective_org,
                    job_id=job_id,
                    policies=tuple(latest_by_id.values()),
                    requested_job_mode=requested_job_mode,
                )
        except SecurityError:
            raise
        except Exception:  # noqa: BLE001
            return _fail_closed_policy(
                tenant_id=tenant_id,
                org_id=org_id,
                service_code=service_code,
                job_id=job_id,
                ref="FAIL_CLOSED",
            )
