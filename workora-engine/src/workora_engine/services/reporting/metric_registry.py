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
from typing import Any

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


class MetricRegistry:
    """Central persistent registry enforcing immutability, tenant isolation & audit."""

    def __init__(self, persist_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._metrics: dict[str, MetricDefinition] = {}
        self._audit: list[MetricAuditEntry] = []
        self._persist_root: Path | None = None
        if persist_dir is not None:
            if persist_dir.exists() and persist_dir.is_symlink():
                raise SecurityError(
                    "MetricRegistry persist_dir must not be a symlink.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
            root = persist_dir / "registry" / "reporting_metrics"
            root.mkdir(parents=True, exist_ok=True)
            os.chmod(persist_dir, 0o700)
            os.chmod(persist_dir / "registry", 0o700)
            os.chmod(root, 0o700)
            self._persist_root = root.resolve()
            self._load_from_disk()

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

    def _load_from_disk(self) -> None:
        if self._persist_root is None:
            return
        sub = self._persist_root / "definitions"
        if not sub.exists():
            return
        for path in sorted(sub.glob("*.json")):
            if path.is_symlink():
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    rec = MetricDefinition.from_dict(raw)
                    self._metrics[rec.metric_id.value] = rec
            except (OSError, ValueError, KeyError, TypeError):
                continue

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
        with self._lock:
            base = self.get_metric(base_metric_id)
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
        self, metric_id: MetricId, *, tenant_id: str | None = None
    ) -> MetricDefinition:
        with self._lock:
            rec = self._metrics.get(metric_id.value)
            if rec is None:
                raise DataError(
                    f"Metric '{metric_id.value}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                )
            # Enforce strict tenant isolation when caller specifies a tenant context.
            if (
                tenant_id is not None
                and rec.scope is MetricScope.TENANT
                and rec.tenant_id != tenant_id
            ):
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
    ) -> tuple[MetricDefinition, ...]:
        with self._lock:
            out: list[MetricDefinition] = []
            for m in self._metrics.values():
                if category is not None and m.category is not category:
                    continue
                if m.scope is MetricScope.GLOBAL:
                    if include_global:
                        out.append(m)
                elif tenant_id is not None and m.tenant_id == tenant_id:
                    out.append(m)
                elif tenant_id is None:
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
