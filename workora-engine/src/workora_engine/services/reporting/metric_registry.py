"""Thread-safe Metric & KPI Registry with immutable versioning, tenant isolation & audit (RBI-4).

Persists atomically (0o600 JSON) under `<persist_dir>/registry/reporting_metrics/`
so E10 `operations/backup.py` backs it up automatically with zero edits to backup code.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    InputError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.models import utc_now
from workora_engine.core.security import resolve_safe_path
from workora_engine.services.reporting._hydration import (
    HydrationStatus,
    log_degraded_hydration,
)
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    assert_registry_context_match,
    resolve_tenant_registry_root,
)
from workora_engine.services.reporting.metric_models import (
    MetricAuditEntry,
    MetricCategory,
    MetricDefinition,
    MetricId,
    MetricScope,
    MetricStatus,
)
from workora_engine.services.reporting.metric_validation import (
    find_affected_dependents,
    validate_metric_definition,
)
from workora_engine.services.reporting.modelling_models import (
    AnalyticalDatasetRecord,
    AnalyticalModelVersion,
)


_FORBIDDEN_VERSION_UPDATE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "tenant_id",
        "org_id",
        "scope",
        "metric_id",
        "status",
        "approved_by",
        "rejection_reason",
        "parent_version",
        "created_at",
        "updated_at",
        "version",
    }
)


class MetricRegistry:
    """Central persistent registry enforcing immutability, tenant isolation & audit."""

    def __init__(
        self,
        persist_dir: Path | None = None,
        *,
        context: TenantExecutionContext,
    ) -> None:
        self._lock = threading.RLock()
        self._metrics: dict[str, MetricDefinition] = {}
        self._audit: list[MetricAuditEntry] = []
        self._context, self._persist_root = resolve_tenant_registry_root(
            persist_dir,
            context,
            subdir="registry/reporting_metrics",
            label="MetricRegistry",
        )
        self._hydration_status = HydrationStatus()
        if self._persist_root is not None:
            self._load_from_disk()

    @property
    def hydration_status(self) -> HydrationStatus:
        return self._hydration_status

    @property
    def context(self) -> TenantExecutionContext:
        return self._context

    @property
    def tenant_id(self) -> str:
        return self._context.tenant_id

    def _atomic_write_json(self, rel_path: str, payload: Any) -> None:
        if self._persist_root is None:
            return
        target = resolve_safe_path(self._persist_root, rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=target.parent, prefix=".rbikpi_", delete=False
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise InfrastructureError(
                f"Failed to persist metric registry record: {type(exc).__name__}",
                code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
                details={"os_errno": exc.errno},
            ) from exc

    def _assert_tenant_id(self, supplied_tenant_id: str | None, *, action: str) -> str:
        if supplied_tenant_id is not None and supplied_tenant_id != self._context.tenant_id:
            raise SecurityError(
                f"Cross-tenant {action} denied by MetricRegistry.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="You do not have access to this metric definition.",
            )
        return self._context.tenant_id

    def _assert_metric_owner(self, metric: MetricDefinition, *, action: str) -> None:
        if metric.scope is MetricScope.TENANT and metric.tenant_id != self._context.tenant_id:
            raise SecurityError(
                f"Metric tenant_id does not match bound context during {action}.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="You do not have access to this metric definition.",
            )

    def _load_from_disk(self) -> None:
        if self._persist_root is None:
            return
        loaded = 0
        malformed = 0
        mismatched = 0
        persistence_errors = 0
        sub = self._persist_root / "definitions"
        if not sub.exists():
            return
        for path in sorted(sub.glob("*.json")):
            if path.is_symlink():
                mismatched += 1
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    malformed += 1
                    continue
                rec = MetricDefinition.from_dict(raw)
                if rec.scope is MetricScope.TENANT and rec.tenant_id != self._context.tenant_id:
                    mismatched += 1
                    continue
                self._metrics[rec.metric_id.value] = rec
                loaded += 1
            except OSError:
                persistence_errors += 1
                continue
            except (ValueError, KeyError, TypeError):
                malformed += 1
                continue
        self._hydration_status = HydrationStatus(
            loaded_count=loaded,
            skipped_malformed_count=malformed,
            quarantined_mismatched_count=mismatched,
            persistence_error_count=persistence_errors,
        )
        log_degraded_hydration("reporting.metrics", self._hydration_status)

    def _record_audit(
        self, action: str, metric: MetricDefinition, actor: str, details: str
    ) -> None:
        entry = MetricAuditEntry(
            timestamp=utc_now(),
            action=action,
            metric_id=metric.metric_id.value,
            metric_name=metric.name,
            version=metric.version,
            actor=actor,
            tenant_id=metric.tenant_id,
            details=details,
        )
        self._audit.append(entry)
        if self._persist_root is not None:
            self._atomic_write_json("audit_log.json", [e.to_dict() for e in self._audit])

    def register_metric(
        self, metric: MetricDefinition, *, actor: str = "system"
    ) -> MetricDefinition:
        """Register a metric definition (blocks overwriting an APPROVED immutable version)."""
        self._assert_metric_owner(metric, action="register_metric")
        with self._lock:
            existing = self._metrics.get(metric.metric_id.value)
            if existing is not None and existing.status is MetricStatus.APPROVED:
                raise DataError(
                    f"Approved metric '{existing.metric_id.value}' is immutable; "
                    "create a new version.",
                    code=ErrorCode.METRIC_FORMULA_INVALID,
                    customer_message="Approved metrics cannot be modified in place.",
                )
            self._atomic_write_json(f"definitions/{metric.metric_id.value}.json", metric.to_dict())
            self._metrics[metric.metric_id.value] = metric
            self._record_audit("CREATED", metric, actor, f"scope={metric.scope.value}")
            return metric

    def create_new_version(
        self,
        base_metric_id: MetricId,
        *,
        new_version: str,
        actor: str,
        **updates: Any,
    ) -> MetricDefinition:
        """Create a NEW DRAFT version derived from an existing metric without mutating history."""
        forbidden = sorted(set(updates) & _FORBIDDEN_VERSION_UPDATE_FIELDS)
        if forbidden:
            raise SecurityError(
                "Ownership, scope, identity, and lifecycle fields cannot be overridden "
                f"in create_new_version(): {', '.join(forbidden)}.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="You do not have permission to change metric ownership.",
            )
        with self._lock:
            base = self.get_metric(base_metric_id)
            self._assert_metric_owner(base, action="create_new_version")
            now = utc_now()
            created = replace(
                base,
                metric_id=MetricId.generate(),
                version=new_version,
                status=MetricStatus.DRAFT,
                approved_by=None,
                rejection_reason=None,
                parent_version=base.version,
                created_at=now,
                updated_at=now,
                **updates,
            )
            self._assert_metric_owner(created, action="create_new_version")
            self._atomic_write_json(
                f"definitions/{created.metric_id.value}.json", created.to_dict()
            )
            self._metrics[created.metric_id.value] = created
            self._record_audit("VERSIONED", created, actor, f"parent_version={base.version}")
            return created

    def approve_metric(
        self,
        metric_id: MetricId,
        *,
        approved_by: str,
        model: AnalyticalModelVersion | None = None,
        datasets: Mapping[str, AnalyticalDatasetRecord] | None = None,
    ) -> MetricDefinition:
        """Validate & approve a metric; blocks approval if ANY critical/blocking issue exists."""
        if not approved_by.strip():
            raise ProcessingError(
                "approved_by must be non-empty.", code=ErrorCode.CONFIGURATION_ERROR
            )
        with self._lock:
            metric = self.get_metric(metric_id)
            # Only validate against dependencies visible in the same tenant/global scope!
            visible = self.list_metrics(tenant_id=metric.tenant_id, include_global=True)
            report = validate_metric_definition(
                metric,
                model=model,
                datasets=datasets,
                available_metrics=[m for m in visible if m.metric_id != metric.metric_id],
            )
            if not report.is_approvable:
                raise DataError(
                    f"Metric '{metric.name}@{metric.version}' failed validation and "
                    "cannot be approved.",
                    code=ErrorCode.METRIC_FORMULA_INVALID,
                    customer_message=(
                        "Metric cannot be approved due to unresolved validation errors."
                    ),
                )
            approved = replace(
                metric,
                status=MetricStatus.APPROVED,
                approved_by=approved_by.strip(),
                rejection_reason=None,
                updated_at=utc_now(),
            )
            self._atomic_write_json(
                f"definitions/{approved.metric_id.value}.json", approved.to_dict()
            )
            self._metrics[approved.metric_id.value] = approved
            self._record_audit("APPROVED", approved, approved_by.strip(), report.outcome.value)
            return approved

    def reject_metric(
        self, metric_id: MetricId, *, actor: str, reason: str
    ) -> MetricDefinition:
        with self._lock:
            metric = self.get_metric(metric_id)
            rejected = replace(
                metric,
                status=MetricStatus.REJECTED,
                rejection_reason=reason.strip(),
                updated_at=utc_now(),
            )
            self._atomic_write_json(
                f"definitions/{rejected.metric_id.value}.json", rejected.to_dict()
            )
            self._metrics[rejected.metric_id.value] = rejected
            self._record_audit("REJECTED", rejected, actor, reason.strip())
            return rejected

    def deprecate_metric(
        self, metric_id: MetricId, *, actor: str, reason: str = ""
    ) -> tuple[MetricDefinition, tuple[str, ...]]:
        """Deprecate a metric and report all downstream dependent metrics impacted."""
        with self._lock:
            metric = self.get_metric(metric_id)
            visible = self.list_metrics(tenant_id=metric.tenant_id, include_global=True)
            affected = find_affected_dependents(metric.name, metric.version, visible)
            deprecated = replace(
                metric,
                status=MetricStatus.DEPRECATED,
                updated_at=utc_now(),
            )
            self._atomic_write_json(
                f"definitions/{deprecated.metric_id.value}.json", deprecated.to_dict()
            )
            self._metrics[deprecated.metric_id.value] = deprecated
            self._record_audit(
                "DEPRECATED",
                deprecated,
                actor,
                f"reason={reason}; affected_dependents={list(affected)}",
            )
            return deprecated, affected

    def archive_metric(self, metric_id: MetricId, *, actor: str) -> MetricDefinition:
        with self._lock:
            metric = self.get_metric(metric_id)
            archived = replace(metric, status=MetricStatus.ARCHIVED, updated_at=utc_now())
            self._atomic_write_json(
                f"definitions/{archived.metric_id.value}.json", archived.to_dict()
            )
            self._metrics[archived.metric_id.value] = archived
            self._record_audit("ARCHIVED", archived, actor, "")
            return archived

    def get_metric(
        self,
        metric_id: MetricId,
        *,
        tenant_id: str | None = None,
        context: TenantExecutionContext | None = None,
    ) -> MetricDefinition:
        assert_registry_context_match(self._context, context, label="MetricRegistry")
        bound_tid = self._assert_tenant_id(tenant_id, action="get_metric")
        with self._lock:
            rec = self._metrics.get(metric_id.value)
            if rec is None:
                raise DataError(
                    f"Metric '{metric_id.value}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                )
            if rec.scope is MetricScope.TENANT and rec.tenant_id != bound_tid:
                raise SecurityError(
                    "Access denied: metric belongs to a different tenant.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="You do not have access to this metric definition.",
                )
            return rec

    def list_metrics(
        self,
        *,
        tenant_id: str | None = None,
        include_global: bool = True,
        category: MetricCategory | None = None,
        context: TenantExecutionContext | None = None,
    ) -> tuple[MetricDefinition, ...]:
        assert_registry_context_match(self._context, context, label="MetricRegistry")
        bound_tid = self._assert_tenant_id(tenant_id, action="list_metrics")
        with self._lock:
            out: list[MetricDefinition] = []
            for m in self._metrics.values():
                if category is not None and m.category is not category:
                    continue
                if m.scope is MetricScope.GLOBAL:
                    if include_global:
                        out.append(m)
                elif m.tenant_id == bound_tid:
                    out.append(m)
            return tuple(sorted(out, key=lambda x: (x.category.value, x.name, x.version)))

    def get_audit_log(self) -> tuple[MetricAuditEntry, ...]:
        with self._lock:
            return tuple(self._audit)

    def diff_metrics(self, left_id: MetricId, right_id: MetricId) -> dict[str, Any]:
        left = self.get_metric(left_id)
        right = self.get_metric(right_id)
        changed_fields: list[str] = []
        ld, rd = left.to_dict(), right.to_dict()
        for k in sorted(set(ld) | set(rd)):
            if k in {"metric_id", "created_at", "updated_at", "parent_version"}:
                continue
            if ld.get(k) != rd.get(k):
                changed_fields.append(k)
        return {
            "left_metric_id": left.metric_id.value,
            "right_metric_id": right.metric_id.value,
            "left_version": left.version,
            "right_version": right.version,
            "changed_fields": changed_fields,
            "fingerprint_changed": left.definition_fingerprint() != right.definition_fingerprint(),
        }

    def export_definitions_json(self, metrics: Sequence[MetricDefinition]) -> str:
        return json.dumps([m.to_dict() for m in metrics], sort_keys=True, indent=2)

    def import_definitions_json(
        self, payload: str, *, actor: str = "import"
    ) -> tuple[MetricDefinition, ...]:
        """Validate every imported metric definition before registering (never blind-trust!)."""
        try:
            raw_list = json.loads(payload)
        except ValueError as exc:
            raise InputError(
                f"Malformed metric export JSON: {exc}",
                code=ErrorCode.JSON_PARSE_ERROR,
            ) from exc
        if not isinstance(raw_list, list):
            raise InputError(
                "Metric import payload must be a JSON array.",
                code=ErrorCode.JSON_PARSE_ERROR,
            )
        imported: list[MetricDefinition] = []
        for item in raw_list:
            if not isinstance(item, Mapping):
                raise InputError(
                    "Each imported metric entry must be a JSON object.",
                    code=ErrorCode.JSON_PARSE_ERROR,
                )
            try:
                rec = MetricDefinition.from_dict(item)
            except (KeyError, TypeError, ValueError) as exc:
                raise InputError(
                    f"Invalid metric definition payload: {exc}",
                    code=ErrorCode.JSON_PARSE_ERROR,
                    customer_message="An imported metric definition is missing required fields.",
                ) from exc
            # Imported definitions always enter as DRAFT requiring fresh validation/approval!
            draft = replace(rec, status=MetricStatus.DRAFT, approved_by=None)
            report = validate_metric_definition(draft)
            if not report.is_approvable:
                raise DataError(
                    f"Imported metric '{draft.name}' failed validation: "
                    f"{[i.message for i in report.issues if i.blocking]}",
                    code=ErrorCode.METRIC_FORMULA_INVALID,
                )
            self.register_metric(draft, actor=actor)
            imported.append(draft)
        return tuple(imported)
