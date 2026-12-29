"""DEX-10 operational reliability, diagnostics, metrics, log safety & shutdown bridge.

Reuses existing shared-engine E10 infrastructure directly:
- `core.logging.redact_sensitive_data`
- `operations.diagnostics.diagnose_error` & `run_health_diagnostics`
- `operations.recovery.ShutdownCoordinator`
- `operations.backup.{create_metadata_backup, verify_backup, restore_metadata_backup}`
- `delivery.registry.ArtifactRegistry`

Zero external monitoring deps (no Prometheus/Grafana/OpenTelemetry/Redis/Kubernetes).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from workora_engine.core.security import safe_rmtree_under_root
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    SecurityError,
)
from workora_engine.core.logging import redact_sensitive_data
from workora_engine.core.models import utc_now
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.operations.models import FailureDiagnosis
from workora_engine.operations.diagnostics import diagnose_error
from workora_engine.operations.recovery import ShutdownCoordinator
from workora_engine.services.document_extraction.dex8_models import (
    BatchStatus,
    Dex8BatchRecord,
    DocumentExecStatus,
)
from workora_engine.services.document_extraction.dex8_orchestrator import Dex8BatchOrchestrator
from workora_engine.storage.tenant import (
    TENANT_NAMESPACE_ROOT,
    TenantExecutionContext,
    is_key_owned_by_tenant,
    require_verified_tenant_context,
)
from workora_engine.storage.tenant_local import TenantScopedStorageBackend

_LOG_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]+")
_STAGE_PREFIXES: Final[tuple[str, ...]] = (".dex9_stage_", ".docstage_", ".tmp_")


def _require_tenant_owned_storage(
    storage: object,
    *,
    context: TenantExecutionContext,
    registry: ArtifactRegistry | None = None,
) -> tuple[TenantScopedStorageBackend, TenantExecutionContext]:
    """Fail closed unless `storage` is a verified `TenantScopedStorageBackend` matching context."""
    ctx = require_verified_tenant_context(context)
    if not isinstance(storage, TenantScopedStorageBackend):
        raise SecurityError(
            "DEX-10 requires a TenantScopedStorageBackend; generic storage rejected.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    st_ctx = require_verified_tenant_context(storage.context)
    if st_ctx.tenant_id != ctx.tenant_id:
        raise SecurityError(
            "Storage backend tenant does not match verified execution context.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    if st_ctx.org_id is not None and ctx.org_id is not None and st_ctx.org_id != ctx.org_id:
        raise SecurityError(
            "Storage backend organisation does not match verified execution context.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )
    if registry is not None:
        reg_ctx = require_verified_tenant_context(registry.context)
        if reg_ctx.tenant_id != ctx.tenant_id:
            raise SecurityError(
                "ArtifactRegistry tenant does not match verified execution context.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        if reg_ctx.org_id is not None and ctx.org_id is not None and reg_ctx.org_id != ctx.org_id:
            raise SecurityError(
                "ArtifactRegistry organisation does not match verified execution context.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
    return storage, ctx


def sanitize_log_text(value: str, *, max_len: int = 200) -> str:
    """Neutralise CRLF/control-char log injection and redact secrets from untrusted text."""
    stripped = _LOG_CTRL_RE.sub(" ", value).strip()
    redacted = str(redact_sensitive_data(stripped))
    if len(redacted) > max_len:
        return redacted[:max_len] + "...[TRUNCATED]"
    return redacted


@dataclass(frozen=True, slots=True)
class DexFailureClassification:
    """Enriched DEX error diagnosis built on shared E10 `diagnose_error`."""

    error_code: str
    category: str
    failure_class: str
    severity: str
    retryable: bool
    customer_safe_message: str
    internal_diagnostic: str
    recommended_action: str


def classify_dex_failure(exc: BaseException) -> DexFailureClassification:
    """Classify an exception cleanly using shared E10 diagnosis (no stack trace to customer)."""
    diag: FailureDiagnosis = diagnose_error(exc)
    if diag.failure_class.value == "INTEGRITY":
        sev = "CRITICAL"
    elif diag.failure_class.value == "RESOURCE":
        sev = "HIGH"
    elif diag.failure_class.value == "TRANSIENT":
        sev = "MEDIUM"
    else:
        sev = "HIGH"
    return DexFailureClassification(
        error_code=diag.error_code,
        category=diag.category,
        failure_class=diag.failure_class.value,
        severity=sev,
        retryable=diag.retryable,
        customer_safe_message=diag.customer_message,
        internal_diagnostic=sanitize_log_text(type(exc).__name__),
        recommended_action=diag.recovery_recommendation,
    )


@dataclass(frozen=True, slots=True)
class OrphanCleanupResult:
    dry_run: bool
    found_paths: tuple[str, ...]
    deleted_count: int
    reclaimed_bytes: int


def scan_and_clean_orphan_staging(
    storage: TenantScopedStorageBackend,
    *,
    context: TenantExecutionContext,
    dry_run: bool = True,
) -> OrphanCleanupResult:
    """Detect (and optionally remove) orphaned staging dirs strictly inside tenant storage."""
    tenant_storage, _ctx = _require_tenant_owned_storage(storage, context=context)
    found: list[Path] = []
    root = tenant_storage.tenant_root_dir
    for entry in sorted(root.iterdir()):
        if entry.is_symlink():
            continue
        if entry.is_dir() and any(entry.name.startswith(p) for p in _STAGE_PREFIXES):
            found.append(entry)

    reclaimed = 0
    deleted = 0
    rel_names: list[str] = []
    for path in found:
        rel_names.append(path.name)
        sz = sum(f.stat().st_size for f in path.rglob("*") if f.is_file() and not f.is_symlink())
        if not dry_run:
            _cnt, del_errs = safe_rmtree_under_root(root, path)
            if del_errs == 0:
                deleted += 1
                reclaimed += sz
    return OrphanCleanupResult(
        dry_run=dry_run,
        found_paths=tuple(rel_names),
        deleted_count=deleted,
        reclaimed_bytes=reclaimed,
    )


@dataclass(frozen=True, slots=True)
class DexArtifactIntegrityFinding:
    artifact_id: str
    artifact_name: str
    status: str  # "OK", "MISSING", "CHECKSUM_MISMATCH"
    detail: str


@dataclass(frozen=True, slots=True)
class DexOperationalDiagnosticReport:
    """Safe, non-sensitive operator diagnostic snapshot for a DEX-8 batch & DEX-9 package."""

    batch_id: str
    job_id: str
    execution_id: str
    batch_status: str
    total_documents: int
    completed_documents: int
    warning_documents: int
    review_required_documents: int
    failed_documents: int
    rejected_documents: int
    cancelled_documents: int
    retry_total: int
    completed_stages: tuple[str, ...]
    failed_documents_summary: tuple[dict[str, str], ...]
    checkpoint_findings: tuple[dict[str, str], ...]
    orphan_staging_dirs: tuple[str, ...]
    package_id: str | None
    package_integrity_passed: bool | None
    artifact_findings: tuple[DexArtifactIntegrityFinding, ...]
    why_stopped: str
    recovery_possible: bool
    recommended_actions: tuple[str, ...]
    generated_at: str = field(default_factory=lambda: utc_now().isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "job_id": self.job_id,
            "execution_id": self.execution_id,
            "batch_status": self.batch_status,
            "total_documents": self.total_documents,
            "completed_documents": self.completed_documents,
            "warning_documents": self.warning_documents,
            "review_required_documents": self.review_required_documents,
            "failed_documents": self.failed_documents,
            "rejected_documents": self.rejected_documents,
            "cancelled_documents": self.cancelled_documents,
            "retry_total": self.retry_total,
            "completed_stages": list(self.completed_stages),
            "failed_documents_summary": list(self.failed_documents_summary),
            "checkpoint_findings": list(self.checkpoint_findings),
            "orphan_staging_dirs": list(self.orphan_staging_dirs),
            "package_id": self.package_id,
            "package_integrity_passed": self.package_integrity_passed,
            "artifact_findings": [
                {
                    "artifact_id": f.artifact_id,
                    "artifact_name": f.artifact_name,
                    "status": f.status,
                    "detail": f.detail,
                }
                for f in self.artifact_findings
            ],
            "why_stopped": self.why_stopped,
            "recovery_possible": self.recovery_possible,
            "recommended_actions": list(self.recommended_actions),
            "generated_at": self.generated_at,
        }


def inspect_dex_batch_diagnostics(
    batch: Dex8BatchRecord,
    *,
    storage: TenantScopedStorageBackend,
    context: TenantExecutionContext,
    registry: ArtifactRegistry | None = None,
    package_id: str | None = None,
) -> DexOperationalDiagnosticReport:
    """Inspect batch state, live checkpoints, orphans & artifacts strictly within tenant scope."""
    tenant_storage, ctx = _require_tenant_owned_storage(
        storage, context=context, registry=registry
    )
    iso_storage = tenant_storage.as_isolated_backend()
    completed_stages: set[str] = set()
    failed_docs: list[dict[str, str]] = []
    cp_findings: list[dict[str, str]] = []
    retry_total = 0

    for d in batch.documents:
        retry_total += d.retry_count
        for sr in d.stage_records:
            if sr.status == "COMPLETED":
                completed_stages.add(sr.stage.value)
        if d.processing_status in {DocumentExecStatus.FAILED, DocumentExecStatus.REJECTED}:
            failed_docs.append(
                {
                    "document_id": d.document_id,
                    "status": d.processing_status.value,
                    "stage": d.current_stage.value,
                    "error_code": d.last_error_code or "UNKNOWN",
                    "error_category": d.last_error_category or "UNKNOWN",
                    "retries": str(d.retry_count),
                }
            )

    # Live-verify DEX-8 checkpoint envelopes strictly inside tenant tmp/<job>/<exec>/dex8cp_*
    cp_root = tenant_storage.tenant_root_dir / "tmp" / batch.job_id / batch.execution_id
    corrupt_cp = False
    if cp_root.exists() and not cp_root.is_symlink():
        for cp_dir in sorted(cp_root.iterdir()):
            if not cp_dir.is_dir() or not cp_dir.name.startswith("dex8cp_"):
                continue
            cp_file = cp_dir / "checkpoint_json"
            if not cp_file.exists() or cp_file.is_symlink():
                cp_findings.append({"checkpoint_dir": cp_dir.name, "status": "MISSING"})
                corrupt_cp = True
                continue
            try:
                env = json.loads(cp_file.read_text(encoding="utf-8"))
                from workora_engine.core.models import canonical_sha256

                sha_ok = (
                    isinstance(env, dict)
                    and isinstance(env.get("meta"), dict)
                    and isinstance(env.get("payload"), dict)
                    and canonical_sha256(env["payload"]) == env["meta"].get("output_sha256")
                )
                if sha_ok:
                    cp_findings.append({"checkpoint_dir": cp_dir.name, "status": "VERIFIED"})
                else:
                    cp_findings.append({"checkpoint_dir": cp_dir.name, "status": "CORRUPTED"})
                    corrupt_cp = True
            except (OSError, ValueError, TypeError):
                cp_findings.append({"checkpoint_dir": cp_dir.name, "status": "CORRUPTED"})
                corrupt_cp = True

    orphans = scan_and_clean_orphan_staging(
        tenant_storage, context=ctx, dry_run=True
    ).found_paths

    art_findings: list[DexArtifactIntegrityFinding] = []
    pkg_ok: bool | None = None
    if registry is not None and package_id is not None:
        pkg = registry.get_package(package_id, context=ctx)
        if pkg is None:
            pkg_ok = False
            art_findings.append(
                DexArtifactIntegrityFinding(package_id, "package", "MISSING", "Not in registry.")
            )
        else:
            pkg_ok = True
            for aid in pkg.artifact_ids:
                art = registry.get_artifact(aid, context=ctx)
                if art is None:
                    pkg_ok = False
                    art_findings.append(
                        DexArtifactIntegrityFinding(aid, "unknown", "MISSING", "Missing registry row.")  # noqa: E501
                    )
                    continue
                if art.storage_key.startswith(f"{TENANT_NAMESPACE_ROOT}/"):
                    if not is_key_owned_by_tenant(art.storage_key, ctx.tenant_id):
                        raise SecurityError(
                            "Cross-tenant artifact storage key rejected by DEX-10.",
                            code=ErrorCode.ACCESS_VIOLATION,
                            customer_message="Access denied.",
                        )
                    exists_ok = tenant_storage.exists(art.storage_key)
                else:
                    exists_ok = iso_storage.exists(art.storage_key)
                if not exists_ok:
                    pkg_ok = False
                    art_findings.append(
                        DexArtifactIntegrityFinding(
                            aid, art.artifact_name, "MISSING", "Object absent from storage."
                        )
                    )
                    continue
                raw_bytes = (
                    tenant_storage.retrieve_intermediate(art.storage_key)
                    if art.storage_key.startswith(f"{TENANT_NAMESPACE_ROOT}/")
                    else iso_storage.retrieve_intermediate(art.storage_key)
                )
                actual_sha = hashlib.sha256(raw_bytes).hexdigest()
                if actual_sha != art.sha256:
                    pkg_ok = False
                    art_findings.append(
                        DexArtifactIntegrityFinding(
                            aid, art.artifact_name, "CHECKSUM_MISMATCH",
                            f"expected={art.sha256[:12]}..., actual={actual_sha[:12]}...",
                        )
                    )
                else:
                    art_findings.append(
                        DexArtifactIntegrityFinding(
                            aid, art.artifact_name, "OK", "SHA-256 verified."
                        )
                    )

    actions: list[str] = []
    if corrupt_cp:
        actions.append("Re-run batch with resume=True to regenerate corrupted checkpoints.")
    if orphans:
        actions.append("Inspect and clean orphaned staging dirs using dry_run=False.")
    if pkg_ok is False:
        actions.append(
            "Do NOT modify corrupted published package; regenerate a new immutable version."
        )
    if batch.failed_documents > 0:
        actions.append("Inspect failed_documents_summary error codes before retrying.")
    if batch.batch_status is BatchStatus.CANCELLED:
        why = "Batch cancellation requested by operator or shutdown signal."
        rec_possible = True
    elif batch.failed_documents > 0 or batch.batch_status is BatchStatus.FAILED:
        why = f"{batch.failed_documents} document(s) failed during processing."
        rec_possible = True
    elif pkg_ok is False:
        why = "Published package integrity verification failed."
        rec_possible = True
    else:
        why = f"Batch reached status {batch.batch_status.value}."
        rec_possible = batch.batch_status in {
            BatchStatus.PARTIALLY_COMPLETED,
            BatchStatus.RECOVERY_REQUIRED,
            BatchStatus.CANCELLED,
        }

    return DexOperationalDiagnosticReport(
        batch_id=batch.batch_id,
        job_id=batch.job_id,
        execution_id=batch.execution_id,
        batch_status=batch.batch_status.value,
        total_documents=batch.total_documents,
        completed_documents=batch.completed_documents,
        warning_documents=batch.warning_documents,
        review_required_documents=batch.review_required_documents,
        failed_documents=batch.failed_documents,
        rejected_documents=batch.rejected_documents,
        cancelled_documents=batch.cancelled_documents,
        retry_total=retry_total,
        completed_stages=tuple(sorted(completed_stages)),
        failed_documents_summary=tuple(failed_docs),
        checkpoint_findings=tuple(cp_findings),
        orphan_staging_dirs=orphans,
        package_id=package_id,
        package_integrity_passed=pkg_ok,
        artifact_findings=tuple(art_findings),
        why_stopped=why,
        recovery_possible=rec_possible,
        recommended_actions=tuple(actions),
    )


class DexMetricsCollector:
    """Lightweight thread-safe local operational metrics collector (zero external deps)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total_batches = 0
        self._total_documents = 0
        self._succeeded_documents = 0
        self._failed_documents = 0
        self._rejected_documents = 0
        self._review_documents = 0
        self._total_retries = 0
        self._recovery_attempts = 0
        self._resource_failures = 0
        self._storage_failures = 0
        self._processing_ms = 0
        self._stage_durations_ms: dict[str, int] = {}

    def record_batch(self, batch: Dex8BatchRecord, *, is_recovery: bool = False) -> None:
        with self._lock:
            self._total_batches += 1
            if is_recovery:
                self._recovery_attempts += 1
            self._total_documents += batch.total_documents
            self._succeeded_documents += batch.completed_documents + batch.warning_documents
            self._failed_documents += batch.failed_documents
            self._rejected_documents += batch.rejected_documents
            self._review_documents += batch.review_required_documents
            for d in batch.documents:
                self._total_retries += d.retry_count
                self._processing_ms += d.duration_ms
                if d.last_error_code in {
                    ErrorCode.RESOURCE_LIMIT_EXCEEDED.value,
                    ErrorCode.FILE_TOO_LARGE.value,
                    ErrorCode.PDF_PAGE_LIMIT_EXCEEDED.value,
                    ErrorCode.IMAGE_LIMIT_EXCEEDED.value,
                    ErrorCode.DISK_FULL.value,
                }:
                    self._resource_failures += 1
                if d.last_error_code in {
                    ErrorCode.STORAGE_UNAVAILABLE.value,
                    ErrorCode.PERMISSION_DENIED.value,
                    ErrorCode.DISK_FULL.value,
                }:
                    self._storage_failures += 1
                for sr in d.stage_records:
                    self._stage_durations_ms[sr.stage.value] = (
                        self._stage_durations_ms.get(sr.stage.value, 0) + sr.duration_ms
                    )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "generated_at": utc_now().isoformat(),
                "total_batches": self._total_batches,
                "total_documents": self._total_documents,
                "succeeded_documents": self._succeeded_documents,
                "failed_documents": self._failed_documents,
                "rejected_documents": self._rejected_documents,
                "review_required_documents": self._review_documents,
                "total_retries": self._total_retries,
                "recovery_attempts": self._recovery_attempts,
                "resource_limit_failures": self._resource_failures,
                "storage_failures": self._storage_failures,
                "total_processing_ms": self._processing_ms,
                "stage_durations_ms": dict(sorted(self._stage_durations_ms.items())),
            }

    def export_json(self, output_path: Path) -> Path:
        if output_path.exists() and output_path.is_symlink():
            raise SecurityError(
                "Metrics output path must not be a symlink.", code=ErrorCode.PATH_TRAVERSAL_DETECTED
            )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = output_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.snapshot(), sort_keys=True, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, output_path)
        return output_path


class DexShutdownGuard:
    """Bridges shared E10 `ShutdownCoordinator` to active DEX-8 batches safely."""

    def __init__(self, coordinator: ShutdownCoordinator | None = None) -> None:
        self._coord = coordinator if coordinator is not None else ShutdownCoordinator()
        self._lock = threading.Lock()
        self._active: list[tuple[Dex8BatchOrchestrator, str, str]] = []

    @property
    def coordinator(self) -> ShutdownCoordinator:
        return self._coord

    def register_batch(
        self, orch: Dex8BatchOrchestrator, batch_id: str, *, customer_id: str
    ) -> None:
        if self._coord.is_shutting_down:
            orch.request_cancellation(batch_id, customer_id=customer_id)
            raise InfrastructureError(
                "Shutdown in progress; new batch execution rejected.",
                code=ErrorCode.PROCESS_INTERRUPTED,
            )
        with self._lock:
            self._active.append((orch, batch_id, customer_id))

    def trigger_graceful_shutdown(self, reason: str = "Operator shutdown") -> int:
        self._coord.request_shutdown(reason)
        count = 0
        with self._lock:
            for orch, bid, cid in list(self._active):
                orch.request_cancellation(bid, customer_id=cid)
                count += 1
        return count
