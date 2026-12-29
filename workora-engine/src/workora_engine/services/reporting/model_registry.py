"""Thread-safe analytical dataset & immutable model version registry for RBI-3.

Persists atomically (0o600 JSON) under `<persist_dir>/registry/reporting_models/`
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
)
from workora_engine.core.security import resolve_safe_path
from workora_engine.storage.tenant import (
    HydrationStatus,
    TenantExecutionContext,
    log_degraded_hydration,
    resolve_tenant_registry_root,
)
from workora_engine.services.reporting.modelling_models import (
    AnalyticalDatasetId,
    AnalyticalDatasetRecord,
    AnalyticalModelVersion,
    ApprovalStatus,
    ModelId,
    ModelSchemaImpactReport,
    ModelStatus,
)


class AnalyticalModelRegistry:
    """Thread-safe persistent registry protecting approved analytical model immutability."""

    def __init__(
        self,
        persist_dir: Path | None = None,
        *,
        context: TenantExecutionContext,
    ) -> None:
        self._lock = threading.RLock()
        self._datasets: dict[str, AnalyticalDatasetRecord] = {}
        self._models: dict[str, AnalyticalModelVersion] = {}
        self._hydration_status = HydrationStatus()
        self._context, self._persist_root = resolve_tenant_registry_root(
            persist_dir,
            context,
            subdir="registry/reporting_models",
            label="AnalyticalModelRegistry",
        )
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
                mode="wb", dir=target.parent, prefix=".rbimod_", delete=False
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
                f"Failed to persist RBI-3 model registry record: {type(exc).__name__}",
                code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
                details={"os_errno": exc.errno},
            ) from exc

    def _load_from_disk(self) -> None:
        if self._persist_root is None:
            return
        loaded = 0
        malformed = 0
        quarantined = 0
        persistence_errors = 0
        for folder, cls in (
            ("datasets", AnalyticalDatasetRecord),
            ("models", AnalyticalModelVersion),
        ):
            sub = self._persist_root / folder
            if not sub.exists():
                continue
            for path in sorted(sub.glob("*.json")):
                if path.is_symlink():
                    quarantined += 1
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        malformed += 1
                        continue
                    rec = cls.from_dict(raw)
                    if folder == "datasets":
                        if isinstance(rec, AnalyticalDatasetRecord):
                            self._datasets[rec.analytical_dataset_id.value] = rec
                            loaded += 1
                    elif isinstance(rec, AnalyticalModelVersion):
                        self._models[rec.model_id.value] = rec
                        loaded += 1
                except OSError:
                    persistence_errors += 1
                    continue
                except (ValueError, KeyError, TypeError, AssertionError):
                    malformed += 1
                    continue
        self._hydration_status = HydrationStatus(
            loaded_count=loaded,
            skipped_malformed_count=malformed,
            quarantined_mismatched_count=quarantined,
            persistence_error_count=persistence_errors,
        )
        log_degraded_hydration("reporting.models", self._hydration_status)

    def save_dataset(self, record: AnalyticalDatasetRecord) -> AnalyticalDatasetRecord:
        with self._lock:
            self._atomic_write_json(
                f"datasets/{record.analytical_dataset_id.value}.json", record.to_dict()
            )
            self._datasets[record.analytical_dataset_id.value] = record
            return record

    def get_dataset(self, dataset_id: AnalyticalDatasetId) -> AnalyticalDatasetRecord:
        with self._lock:
            rec = self._datasets.get(dataset_id.value)
            if rec is None:
                raise DataError(
                    f"Analytical dataset '{dataset_id.value}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                    customer_message="The requested analytical dataset was not found.",
                )
            return rec

    def list_datasets(self) -> tuple[AnalyticalDatasetRecord, ...]:
        with self._lock:
            return tuple(
                sorted(
                    self._datasets.values(),
                    key=lambda d: (d.created_at, d.analytical_dataset_id.value),
                )
            )

    def save_model(self, model: AnalyticalModelVersion) -> AnalyticalModelVersion:
        with self._lock:
            existing = self._models.get(model.model_id.value)
            if existing is not None and existing.status is ModelStatus.APPROVED:
                raise DataError(
                    f"Approved model '{model.model_id.value}' is immutable; create a new version.",
                    code=ErrorCode.MODEL_VALIDATION_FAILED,
                    customer_message="Approved models cannot be overwritten.",
                )
            self._atomic_write_json(f"models/{model.model_id.value}.json", model.to_dict())
            self._models[model.model_id.value] = model
            return model

    def get_model(self, model_id: ModelId) -> AnalyticalModelVersion:
        with self._lock:
            rec = self._models.get(model_id.value)
            if rec is None:
                raise DataError(
                    f"Analytical model '{model_id.value}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                    customer_message="The requested analytical model was not found.",
                )
            return rec

    def list_models(self) -> tuple[AnalyticalModelVersion, ...]:
        with self._lock:
            return tuple(
                sorted(self._models.values(), key=lambda m: (m.created_at, m.model_id.value))
            )

    def approve_model(
        self, model_id: ModelId, *, approved_by: str
    ) -> AnalyticalModelVersion:
        """Approve a model ONLY if it has zero ERROR/CRITICAL/blocking integrity issues."""
        with self._lock:
            model = self.get_model(model_id)
            if model.has_blocking_issues():
                raise DataError(
                    f"Model '{model_id.value}' has unresolved blocking integrity issues.",
                    code=ErrorCode.MODEL_VALIDATION_FAILED,
                    customer_message=(
                        "Model cannot be approved while critical integrity issues remain."
                    ),
                )
            if not approved_by.strip():
                raise ProcessingError(
                    "approved_by must be non-empty.",
                    code=ErrorCode.CONFIGURATION_ERROR,
                )
            approved = replace(
                model,
                status=ModelStatus.APPROVED,
                approval_status=ApprovalStatus.APPROVED,
                approved_by=approved_by.strip(),
            )
            self._atomic_write_json(f"models/{approved.model_id.value}.json", approved.to_dict())
            self._models[approved.model_id.value] = approved
            return approved

    def detect_schema_impact(
        self,
        model_id: ModelId,
        dataset_id: AnalyticalDatasetId,
        *,
        new_schema_fingerprint: str,
        new_columns: tuple[str, ...],
    ) -> ModelSchemaImpactReport:
        """Report model elements impacted if an underlying dataset schema changes."""
        with self._lock:
            model = self.get_model(model_id)
            ds = self.get_dataset(dataset_id)
            new_col_set = set(new_columns)
            affected_rels = []
            missing_keys: set[str] = set()
            for rel in model.relationships:
                if rel.left_dataset_id == dataset_id:
                    affected_rels.append(rel.relationship_id)
                    missing_keys.update(k for k in rel.left_keys if k not in new_col_set)
                if rel.right_dataset_id == dataset_id:
                    affected_rels.append(rel.relationship_id)
                    missing_keys.update(k for k in rel.right_keys if k not in new_col_set)
            affected_facts = []
            for f in model.facts:
                if f.analytical_dataset_id == dataset_id:
                    affected_facts.append(f.name)
                    missing_keys.update(k for k in f.grain.key_columns if k not in new_col_set)
            affected_dims = []
            for d in model.dimensions:
                if d.analytical_dataset_id == dataset_id:
                    affected_dims.append(d.name)
                    missing_keys.update(k for k in d.primary_key if k not in new_col_set)

            requires_reval = (
                new_schema_fingerprint != ds.schema_fingerprint or bool(missing_keys)
            )
            return ModelSchemaImpactReport(
                model_id=model.model_id,
                model_version=model.model_version,
                dataset_id=dataset_id,
                old_schema_fingerprint=ds.schema_fingerprint,
                new_schema_fingerprint=new_schema_fingerprint,
                affected_relationships=tuple(affected_rels),
                affected_facts=tuple(affected_facts),
                affected_dimensions=tuple(affected_dims),
                missing_key_columns=tuple(sorted(missing_keys)),
                requires_revalidation=requires_reval,
            )

    def diff_models(self, left_id: ModelId, right_id: ModelId) -> dict[str, Any]:
        """Compare two immutable model versions structurally."""
        left = self.get_model(left_id)
        right = self.get_model(right_id)
        l_rels = {r.relationship_id.value for r in left.relationships}
        r_rels = {r.relationship_id.value for r in right.relationships}
        l_ds = {d.value for d in left.dataset_ids}
        r_ds = {d.value for d in right.dataset_ids}
        return {
            "left_model_id": left.model_id.value,
            "right_model_id": right.model_id.value,
            "left_version": left.model_version,
            "right_version": right.model_version,
            "datasets_added": sorted(r_ds - l_ds),
            "datasets_removed": sorted(l_ds - r_ds),
            "relationships_added": sorted(r_rels - l_rels),
            "relationships_removed": sorted(l_rels - r_rels),
            "topology_changed": left.topology != right.topology,
            "fingerprint_changed": left.model_fingerprint() != right.model_fingerprint(),
        }
