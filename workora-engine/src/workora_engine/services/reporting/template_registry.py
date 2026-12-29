"""Thread-safe Template Registry & isolated CustomerTemplateInstance store for RBI-7.

Persists atomically (0o600 JSON) under `<persist_dir>/registry/reporting_templates/`
so E10 `operations/backup.py` backs it up automatically with zero edits to backup code.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import utc_now
from workora_engine.core.security import resolve_safe_path
from workora_engine.services.reporting._hydration import (
    HydrationStatus,
    log_degraded_hydration,
    report_template_from_dict,
    template_instance_from_dict,
)
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    assert_registry_context_match,
    resolve_tenant_registry_root,
)
from workora_engine.services.reporting.template_models import (
    ALLOWED_TEMPLATE_TRANSITIONS,
    CustomerTemplateInstance,
    ReportTemplateDefinition,
    TemplateCategory,
    TemplateId,
    TemplateInstanceId,
    TemplateLifecycleStatus,
    TemplateMigrationReport,
    TemplateReadinessStatus,
    TemplateVersionDiff,
)

_logger = get_logger("reporting.templates")


def _atomic_write_json(base_dir: Path, rel_key: str, payload: Any) -> None:
    target = resolve_safe_path(base_dir, rel_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".rbitpl_", delete=False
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
            f"Failed to persist template registry file: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc


_FORBIDDEN_TEMPLATE_CLONE_FIELDS: frozenset[str] = frozenset(
    {
        "tenant_id",
        "org_id",
        "template_id",
        "version",
        "lifecycle_status",
        "created_at",
        "updated_at",
    }
)


def _semver_key(ver: str) -> tuple[int, int, int]:
    parts = ver.split(".")
    return (int(parts[0]), int(parts[1]), int(parts[2]))


class TemplateRegistry:
    """Central versioned registry enforcing immutable approved templates & tenant isolation."""

    def __init__(
        self,
        *,
        persist_dir: Path | None = None,
        context: TenantExecutionContext,
    ) -> None:
        self._lock = threading.RLock()
        self._templates: dict[tuple[str, str], ReportTemplateDefinition] = {}
        self._instances: dict[tuple[str, str, int], CustomerTemplateInstance] = {}
        self._context, self._persist_root = resolve_tenant_registry_root(
            persist_dir,
            context,
            subdir="registry/reporting_templates",
            label="TemplateRegistry",
        )
        self._hydration_status = HydrationStatus()
        if self._persist_root is not None:
            self._load_from_disk()

    @property
    def hydration_status(self) -> HydrationStatus:
        return self._hydration_status

    def _assert_tenant_id(self, supplied_tenant_id: str, *, action: str) -> str:
        if supplied_tenant_id != self._context.tenant_id:
            raise SecurityError(
                f"Cross-tenant {action} denied by TemplateRegistry.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        return self._context.tenant_id

    def _load_from_disk(self) -> None:
        if self._persist_root is None:
            return
        loaded = 0
        malformed = 0
        mismatched = 0
        persistence_errors = 0
        master_dir = self._persist_root / "master"
        if master_dir.exists() and not master_dir.is_symlink():
            for path in sorted(master_dir.glob("*.json")):
                if path.is_symlink():
                    mismatched += 1
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        malformed += 1
                        continue
                    tpl = report_template_from_dict(raw)
                    self._templates[(tpl.template_id.value, tpl.version)] = tpl
                    loaded += 1
                except OSError:
                    persistence_errors += 1
                    continue
                except (ValueError, KeyError, TypeError, ProcessingError, SecurityError):
                    malformed += 1
                    continue
        inst_dir = self._persist_root / "instances" / self._context.tenant_id
        if inst_dir.exists() and not inst_dir.is_symlink():
            for path in sorted(inst_dir.glob("*.json")):
                if path.is_symlink():
                    mismatched += 1
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        malformed += 1
                        continue
                    inst = template_instance_from_dict(raw)
                    if inst.tenant_id != self._context.tenant_id:
                        mismatched += 1
                        continue
                    key = (
                        self._context.tenant_id,
                        inst.instance_id.value,
                        inst.config_version,
                    )
                    self._instances[key] = inst
                    loaded += 1
                except OSError:
                    persistence_errors += 1
                    continue
                except (ValueError, KeyError, TypeError, ProcessingError, SecurityError):
                    malformed += 1
                    continue
        self._hydration_status = HydrationStatus(
            loaded_count=loaded,
            skipped_malformed_count=malformed,
            quarantined_mismatched_count=mismatched,
            persistence_error_count=persistence_errors,
        )
        log_degraded_hydration("reporting.templates", self._hydration_status)

    @property
    def context(self) -> TenantExecutionContext:
        return self._context

    @property
    def tenant_id(self) -> str:
        return self._context.tenant_id

    def register_template(
        self, template: ReportTemplateDefinition
    ) -> ReportTemplateDefinition:
        with self._lock:
            key = (template.template_id.value, template.version)
            if key in self._templates:
                existing = self._templates[key]
                if existing.definition_fingerprint() != template.definition_fingerprint():
                    raise DataError(
                        f"Template '{template.template_id.value}@{template.version}' already "
                        "exists with different content; create a new SemVer version instead.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                    )
                return existing
            if self._persist_root is not None:
                _atomic_write_json(
                    self._persist_root,
                    f"master/{template.template_id.value}_v{template.version}.json",
                    template.to_dict(),
                )
            self._templates[key] = template
            return template

    def get_template(
        self,
        template_id: TemplateId | str,
        *,
        version: str | None = None,
    ) -> ReportTemplateDefinition:
        tid = template_id.value if isinstance(template_id, TemplateId) else template_id
        with self._lock:
            if version is not None:
                rec = self._templates.get((tid, version))
                if rec is None:
                    raise DataError(
                        f"Template '{tid}@{version}' not found.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                    )
                return rec
            candidates = [
                t for (k_id, _k_ver), t in self._templates.items() if k_id == tid
            ]
            if not candidates:
                raise DataError(
                    f"Template '{tid}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                )
            candidates.sort(key=lambda t: _semver_key(t.version), reverse=True)
            return candidates[0]

    def list_templates(
        self,
        *,
        category: TemplateCategory | None = None,
        readiness: TemplateReadinessStatus | None = None,
        lifecycle: TemplateLifecycleStatus | None = None,
        include_deprecated: bool = True,
        query: str | None = None,
    ) -> tuple[ReportTemplateDefinition, ...]:
        q = query.strip().casefold() if query else None
        with self._lock:
            out: list[ReportTemplateDefinition] = []
            for t in sorted(
                self._templates.values(),
                key=lambda x: (x.template_id.value, _semver_key(x.version)),
            ):
                if category is not None and t.category is not category:
                    continue
                if readiness is not None and t.readiness_status is not readiness:
                    continue
                if lifecycle is not None and t.lifecycle_status is not lifecycle:
                    continue
                if not include_deprecated and t.lifecycle_status in {
                    TemplateLifecycleStatus.DEPRECATED,
                    TemplateLifecycleStatus.ARCHIVED,
                }:
                    continue
                if q and q not in f"{t.template_id.value} {t.name} {t.description}".casefold():
                    continue
                out.append(t)
            return tuple(out)

    def transition_status(
        self,
        template_id: TemplateId | str,
        version: str,
        target_status: TemplateLifecycleStatus,
    ) -> ReportTemplateDefinition:
        tid = template_id.value if isinstance(template_id, TemplateId) else template_id
        with self._lock:
            current = self.get_template(tid, version=version)
            allowed = ALLOWED_TEMPLATE_TRANSITIONS[current.lifecycle_status]
            if target_status not in allowed:
                raise ProcessingError(
                    f"Illegal template transition for '{tid}@{version}': "
                    f"{current.lifecycle_status.value} -> {target_status.value}.",
                    code=ErrorCode.INVALID_STATE_TRANSITION,
                )
            updated = replace(current, lifecycle_status=target_status, updated_at=utc_now())
            if self._persist_root is not None:
                _atomic_write_json(
                    self._persist_root,
                    f"master/{tid}_v{version}.json",
                    updated.to_dict(),
                )
            self._templates[(tid, version)] = updated
            return updated

    def create_new_version(
        self,
        template_id: TemplateId | str,
        from_version: str,
        new_version: str,
        **changes: Any,
    ) -> ReportTemplateDefinition:
        """Clone an existing version into a new DRAFT version without mutating the source."""
        forbidden = sorted(set(changes) & _FORBIDDEN_TEMPLATE_CLONE_FIELDS)
        if forbidden:
            raise SecurityError(
                "Identity, ownership, and lifecycle fields cannot be overridden in "
                f"create_new_version(): {', '.join(forbidden)}.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        tid = template_id.value if isinstance(template_id, TemplateId) else template_id
        with self._lock:
            base = self.get_template(tid, version=from_version)
            if (tid, new_version) in self._templates:
                raise DataError(
                    f"Template version '{tid}@{new_version}' already exists.",
                    code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                )
            now = utc_now()
            cloned = replace(
                base,
                version=new_version,
                lifecycle_status=TemplateLifecycleStatus.DRAFT,
                created_at=now,
                updated_at=now,
                **changes,
            )
            if self._persist_root is not None:
                _atomic_write_json(
                    self._persist_root,
                    f"master/{tid}_v{new_version}.json",
                    cloned.to_dict(),
                )
            self._templates[(tid, new_version)] = cloned
            return cloned

    def diff_versions(
        self,
        template_id: TemplateId | str,
        from_version: str,
        to_version: str,
    ) -> TemplateVersionDiff:
        tid = template_id.value if isinstance(template_id, TemplateId) else template_id
        v_from = self.get_template(tid, version=from_version)
        v_to = self.get_template(tid, version=to_version)
        d_from = v_from.to_dict()
        d_to = v_to.to_dict()
        changed = tuple(
            sorted(
                k
                for k in (set(d_from) | set(d_to))
                if k not in {"version", "lifecycle_status"} and d_from.get(k) != d_to.get(k)
            )
        )
        s_from = {s.section_id for s in v_from.sections}
        s_to = {s.section_id for s in v_to.sections}
        m_from = {m.metric_name for m in v_from.metric_references}
        m_to = {m.metric_name for m in v_to.metric_references}
        return TemplateVersionDiff(
            template_id=tid,
            from_version=from_version,
            to_version=to_version,
            changed_fields=changed,
            added_sections=tuple(sorted(s_to - s_from)),
            removed_sections=tuple(sorted(s_from - s_to)),
            added_metrics=tuple(sorted(m_to - m_from)),
            removed_metrics=tuple(sorted(m_from - m_to)),
        )

    def validate_migration(
        self,
        instance: CustomerTemplateInstance,
        target_version: str,
    ) -> TemplateMigrationReport:
        """Check explicit compatibility before migrating an instance (never auto-migrates)."""
        target = self.get_template(instance.template_id, version=target_version)
        blockers: list[str] = []
        warnings: list[str] = []

        if target.lifecycle_status in {
            TemplateLifecycleStatus.DEPRECATED,
            TemplateLifecycleStatus.ARCHIVED,
        }:
            blockers.append(
                f"Target version '{target_version}' is {target.lifecycle_status.value}."
            )
        req_roles = {d.dataset_role for d in target.dataset_requirements if d.mandatory}
        missing_roles = sorted(req_roles - set(instance.selected_datasets))
        if missing_roles:
            blockers.append(f"Missing mandatory dataset role(s): {', '.join(missing_roles)}.")

        allowed_params = {p.name for p in target.parameters}
        extra_params = sorted(set(instance.parameters) - allowed_params)
        if extra_params:
            blockers.append(
                f"Unsupported parameter(s) in target version: {', '.join(extra_params)}."
            )

        mandatory_metrics = {m.metric_name for m in target.metric_references if m.mandatory}
        missing_metrics = sorted(mandatory_metrics - set(instance.metric_bindings))
        if missing_metrics:
            warnings.append(
                f"Mandatory metric(s) unbound for target version: {', '.join(missing_metrics)}."
            )

        return TemplateMigrationReport(
            instance_id=instance.instance_id.value,
            template_id=instance.template_id.value,
            from_version=instance.template_version,
            to_version=target_version,
            compatible=not blockers,
            blocking_issues=tuple(blockers),
            warnings=tuple(warnings),
        )

    # --- Isolated CustomerTemplateInstance snapshot store ---

    def save_instance(
        self, instance: CustomerTemplateInstance
    ) -> CustomerTemplateInstance:
        """Persist immutable snapshot of customer config; never touches master template."""
        bound_tid = self._assert_tenant_id(instance.tenant_id, action="save_instance")
        # Confirm exact master template version exists.
        self.get_template(instance.template_id, version=instance.template_version)
        with self._lock:
            key = (bound_tid, instance.instance_id.value, instance.config_version)
            if key in self._instances:
                existing = self._instances[key]
                if existing.tenant_id != bound_tid:
                    raise SecurityError(
                        "Cross-tenant overwrite rejected on CustomerTemplateInstance.",
                        code=ErrorCode.ACCESS_VIOLATION,
                    )
                if existing.snapshot_fingerprint() != instance.snapshot_fingerprint():
                    raise DataError(
                        f"Instance '{instance.instance_id.value}' config_version "
                        f"{instance.config_version} already exists with different content; "
                        "increment config_version to preserve snapshot history.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                    )
                return existing
            if self._persist_root is not None:
                _atomic_write_json(
                    self._persist_root,
                    f"instances/{bound_tid}/{instance.instance_id.value}_"
                    f"cv{instance.config_version}.json",
                    instance.to_dict(),
                )
            self._instances[key] = instance
            ctx = LogContext(
                component="reporting.templates",
                stage="rbi_template_registry",
            )
            _logger.info(
                "Saved customer template configuration snapshot",
                extra=ctx.to_extra(
                    instance_id=instance.instance_id.value,
                    template_id=instance.template_id.value,
                    template_version=instance.template_version,
                    config_version=instance.config_version,
                ),
            )
            return instance

    def get_instance(
        self,
        instance_id: TemplateInstanceId | str,
        *,
        tenant_id: str,
        config_version: int | None = None,
        context: TenantExecutionContext | None = None,
    ) -> CustomerTemplateInstance:
        assert_registry_context_match(self._context, context, label="TemplateRegistry")
        bound_tid = self._assert_tenant_id(tenant_id, action="get_instance")
        iid = instance_id.value if isinstance(instance_id, TemplateInstanceId) else instance_id
        with self._lock:
            if config_version is not None:
                rec = self._instances.get((bound_tid, iid, config_version))
                if rec is None:
                    raise DataError(
                        f"Template instance '{iid}@cv{config_version}' not found.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                    )
            else:
                matches = [
                    r
                    for (k_tid, k_id, _k_cv), r in self._instances.items()
                    if k_tid == bound_tid and k_id == iid
                ]
                if not matches:
                    raise DataError(
                        f"Template instance '{iid}' not found.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                    )
                matches.sort(key=lambda r: r.config_version, reverse=True)
                rec = matches[0]
            if rec.tenant_id != bound_tid:
                raise SecurityError(
                    "Tenant isolation violation accessing customer template configuration.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            return rec

    def list_instances(
        self,
        *,
        tenant_id: str,
        context: TenantExecutionContext | None = None,
    ) -> tuple[CustomerTemplateInstance, ...]:
        assert_registry_context_match(self._context, context, label="TemplateRegistry")
        bound_tid = self._assert_tenant_id(tenant_id, action="list_instances")
        with self._lock:
            return tuple(
                sorted(
                    (r for r in self._instances.values() if r.tenant_id == bound_tid),
                    key=lambda r: (r.instance_id.value, r.config_version),
                )
            )
