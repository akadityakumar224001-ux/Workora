"""Thread-safe document metadata and audit store for DEX-1 (no document content)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, InfrastructureError
from workora_engine.core.models import utc_now
from workora_engine.core.security import resolve_safe_path, validate_identifier
from workora_engine.services.document_extraction.models import (
    DocumentMetadata,
    DocumentValidationStatus,
    validate_document_id,
)
from workora_engine.storage.tenant import (
    HydrationStatus,
    TenantExecutionContext,
    log_degraded_hydration,
    resolve_tenant_registry_root,
)

_ELIGIBLE_INDEX_STATUSES = frozenset(
    {
        DocumentValidationStatus.ACCEPTED.value,
        DocumentValidationStatus.ACCEPTED_WITH_WARNINGS.value,
    }
)


class DocumentMetadataStore:
    """Atomic JSON-backed (or in-memory) document metadata, duplicate index, and audit log.

    Follows the same `0o700`/`0o600` atomic temp-file replacement pattern as shared
    `LocalMetadataStore`. Never persists raw document bytes or extracted text.
    """

    def __init__(
        self,
        persist_dir: Path | None = None,
        *,
        context: TenantExecutionContext,
    ) -> None:
        self._lock = threading.RLock()
        self._docs: dict[str, dict[str, Any]] = {}
        self._audit: dict[str, list[dict[str, Any]]] = {}
        self._quarantine: dict[str, dict[str, Any]] = {}
        self._by_sha256: dict[str, list[str]] = {}
        self._by_filename: dict[str, list[str]] = {}
        self._hydration_status = HydrationStatus()
        self._context, self._persist_root = resolve_tenant_registry_root(
            persist_dir, context, label="DocumentMetadataStore"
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
                mode="wb", dir=target.parent, prefix=".docmeta_", delete=False
            ) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(encoded)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            tmp_path = None
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise InfrastructureError(
                f"Failed to persist document metadata: {type(exc).__name__}",
                code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
                details={"os_errno": exc.errno},
            ) from exc

    def _index_record(self, doc_id: str, record: dict[str, Any]) -> None:
        if record.get("status") not in _ELIGIBLE_INDEX_STATUSES:
            return
        sha = record.get("sha256")
        if isinstance(sha, str) and len(sha) == 64:
            bucket = self._by_sha256.setdefault(sha, [])
            if doc_id not in bucket:
                bucket.append(doc_id)
        name = record.get("original_filename")
        if isinstance(name, str) and name.strip():
            key = name.casefold()
            nbucket = self._by_filename.setdefault(key, [])
            if doc_id not in nbucket:
                nbucket.append(doc_id)

    def _load_from_disk(self) -> None:
        if self._persist_root is None:
            return
        loaded = 0
        malformed = 0
        quarantined = 0
        persistence_errors = 0
        docs_dir = self._persist_root / "docs"
        if docs_dir.exists():
            for path in sorted(docs_dir.rglob("*.json")):
                if path.is_symlink():
                    quarantined += 1
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except OSError:
                    persistence_errors += 1
                    continue
                except ValueError:
                    malformed += 1
                    continue
                if isinstance(raw, dict) and isinstance(raw.get("document_id"), str):
                    doc_id = raw["document_id"]
                    self._docs[doc_id] = raw
                    self._index_record(doc_id, raw)
                    loaded += 1
                else:
                    malformed += 1

        audit_dir = self._persist_root / "audit"
        if audit_dir.exists():
            for path in sorted(audit_dir.rglob("*.json")):
                if path.is_symlink():
                    quarantined += 1
                    continue
                try:
                    raw_a = json.loads(path.read_text(encoding="utf-8"))
                except OSError:
                    persistence_errors += 1
                    continue
                except ValueError:
                    malformed += 1
                    continue
                if isinstance(raw_a, list):
                    self._audit[path.stem] = raw_a
                    loaded += 1
                else:
                    malformed += 1

        q_dir = self._persist_root / "quarantine_records"
        if q_dir.exists():
            for path in sorted(q_dir.rglob("*.json")):
                if path.is_symlink():
                    quarantined += 1
                    continue
                try:
                    raw_q = json.loads(path.read_text(encoding="utf-8"))
                except OSError:
                    persistence_errors += 1
                    continue
                except ValueError:
                    malformed += 1
                    continue
                if isinstance(raw_q, dict) and isinstance(raw_q.get("document_id"), str):
                    self._quarantine[raw_q["document_id"]] = raw_q
                    loaded += 1
                else:
                    malformed += 1
        self._hydration_status = HydrationStatus(
            loaded_count=loaded,
            skipped_malformed_count=malformed,
            quarantined_mismatched_count=quarantined,
            persistence_error_count=persistence_errors,
        )
        log_degraded_hydration("document_extraction.metadata_store", self._hydration_status)

    def save_document(self, metadata: DocumentMetadata) -> None:
        """Persist document metadata and update eligible duplicate-detection indexes."""
        validate_document_id(metadata.document_id)
        safe_job = validate_identifier(metadata.job_id.value, label="job_id")
        record = metadata.to_internal_dict()
        with self._lock:
            self._atomic_write_json(f"docs/{safe_job}/{metadata.document_id}.json", record)
            self._docs[metadata.document_id] = record
            self._index_record(metadata.document_id, record)

    def get_document(self, document_id: str) -> dict[str, Any] | None:
        """Return internal metadata snapshot for one document ID."""
        validate_document_id(document_id)
        with self._lock:
            item = self._docs.get(document_id)
            return dict(item) if item is not None else None

    def record_audit_event(
        self,
        job_id: str,
        document_id: str,
        event: str,
        *,
        from_status: str | None = None,
        to_status: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Append an auditable lifecycle or security event without document content."""
        safe_job = validate_identifier(job_id, label="job_id")
        validate_document_id(document_id)
        entry: dict[str, Any] = {
            "timestamp": utc_now().isoformat(),
            "document_id": document_id,
            "job_id": safe_job,
            "event": event,
            "from_status": from_status,
            "to_status": to_status,
            "details": dict(details) if details is not None else {},
        }
        with self._lock:
            history = list(self._audit.get(document_id, ()))
            history.append(entry)
            self._atomic_write_json(f"audit/{safe_job}/{document_id}.json", history)
            self._audit[document_id] = history

    def get_audit_trail(self, document_id: str) -> tuple[dict[str, Any], ...]:
        """Return chronological audit entries for one document ID."""
        validate_document_id(document_id)
        with self._lock:
            return tuple(dict(item) for item in self._audit.get(document_id, ()))

    def record_quarantine(
        self,
        *,
        job_id: str,
        document_id: str,
        reason: str,
        error_codes: tuple[str, ...],
        quarantine_key: str | None,
        sha256: str | None,
        original_filename: str | None,
    ) -> None:
        """Persist quarantine metadata (never document content)."""
        safe_job = validate_identifier(job_id, label="job_id")
        validate_document_id(document_id)
        payload: dict[str, Any] = {
            "document_id": document_id,
            "job_id": safe_job,
            "reason": reason,
            "error_codes": list(error_codes),
            "quarantine_key": quarantine_key,
            "sha256": sha256,
            "original_filename": original_filename,
            "quarantined_at": utc_now().isoformat(),
        }
        with self._lock:
            self._atomic_write_json(
                f"quarantine_records/{safe_job}/{document_id}.json", payload
            )
            self._quarantine[document_id] = payload

    def get_quarantine_record(self, document_id: str) -> dict[str, Any] | None:
        """Return quarantine metadata for one document ID."""
        validate_document_id(document_id)
        with self._lock:
            item = self._quarantine.get(document_id)
            return dict(item) if item is not None else None

    def find_by_sha256(self, sha256_hex: str) -> tuple[dict[str, Any], ...]:
        """Find previously accepted/eligible documents matching a SHA-256 digest."""
        with self._lock:
            ids = self._by_sha256.get(sha256_hex, ())
            return tuple(dict(self._docs[doc_id]) for doc_id in ids if doc_id in self._docs)

    def find_by_filename(self, normalized_filename: str) -> tuple[dict[str, Any], ...]:
        """Find previously accepted/eligible documents matching a casefolded filename."""
        key = normalized_filename.casefold()
        with self._lock:
            ids = self._by_filename.get(key, ())
            return tuple(dict(self._docs[doc_id]) for doc_id in ids if doc_id in self._docs)

    def list_documents(self, *, job_id: str | None = None) -> tuple[dict[str, Any], ...]:
        """List persisted documents, optionally filtered by job_id."""
        with self._lock:
            items = list(self._docs.values())
            if job_id is not None:
                items = [item for item in items if item.get("job_id") == job_id]
            return tuple(
                dict(item)
                for item in sorted(
                    items,
                    key=lambda d: (str(d.get("ingested_at", "")), str(d.get("document_id", ""))),
                )
            )
