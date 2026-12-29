"""Thread-safe Dashboard Registry & isolated CustomerDashboardConfig store for RBI-9."""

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
from workora_engine.core.models import utc_now
from workora_engine.core.security import resolve_safe_path
from workora_engine.services.reporting._hydration import (
    HydrationStatus,
    dashboard_config_from_dict,
    dashboard_definition_from_dict,
    log_degraded_hydration,
)
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    assert_registry_context_match,
    resolve_tenant_registry_root,
)
from workora_engine.services.reporting.dashboard_models import (
    CustomerDashboardConfig,
    DashboardConfigId,
    DashboardDefinition,
    DashboardId,
)
from workora_engine.services.reporting.template_models import (
    ALLOWED_TEMPLATE_TRANSITIONS,
    TemplateCategory,
    TemplateLifecycleStatus,
    TemplateReadinessStatus,
)


def _atomic_write_json(base_dir: Path, rel_key: str, payload: Any) -> None:
    target = resolve_safe_path(base_dir, rel_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=".rbidash_", delete=False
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
            f"Failed persisting dashboard registry record: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc


def _semver_key(ver: str) -> tuple[int, int, int]:
    a, b, c = ver.split(".")
    return (int(a), int(b), int(c))


class DashboardRegistry:
    """Central versioned registry enforcing immutability & tenant-isolated configs."""

    def __init__(
        self,
        *,
        persist_dir: Path | None = None,
        context: TenantExecutionContext,
    ) -> None:
        self._lock = threading.RLock()
        self._defs: dict[tuple[str, str], DashboardDefinition] = {}
        self._configs: dict[tuple[str, str, int], CustomerDashboardConfig] = {}
        self._context, self._persist_root = resolve_tenant_registry_root(
            persist_dir,
            context,
            subdir="registry/reporting_dashboards",
            label="DashboardRegistry",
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
                f"Cross-tenant {action} denied by DashboardRegistry.",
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
                    defn = dashboard_definition_from_dict(raw)
                    self._defs[(defn.dashboard_id.value, defn.version)] = defn
                    loaded += 1
                except OSError:
                    persistence_errors += 1
                    continue
                except (ValueError, KeyError, TypeError, ProcessingError, SecurityError):
                    malformed += 1
                    continue
        cfg_dir = self._persist_root / "configs" / self._context.tenant_id
        if cfg_dir.exists() and not cfg_dir.is_symlink():
            for path in sorted(cfg_dir.glob("*.json")):
                if path.is_symlink():
                    mismatched += 1
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        malformed += 1
                        continue
                    cfg = dashboard_config_from_dict(raw)
                    if cfg.tenant_id != self._context.tenant_id:
                        mismatched += 1
                        continue
                    key = (
                        self._context.tenant_id,
                        cfg.config_id.value,
                        cfg.config_version,
                    )
                    self._configs[key] = cfg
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
        log_degraded_hydration("reporting.dashboards", self._hydration_status)

    @property
    def context(self) -> TenantExecutionContext:
        return self._context

    @property
    def tenant_id(self) -> str:
        return self._context.tenant_id

    def register_dashboard(self, definition: DashboardDefinition) -> DashboardDefinition:
        with self._lock:
            key = (definition.dashboard_id.value, definition.version)
            if key in self._defs:
                existing = self._defs[key]
                if existing.definition_fingerprint() != definition.definition_fingerprint():
                    raise DataError(
                        f"Dashboard '{key[0]}@{key[1]}' already exists with different content.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                    )
                return existing
            if self._persist_root is not None:
                _atomic_write_json(
                    self._persist_root,
                    f"master/{key[0]}_v{key[1]}.json",
                    definition.to_dict(),
                )
            self._defs[key] = definition
            return definition

    def get_dashboard(
        self, dashboard_id: DashboardId | str, *, version: str | None = None
    ) -> DashboardDefinition:
        did = dashboard_id.value if isinstance(dashboard_id, DashboardId) else dashboard_id
        with self._lock:
            if version is not None:
                rec = self._defs.get((did, version))
                if rec is None:
                    raise DataError(
                        f"Dashboard '{did}@{version}' not found.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                    )
                return rec
            cands = [d for (k_id, _k_v), d in self._defs.items() if k_id == did]
            if not cands:
                raise DataError(
                    f"Dashboard '{did}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                )
            cands.sort(key=lambda x: _semver_key(x.version), reverse=True)
            return cands[0]

    def list_dashboards(
        self,
        *,
        category: TemplateCategory | None = None,
        readiness: TemplateReadinessStatus | None = None,
    ) -> tuple[DashboardDefinition, ...]:
        with self._lock:
            return tuple(
                d
                for d in sorted(
                    self._defs.values(),
                    key=lambda x: (x.dashboard_id.value, _semver_key(x.version)),
                )
                if (category is None or d.category is category)
                and (readiness is None or d.readiness_status is readiness)
            )

    def transition_status(
        self,
        dashboard_id: DashboardId | str,
        version: str,
        target_status: TemplateLifecycleStatus,
    ) -> DashboardDefinition:
        did = dashboard_id.value if isinstance(dashboard_id, DashboardId) else dashboard_id
        with self._lock:
            cur = self.get_dashboard(did, version=version)
            if target_status not in ALLOWED_TEMPLATE_TRANSITIONS[cur.lifecycle_status]:
                raise ProcessingError(
                    f"Illegal dashboard lifecycle transition: "
                    f"{cur.lifecycle_status.value} -> {target_status.value}.",
                    code=ErrorCode.INVALID_STATE_TRANSITION,
                )
            upd = replace(cur, lifecycle_status=target_status, updated_at=utc_now())
            if self._persist_root is not None:
                _atomic_write_json(
                    self._persist_root, f"master/{did}_v{version}.json", upd.to_dict()
                )
            self._defs[(did, version)] = upd
            return upd

    def save_config(self, config: CustomerDashboardConfig) -> CustomerDashboardConfig:
        """Persist immutable customer dashboard config snapshot; never alters master."""
        bound_tid = self._assert_tenant_id(config.tenant_id, action="save_config")
        defn = self.get_dashboard(config.dashboard_id, version=config.dashboard_version)
        valid_secs = {s.section_id for s in defn.sections}
        for s_id in config.selected_sections:
            if s_id not in valid_secs:
                raise ProcessingError(
                    f"Selected section '{s_id}' does not exist in dashboard '{defn.dashboard_id}'.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
        with self._lock:
            key = (bound_tid, config.config_id.value, config.config_version)
            if key in self._configs:
                existing = self._configs[key]
                if existing.tenant_id != bound_tid:
                    raise SecurityError(
                        "Cross-tenant overwrite blocked on CustomerDashboardConfig.",
                        code=ErrorCode.ACCESS_VIOLATION,
                    )
                if existing.snapshot_fingerprint() != config.snapshot_fingerprint():
                    raise DataError(
                        f"Config '{config.config_id.value}@cv{config.config_version}' "
                        "already exists with different content.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                    )
                return existing
            if self._persist_root is not None:
                _atomic_write_json(
                    self._persist_root,
                    f"configs/{bound_tid}/{config.config_id.value}_cv{config.config_version}.json",
                    config.to_dict(),
                )
            self._configs[key] = config
            return config

    def get_config(
        self,
        config_id: DashboardConfigId | str,
        *,
        tenant_id: str,
        config_version: int | None = None,
        context: TenantExecutionContext | None = None,
    ) -> CustomerDashboardConfig:
        assert_registry_context_match(self._context, context, label="DashboardRegistry")
        bound_tid = self._assert_tenant_id(tenant_id, action="get_config")
        cid = config_id.value if isinstance(config_id, DashboardConfigId) else config_id
        with self._lock:
            if config_version is not None:
                rec = self._configs.get((bound_tid, cid, config_version))
                if rec is None:
                    raise DataError(
                        f"Dashboard config '{cid}@cv{config_version}' not found.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                    )
            else:
                matches = [
                    r
                    for (k_tid, k_id, _v), r in self._configs.items()
                    if k_tid == bound_tid and k_id == cid
                ]
                if not matches:
                    raise DataError(
                        f"Dashboard config '{cid}' not found.",
                        code=ErrorCode.SOURCE_NOT_FOUND,
                    )
                matches.sort(key=lambda r: r.config_version, reverse=True)
                rec = matches[0]
            if rec.tenant_id != bound_tid:
                raise SecurityError(
                    "Tenant isolation violation accessing dashboard configuration.",
                    code=ErrorCode.ACCESS_VIOLATION,
                )
            return rec
