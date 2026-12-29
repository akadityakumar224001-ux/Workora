"""Thread-safe reporting source, logical dataset, version, and snapshot registry (RBI-1).

Persists atomically as 0o600 JSON files inside `<persist_dir>/registry/reporting_sources/`
so E10 `operations/backup.py::_collect_metadata_files()` automatically includes RBI
metadata backups without modifying shared backup code.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    SecurityError,
)
from workora_engine.core.models import ExecutionId, utc_now
from workora_engine.core.security import resolve_safe_path
from workora_engine.storage.tenant import (
    HydrationStatus,
    TenantExecutionContext,
    assert_registry_context_match,
    is_key_owned_by_tenant,
    log_degraded_hydration,
    resolve_tenant_registry_root,
)
from workora_engine.storage.tenant_local import TenantScopedStorageBackend
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.services.reporting.models import (
    DatasetId,
    DatasetStatus,
    LogicalDatasetRecord,
    ReportingIngestionExecution,
    ReportingSourceRecord,
    SnapshotId,
    SourceId,
    SourceIntegrityCheck,
    SourceProcessingStatus,
    SourceSnapshot,
    SourceSnapshotMember,
    SourceSubmissionKind,
    SourceValidationStatus,
    VersionIntent,
)
from workora_engine.storage.local import LocalStorageBackend

_ACCEPTED_VAL_STATUSES = frozenset(
    {SourceValidationStatus.ACCEPTED, SourceValidationStatus.ACCEPTED_WITH_WARNINGS}
)


class ReportingSourceRegistry:
    """Thread-safe persistent registry for reporting sources, datasets, versions & snapshots."""

    def __init__(
        self,
        persist_dir: Path | None = None,
        *,
        context: TenantExecutionContext,
    ) -> None:
        self._lock = threading.RLock()
        self._sources: dict[str, ReportingSourceRecord] = {}
        self._datasets: dict[str, LogicalDatasetRecord] = {}
        self._snapshots: dict[str, SourceSnapshot] = {}
        self._executions: dict[str, ReportingIngestionExecution] = {}
        self._idempotency: dict[str, str] = {}
        self._hydration_status = HydrationStatus()
        self._context, self._persist_root = resolve_tenant_registry_root(
            persist_dir,
            context,
            subdir="registry/reporting_sources",
            label="ReportingSourceRegistry",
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
                mode="wb", dir=target.parent, prefix=".rbireg_", delete=False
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
                f"Failed to persist RBI source registry record: {type(exc).__name__}",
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
        for folder, loader in (
            ("datasets", self._load_dataset_file),
            ("sources", self._load_source_file),
            ("snapshots", self._load_snapshot_file),
            ("executions", self._load_execution_file),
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
                    if isinstance(raw, dict):
                        loader(raw)
                        loaded += 1
                    else:
                        malformed += 1
                except OSError:
                    persistence_errors += 1
                    continue
                except (ValueError, KeyError, TypeError):
                    malformed += 1
                    continue
        self._hydration_status = HydrationStatus(
            loaded_count=loaded,
            skipped_malformed_count=malformed,
            quarantined_mismatched_count=quarantined,
            persistence_error_count=persistence_errors,
        )
        log_degraded_hydration("reporting.sources", self._hydration_status)

    def _load_dataset_file(self, raw: dict[str, Any]) -> None:
        rec = LogicalDatasetRecord.from_dict(raw)
        self._datasets[rec.dataset_id.value] = rec

    def _load_source_file(self, raw: dict[str, Any]) -> None:
        rec = ReportingSourceRecord.from_storage_dict(raw)
        self._sources[rec.source_id.value] = rec

    def _load_snapshot_file(self, raw: dict[str, Any]) -> None:
        rec = SourceSnapshot.from_storage_dict(raw)
        self._snapshots[rec.snapshot_id.value] = rec

    def _load_execution_file(self, raw: dict[str, Any]) -> None:
        rec = ReportingIngestionExecution.from_dict(raw)
        self._executions[rec.execution_id.value] = rec
        if rec.idempotency_key:
            self._idempotency[rec.idempotency_key] = rec.execution_id.value

    def ensure_dataset(
        self,
        *,
        dataset_id: DatasetId | None,
        dataset_name: str,
        dataset_description: str | None = None,
        dataset_category: str | None = None,
    ) -> LogicalDatasetRecord:
        """Fetch an existing logical dataset or register a new one."""
        with self._lock:
            if dataset_id is not None and dataset_id.value in self._datasets:
                existing = self._datasets[dataset_id.value]
                return existing
            if dataset_id is None:
                for ds in self._datasets.values():
                    if ds.dataset_name.casefold() == dataset_name.casefold():
                        return ds
            now = utc_now()
            created = LogicalDatasetRecord(
                dataset_id=dataset_id if dataset_id is not None else DatasetId.generate(),
                dataset_name=dataset_name,
                dataset_description=dataset_description,
                dataset_category=dataset_category,
                source_ids=(),
                latest_version=0,
                reporting_periods=(),
                status=DatasetStatus.EMPTY,
                created_at=now,
                updated_at=now,
            )
            self._atomic_write_json(f"datasets/{created.dataset_id.value}.json", created.to_dict())
            self._datasets[created.dataset_id.value] = created
            return created

    def classify_submission(
        self,
        *,
        dataset_id: DatasetId | None,
        original_filename: str,
        sha256: str,
        reporting_period_label: str | None,
        version_intent: VersionIntent,
        parent_source_id: SourceId | None,
        replaces_source_id: SourceId | None,
    ) -> tuple[SourceSubmissionKind, int, SourceId | None, SourceId | None, SourceId | None]:
        """Classify submission against registry history.

        Returns `(submission_kind, source_version, parent_id, replaces_id, duplicate_of_id)`.
        """
        with self._lock:
            # Explicit replacement / correction references must resolve cleanly.
            if replaces_source_id is not None:
                target = self._sources.get(replaces_source_id.value)
                if target is None:
                    raise DataError(
                        f"Replacement target source '{replaces_source_id.value}' not found.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                        customer_message=(
                            "The source version specified for replacement was not found."
                        ),
                    )
                if dataset_id is not None and target.dataset_id != dataset_id:
                    raise DataError(
                        "Replacement target belongs to a different logical dataset.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                        customer_message="Cannot replace a source from a different dataset.",
                    )
                if target.sha256 == sha256:
                    return (
                        SourceSubmissionKind.DUPLICATE_SUBMISSION,
                        target.source_version,
                        None,
                        replaces_source_id,
                        target.source_id,
                    )
                next_ver = self._next_dataset_version(dataset_id, target.source_version)
                return (
                    SourceSubmissionKind.REPLACEMENT,
                    next_ver,
                    target.source_id,
                    replaces_source_id,
                    None,
                )

            if parent_source_id is not None:
                parent = self._sources.get(parent_source_id.value)
                if parent is None:
                    raise DataError(
                        f"Parent source '{parent_source_id.value}' not found.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                        customer_message=(
                            "The parent source specified for correction was not found."
                        ),
                    )
                if dataset_id is not None and parent.dataset_id != dataset_id:
                    raise DataError(
                        "Parent source belongs to a different logical dataset.",
                        code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                        customer_message="Cannot link a correction across different datasets.",
                    )
                if parent.sha256 == sha256:
                    return (
                        SourceSubmissionKind.DUPLICATE_SUBMISSION,
                        parent.source_version,
                        parent_source_id,
                        None,
                        parent.source_id,
                    )
                next_ver = self._next_dataset_version(dataset_id, parent.source_version)
                kind = (
                    SourceSubmissionKind.REPLACEMENT
                    if version_intent is VersionIntent.REPLACE
                    else SourceSubmissionKind.CORRECTION
                )
                rep_id = parent_source_id if kind is SourceSubmissionKind.REPLACEMENT else None
                return kind, next_ver, parent_source_id, rep_id, None

            if version_intent in {VersionIntent.REPLACE, VersionIntent.CORRECT}:
                raise DataError(
                    f"version_intent '{version_intent.value}' requires parent_source_id "
                    "or replaces_source_id.",
                    code=ErrorCode.CONFLICTING_SOURCE_VERSION,
                    customer_message=(
                        "A target source ID is required for replacement or correction."
                    ),
                )

            # Check dataset-scoped duplicates and periods.
            ds_sources: list[ReportingSourceRecord] = []
            if dataset_id is not None:
                ds_sources = [
                    s
                    for s in self._sources.values()
                    if s.dataset_id == dataset_id
                    and s.validation_status in _ACCEPTED_VAL_STATUSES
                ]
                for existing in ds_sources:
                    if existing.sha256 == sha256:
                        return (
                            SourceSubmissionKind.DUPLICATE_SUBMISSION,
                            existing.source_version,
                            None,
                            None,
                            existing.source_id,
                        )
                if not ds_sources:
                    return SourceSubmissionKind.INITIAL, 1, None, None, None

                next_ver = max(s.source_version for s in ds_sources) + 1
                if version_intent is VersionIntent.NEW_PERIOD:
                    return SourceSubmissionKind.NEW_PERIOD, next_ver, None, None, None
                if version_intent is VersionIntent.ADDITIONAL:
                    return SourceSubmissionKind.ADDITIONAL_FILE, next_ver, None, None, None

                existing_periods = {
                    s.business_context.reporting_period.label
                    for s in ds_sources
                    if s.business_context.reporting_period is not None
                }
                if reporting_period_label and reporting_period_label not in existing_periods:
                    return SourceSubmissionKind.NEW_PERIOD, next_ver, None, None, None
                return SourceSubmissionKind.ADDITIONAL_FILE, next_ver, None, None, None

            # No dataset specified: check exact duplicate globally or unrelated same filename.
            for existing in self._sources.values():
                if existing.validation_status in _ACCEPTED_VAL_STATUSES:
                    if existing.sha256 == sha256:
                        return (
                            SourceSubmissionKind.DUPLICATE_SUBMISSION,
                            existing.source_version,
                            None,
                            None,
                            existing.source_id,
                        )
            for existing in self._sources.values():
                if (
                    existing.original_filename.casefold() == original_filename.casefold()
                    and existing.sha256 != sha256
                ):
                    return SourceSubmissionKind.UNRELATED_SAME_FILENAME, 1, None, None, None
            return SourceSubmissionKind.INITIAL, 1, None, None, None

    def _next_dataset_version(self, dataset_id: DatasetId | None, fallback: int) -> int:
        if dataset_id is not None and dataset_id.value in self._datasets:
            ds = self._datasets[dataset_id.value]
            return max(ds.latest_version, fallback) + 1
        return fallback + 1

    def register_source(self, record: ReportingSourceRecord) -> ReportingSourceRecord:
        """Persist source record and update parent/dataset links without mutating history."""
        with self._lock:
            self._atomic_write_json(
                f"sources/{record.source_id.value}.json", record.to_storage_dict()
            )
            self._sources[record.source_id.value] = record

            # Mark explicitly replaced source as SUPERSEDED (original bytes & history stay intact).
            if (
                record.replaces_source_id is not None
                and record.submission_kind is SourceSubmissionKind.REPLACEMENT
                and record.validation_status in _ACCEPTED_VAL_STATUSES
            ):
                prior = self._sources.get(record.replaces_source_id.value)
                if (
                    prior is not None
                    and prior.processing_status is not SourceProcessingStatus.EXPIRED
                ):
                    updated_prior = replace(
                        prior, processing_status=SourceProcessingStatus.SUPERSEDED
                    )
                    self._atomic_write_json(
                        f"sources/{updated_prior.source_id.value}.json",
                        updated_prior.to_storage_dict(),
                    )
                    self._sources[updated_prior.source_id.value] = updated_prior

            if record.dataset_id is not None and record.dataset_id.value in self._datasets:
                ds = self._datasets[record.dataset_id.value]
                new_ids = (
                    ds.source_ids
                    if record.source_id in ds.source_ids
                    else (*ds.source_ids, record.source_id)
                )
                periods = list(ds.reporting_periods)
                if record.business_context.reporting_period is not None:
                    label = record.business_context.reporting_period.label
                    if label not in periods:
                        periods.append(label)
                accepted_any = any(
                    self._sources[sid.value].validation_status in _ACCEPTED_VAL_STATUSES
                    for sid in new_ids
                    if sid.value in self._sources
                )
                rejected_any = any(
                    self._sources[sid.value].validation_status
                    in {
                        SourceValidationStatus.REJECTED,
                        SourceValidationStatus.QUARANTINED,
                        SourceValidationStatus.PROCESSING_FAILED,
                    }
                    for sid in new_ids
                    if sid.value in self._sources
                )
                if accepted_any and rejected_any:
                    status = DatasetStatus.PARTIAL
                elif accepted_any:
                    status = DatasetStatus.ACTIVE
                else:
                    status = ds.status
                updated_ds = replace(
                    ds,
                    source_ids=new_ids,
                    latest_version=(
                        max(ds.latest_version, record.source_version)
                        if record.validation_status in _ACCEPTED_VAL_STATUSES
                        else ds.latest_version
                    ),
                    reporting_periods=tuple(periods),
                    status=status,
                    updated_at=utc_now(),
                )
                self._atomic_write_json(
                    f"datasets/{updated_ds.dataset_id.value}.json", updated_ds.to_dict()
                )
                self._datasets[updated_ds.dataset_id.value] = updated_ds
            return record

    def save_execution(self, execution: ReportingIngestionExecution) -> None:
        with self._lock:
            self._atomic_write_json(
                f"executions/{execution.execution_id.value}.json", execution.to_dict()
            )
            self._executions[execution.execution_id.value] = execution
            if execution.idempotency_key:
                self._idempotency[execution.idempotency_key] = execution.execution_id.value

    def find_execution_by_idempotency_key(
        self, key: str
    ) -> ReportingIngestionExecution | None:
        with self._lock:
            eid = self._idempotency.get(key)
            if eid is None:
                return None
            return self._executions.get(eid)

    def get_source(self, source_id: SourceId) -> ReportingSourceRecord:
        with self._lock:
            rec = self._sources.get(source_id.value)
            if rec is None:
                raise DataError(
                    f"Reporting source '{source_id.value}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                    customer_message="The requested reporting source was not found.",
                )
            return rec

    def list_sources(
        self, *, dataset_id: DatasetId | None = None
    ) -> tuple[ReportingSourceRecord, ...]:
        with self._lock:
            items = list(self._sources.values())
            if dataset_id is not None:
                items = [s for s in items if s.dataset_id == dataset_id]
            return tuple(sorted(items, key=lambda s: (s.ingested_at, s.source_id.value)))

    def get_dataset(self, dataset_id: DatasetId) -> LogicalDatasetRecord:
        with self._lock:
            rec = self._datasets.get(dataset_id.value)
            if rec is None:
                raise DataError(
                    f"Logical dataset '{dataset_id.value}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                    customer_message="The requested reporting dataset was not found.",
                )
            return rec

    def list_datasets(self) -> tuple[LogicalDatasetRecord, ...]:
        with self._lock:
            return tuple(
                sorted(self._datasets.values(), key=lambda d: (d.created_at, d.dataset_id.value))
            )

    def get_version_history(self, source_id: SourceId) -> tuple[ReportingSourceRecord, ...]:
        """Return ordered lineage chain walking back through parent/replaces references."""
        with self._lock:
            chain: list[ReportingSourceRecord] = []
            seen: set[str] = set()
            current: SourceId | None = source_id
            while current is not None and current.value not in seen:
                seen.add(current.value)
                rec = self._sources.get(current.value)
                if rec is None:
                    break
                chain.append(rec)
                current = rec.parent_source_id or rec.replaces_source_id
            return tuple(reversed(chain))

    def create_snapshot(
        self,
        *,
        job_id: Any,
        execution_id: ExecutionId,
        source_ids: tuple[SourceId, ...],
        description: str | None = None,
    ) -> SourceSnapshot:
        """Create and persist an immutable snapshot referencing exact accepted source versions."""
        with self._lock:
            members: list[SourceSnapshotMember] = []
            for sid in source_ids:
                src = self.get_source(sid)
                if src.storage_key is None or src.sha256 is None:
                    continue
                if src.validation_status not in _ACCEPTED_VAL_STATUSES:
                    continue
                members.append(
                    SourceSnapshotMember(
                        source_id=src.source_id,
                        dataset_id=src.dataset_id,
                        source_version=src.source_version,
                        detected_format=src.detected_format,
                        sha256=src.sha256,
                        storage_key=src.storage_key,
                        reporting_period_label=(
                            src.business_context.reporting_period.label
                            if src.business_context.reporting_period is not None
                            else None
                        ),
                    )
                )
            snapshot = SourceSnapshot.create(
                job_id=job_id,
                execution_id=execution_id,
                members=tuple(members),
                description=description,
            )
            self._atomic_write_json(
                f"snapshots/{snapshot.snapshot_id.value}.json", snapshot.to_storage_dict()
            )
            self._snapshots[snapshot.snapshot_id.value] = snapshot
            return snapshot

    def get_snapshot(self, snapshot_id: SnapshotId) -> SourceSnapshot:
        with self._lock:
            snap = self._snapshots.get(snapshot_id.value)
            if snap is None:
                raise DataError(
                    f"Source snapshot '{snapshot_id.value}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                    customer_message="The requested source snapshot was not found.",
                )
            return snap

    def get_execution(self, execution_id: ExecutionId) -> ReportingIngestionExecution:
        with self._lock:
            rec = self._executions.get(execution_id.value)
            if rec is None:
                raise DataError(
                    f"Execution '{execution_id.value}' not found.",
                    code=ErrorCode.SOURCE_NOT_FOUND,
                    customer_message="The requested ingestion execution was not found.",
                )
            return rec

    def _assert_storage_owner(
        self,
        storage: LocalStorageBackend | TenantScopedStorageBackend,
        *,
        storage_key: str | None = None,
    ) -> TenantScopedStorageBackend:
        if not isinstance(storage, TenantScopedStorageBackend):
            raise SecurityError(
                "TenantScopedStorageBackend matching registry context is required.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        assert_registry_context_match(
            self._context, storage.context, label="ReportingSourceRegistry"
        )
        if storage.root_dir.is_symlink() or storage.tenant_root_dir.is_symlink():
            raise SecurityError(
                "Storage root must not be a symlink.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
        if storage_key is not None and not is_key_owned_by_tenant(
            storage_key, self._context.tenant_id
        ):
            raise SecurityError(
                "Cross-tenant or unscoped storage key denied.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        return storage

    def verify_source_integrity(
        self,
        source_id: SourceId,
        storage: LocalStorageBackend | TenantScopedStorageBackend,
        *,
        raise_on_mismatch: bool = False,
    ) -> SourceIntegrityCheck:
        """Re-hash stored source bytes and verify match against recorded SHA-256."""
        scoped = self._assert_storage_owner(storage)
        src = self.get_source(source_id)
        if src.storage_key is None or src.sha256 is None:
            result = SourceIntegrityCheck(
                source_id=src.source_id,
                expected_sha256=src.sha256,
                actual_sha256=None,
                intact=False,
                reason="Source has no staged content reference or expected checksum.",
            )
            if raise_on_mismatch:
                raise SecurityError(
                    result.reason,
                    code=ErrorCode.SOURCE_INTEGRITY_FAILED,
                    customer_message="Source integrity verification failed.",
                )
            return result

        self._assert_storage_owner(scoped, storage_key=src.storage_key)
        try:
            path = scoped.resolve_internal_path(src.storage_key)
            actual, _size = compute_sha256_file(path)
        except (InfrastructureError, OSError) as exc:
            result = SourceIntegrityCheck(
                source_id=src.source_id,
                expected_sha256=src.sha256,
                actual_sha256=None,
                intact=False,
                reason=f"Stored source object unreadable or missing: {type(exc).__name__}",
            )
            if raise_on_mismatch:
                raise SecurityError(
                    result.reason,
                    code=ErrorCode.SOURCE_INTEGRITY_FAILED,
                    customer_message="Stored source file is missing or unreadable.",
                ) from exc
            return result

        intact = actual == src.sha256
        result = SourceIntegrityCheck(
            source_id=src.source_id,
            expected_sha256=src.sha256,
            actual_sha256=actual,
            intact=intact,
            reason="SHA-256 verified." if intact else "SHA-256 checksum mismatch detected.",
        )
        if not intact and raise_on_mismatch:
            raise SecurityError(
                result.reason,
                code=ErrorCode.HASH_MISMATCH,
                customer_message="Source content failed checksum integrity verification.",
                details={"source_id": src.source_id.value},
            )
        return result

    def verify_snapshot_integrity(
        self,
        snapshot_id: SnapshotId,
        storage: LocalStorageBackend | TenantScopedStorageBackend,
    ) -> tuple[SourceIntegrityCheck, ...]:
        """Verify every member of an immutable snapshot against its pinned SHA-256."""
        scoped = self._assert_storage_owner(storage)
        snap = self.get_snapshot(snapshot_id)
        checks: list[SourceIntegrityCheck] = []
        for member in snap.members:
            self._assert_storage_owner(scoped, storage_key=member.storage_key)
            try:
                path = scoped.resolve_internal_path(member.storage_key)
                actual, _size = compute_sha256_file(path)
                intact = actual == member.sha256
                checks.append(
                    SourceIntegrityCheck(
                        source_id=member.source_id,
                        expected_sha256=member.sha256,
                        actual_sha256=actual,
                        intact=intact,
                        reason=(
                            "SHA-256 verified." if intact else "SHA-256 checksum mismatch detected."
                        ),
                    )
                )
            except (InfrastructureError, OSError) as exc:
                checks.append(
                    SourceIntegrityCheck(
                        source_id=member.source_id,
                        expected_sha256=member.sha256,
                        actual_sha256=None,
                        intact=False,
                        reason=f"Snapshot member missing or unreadable: {type(exc).__name__}",
                    )
                )
        return tuple(checks)

    def cleanup_expired_sources(
        self,
        storage: LocalStorageBackend | TenantScopedStorageBackend,
        *,
        as_of: datetime | None = None,
    ) -> tuple[SourceId, ...]:
        """Safely delete stored bytes of expired sources while keeping audit records."""
        scoped = self._assert_storage_owner(storage)
        cutoff = as_of if as_of is not None else utc_now()
        cleaned: list[SourceId] = []
        with self._lock:
            for sid, src in list(self._sources.items()):
                if src.retention_until is None or src.retention_until > cutoff:
                    continue
                if src.processing_status is SourceProcessingStatus.EXPIRED:
                    continue
                if src.storage_key is not None:
                    self._assert_storage_owner(scoped, storage_key=src.storage_key)
                    scoped.delete_object(src.storage_key)
                if src.quarantine_storage_key is not None:
                    self._assert_storage_owner(scoped, storage_key=src.quarantine_storage_key)
                    scoped.delete_object(src.quarantine_storage_key)
                expired = replace(
                    src,
                    storage_key=None,
                    quarantine_storage_key=None,
                    processing_status=SourceProcessingStatus.EXPIRED,
                )
                self._atomic_write_json(f"sources/{sid}.json", expired.to_storage_dict())
                self._sources[sid] = expired
                cleaned.append(src.source_id)
        return tuple(cleaned)
