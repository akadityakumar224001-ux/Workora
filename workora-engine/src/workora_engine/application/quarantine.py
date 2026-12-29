"""Internal secure-intake foundation; not an upload API or engine-input publisher."""

from __future__ import annotations

import hashlib
import math
import os
import re
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO, Protocol

from workora_engine.application.domain import (
    MembershipCapability,
    QuarantineUpload,
    QuarantineUploadStatus,
    new_id,
    utc_now,
)
from workora_engine.application.identity import (
    AuthenticatedPrincipal,
    AuthorizationDeniedError,
    AuthorizedTenantAccess,
    MembershipService,
)
from workora_engine.application.persistence import (
    BusinessStore,
    InvalidStateTransitionError,
)
from workora_engine.core.config import LimitsConfig
from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    InputError,
    SecurityError,
)
from workora_engine.core.security import sanitize_filename
from workora_engine.ingestion.detector import detect_document_format, detect_file_format
from workora_engine.storage.tenant import TenantExecutionContext, assert_registry_context_match
from workora_engine.storage.tenant_local import TenantScopedStorageBackend

_ALLOWED_EXTENSIONS = frozenset({".csv", ".xlsx", ".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff"})
_SAFE_REASON_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


@dataclass(frozen=True, slots=True)
class QuarantinePolicy:
    """Explicit per-deployment limits; no upload or retention defaults are selected here."""

    max_file_bytes: int
    max_quarantine_bytes: int
    quarantine_ttl_seconds: int
    retention_policy_version: str
    scan_timeout_seconds: float
    archive_limits: LimitsConfig

    def __post_init__(self) -> None:
        for name, value in (
            ("max_file_bytes", self.max_file_bytes),
            ("max_quarantine_bytes", self.max_quarantine_bytes),
            ("quarantine_ttl_seconds", self.quarantine_ttl_seconds),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer.")
        if self.max_quarantine_bytes < self.max_file_bytes:
            raise ValueError("max_quarantine_bytes cannot be smaller than max_file_bytes.")
        if self.max_file_bytes > self.archive_limits.max_file_size_bytes:
            raise ValueError("max_file_bytes cannot exceed the configured archive file limit.")
        if (
            isinstance(self.scan_timeout_seconds, bool)
            or not isinstance(self.scan_timeout_seconds, (int, float))
            or not math.isfinite(self.scan_timeout_seconds)
            or self.scan_timeout_seconds <= 0
        ):
            raise ValueError("scan_timeout_seconds must be finite and positive.")
        if (
            not isinstance(self.retention_policy_version, str)
            or not self.retention_policy_version.strip()
            or len(self.retention_policy_version) > 96
            or "\x00" in self.retention_policy_version
        ):
            raise ValueError("retention_policy_version must be bounded non-empty text.")


class MalwareScanStatus(StrEnum):
    CLEAN = "CLEAN"
    INFECTED = "INFECTED"
    UNSUPPORTED = "UNSUPPORTED"
    TIMEOUT = "TIMEOUT"
    UNAVAILABLE = "UNAVAILABLE"
    ERROR = "ERROR"
    INVALID_RESULT = "INVALID_RESULT"


@dataclass(frozen=True, slots=True)
class MalwareScanResult:
    """Minimal scanner result; raw process output and customer content are not accepted."""

    status: MalwareScanStatus
    scanned_sha256: str | None = None
    scanned_size_bytes: int | None = None
    scanner_name: str | None = None
    scanner_version: str | None = None
    signature_version: str | None = None
    reason_code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, MalwareScanStatus):
            raise ValueError("status must be a MalwareScanStatus.")
        if self.scanned_sha256 is not None and not re.fullmatch(
            r"[0-9a-f]{64}", self.scanned_sha256
        ):
            raise ValueError("scanned_sha256 must be a lowercase SHA-256 digest.")
        if self.scanned_size_bytes is not None and (
            not isinstance(self.scanned_size_bytes, int)
            or isinstance(self.scanned_size_bytes, bool)
            or self.scanned_size_bytes < 0
        ):
            raise ValueError("scanned_size_bytes must be a non-negative integer.")
        for name, value in (
            ("scanner_name", self.scanner_name),
            ("scanner_version", self.scanner_version),
            ("signature_version", self.signature_version),
        ):
            if value is not None and (
                not isinstance(value, str)
                or not value.strip()
                or len(value) > 128
                or "\x00" in value
            ):
                raise ValueError(f"{name} must be bounded non-empty text.")
        if self.reason_code is not None and not _SAFE_REASON_RE.fullmatch(self.reason_code):
            raise ValueError("reason_code must be a bounded safe reason code.")
        if self.status is MalwareScanStatus.CLEAN and any(
            value is None
            for value in (
                self.scanned_sha256,
                self.scanned_size_bytes,
                self.scanner_name,
                self.scanner_version,
                self.signature_version,
            )
        ):
            raise ValueError("A clean result must include content and scanner version metadata.")


class MalwareScanner(Protocol):
    """Injected local scanner boundary; no production scanner is configured in P1.9.5."""

    def scan(
        self,
        content: BinaryIO,
        *,
        expected_sha256: str,
        expected_size_bytes: int,
        timeout_seconds: float,
    ) -> object: ...


class QuarantineService:
    """Internal quarantine operations. This class is not wired to a route or CLI."""

    def __init__(
        self,
        store: BusinessStore,
        memberships: MembershipService,
        storage: TenantScopedStorageBackend,
        policy: QuarantinePolicy,
        *,
        scanner: MalwareScanner | None = None,
    ) -> None:
        if memberships._store is not store:
            raise ValueError("Quarantine and membership services must share one BusinessStore.")
        self._store = store
        self._memberships = memberships
        self._storage = storage
        self._policy = policy
        self._scanner = scanner

    def receive(
        self,
        stream: BinaryIO,
        *,
        original_filename: str,
        request_id: str,
        principal: AuthenticatedPrincipal,
        correlation_id: str,
    ) -> QuarantineUpload:
        access, context = self._require_access(principal)
        safe_filename = sanitize_filename(original_filename)
        extension = Path(safe_filename).suffix.lower()
        if extension not in _ALLOWED_EXTENSIONS:
            raise InputError(
                "File extension is not supported by the controlled intake foundation.",
                code=ErrorCode.UNSUPPORTED_FORMAT,
                customer_message="This file type is not supported.",
            )

        created_at = utc_now()
        upload_id = new_id("upl")
        upload = QuarantineUpload(
            upload_id=upload_id,
            org_id=access.org_id,
            request_id=request_id,
            storage_ref=upload_id,
            declared_extension=extension,
            status=QuarantineUploadStatus.RECEIVING,
            created_at=created_at,
            updated_at=created_at,
            expires_at=created_at + timedelta(seconds=self._policy.quarantine_ttl_seconds),
            retention_policy_version=self._policy.retention_policy_version,
        )
        self._store.create_quarantine_upload(
            upload,
            actor_ref=access.user_id,
            correlation_id=correlation_id,
        )

        try:
            _tenant_storage_key, staged_sha256, staged_size = self._storage.stage_quarantine_stream(
                upload_id,
                stream,
                max_file_bytes=self._policy.max_file_bytes,
                max_quarantine_bytes=self._policy.max_quarantine_bytes,
            )
        except InputError as exc:
            size_bytes = exc.details.get("size_bytes", 0) if exc.details else 0
            self._store.fail_quarantine_validation(
                access.org_id,
                upload_id,
                expected_version=upload.version,
                failure_code=exc.code.value,
                size_bytes=size_bytes if isinstance(size_bytes, int) else 0,
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )
            raise
        except InfrastructureError:
            self._store.mark_quarantine_recovery_required(
                access.org_id,
                upload_id,
                expected_version=upload.version,
                failure_code="STORAGE_FAILURE",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )
            raise
        except SecurityError:
            self._store.mark_quarantine_recovery_required(
                access.org_id,
                upload_id,
                expected_version=upload.version,
                failure_code="QUARANTINE_BOUNDARY_FAILURE",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )
            raise

        try:
            quarantine_path = self._storage.quarantine_path(upload_id)
            actual_sha256, actual_size = self._hash_quarantine_object(upload_id)
        except (InfrastructureError, InputError, OSError, SecurityError):
            self._store.mark_quarantine_recovery_required(
                access.org_id,
                upload_id,
                expected_version=upload.version,
                failure_code="QUARANTINE_VALIDATION_UNAVAILABLE",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )
            raise
        if staged_sha256 != actual_sha256 or staged_size != actual_size or actual_sha256 is None:
            self._store.mark_quarantine_recovery_required(
                access.org_id,
                upload_id,
                expected_version=upload.version,
                failure_code="CONTENT_INTEGRITY_MISMATCH",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )
            raise SecurityError(
                "Quarantine content changed during controlled intake.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="The file could not be accepted safely.",
            )

        try:
            detected_format = self._detect_format(quarantine_path, safe_filename, extension)
        except (InputError, SecurityError) as exc:
            self._store.fail_quarantine_validation(
                access.org_id,
                upload_id,
                expected_version=upload.version,
                failure_code=exc.code.value,
                size_bytes=actual_size,
                sha256=actual_sha256,
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )
            raise
        except (InfrastructureError, OSError):
            self._store.mark_quarantine_recovery_required(
                access.org_id,
                upload_id,
                expected_version=upload.version,
                failure_code="QUARANTINE_VALIDATION_UNAVAILABLE",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )
            raise

        try:
            final_sha256, final_size = self._hash_quarantine_object(upload_id)
        except (InfrastructureError, InputError, OSError, SecurityError):
            self._store.mark_quarantine_recovery_required(
                access.org_id,
                upload_id,
                expected_version=upload.version,
                failure_code="QUARANTINE_VALIDATION_UNAVAILABLE",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )
            raise
        if final_sha256 != actual_sha256 or final_size != actual_size:
            self._store.mark_quarantine_recovery_required(
                access.org_id,
                upload_id,
                expected_version=upload.version,
                failure_code="CONTENT_INTEGRITY_MISMATCH",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )
            raise SecurityError(
                "Quarantine content changed during validation.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="The file could not be accepted safely.",
            )

        result = self._store.complete_quarantine_upload(
            access.org_id,
            upload_id,
            expected_version=upload.version,
            size_bytes=actual_size,
            sha256=actual_sha256,
            detected_format=detected_format,
            actor_ref=access.user_id,
            correlation_id=correlation_id,
        )
        if result.status is QuarantineUploadStatus.REJECTED:
            try:
                removed = self._storage.delete_quarantine_object(upload_id)
                if not removed:
                    raise InfrastructureError(
                        "Duplicate quarantine object was unexpectedly missing.",
                        code=ErrorCode.STORAGE_UNAVAILABLE,
                    )
            except (InfrastructureError, SecurityError):
                self._store.mark_quarantine_recovery_required(
                    access.org_id,
                    upload_id,
                    expected_version=result.version,
                    failure_code="DUPLICATE_CLEANUP_FAILURE",
                    actor_ref=access.user_id,
                    correlation_id=correlation_id,
                )
                raise
        self._require_access(principal, expected_context=context)
        return result

    def scan(
        self,
        upload_id: str,
        *,
        principal: AuthenticatedPrincipal,
        correlation_id: str,
    ) -> QuarantineUpload:
        access, context = self._require_access(principal)
        with self._storage.quarantine_lifecycle_lock(upload_id):
            return self._scan_locked(
                upload_id,
                access=access,
                principal=principal,
                context=context,
                correlation_id=correlation_id,
            )

    def _scan_locked(
        self,
        upload_id: str,
        *,
        access: AuthorizedTenantAccess,
        principal: AuthenticatedPrincipal,
        context: TenantExecutionContext,
        correlation_id: str,
    ) -> QuarantineUpload:
        upload = self._store.get_quarantine_upload(access.org_id, upload_id)
        if upload.status not in {
            QuarantineUploadStatus.SCAN_PENDING,
            QuarantineUploadStatus.SCAN_FAILED,
        }:
            raise InvalidStateTransitionError(
                "Only pending or failed quarantine uploads may be scanned."
            )
        scanning = self._store.start_quarantine_scan(
            access.org_id,
            upload_id,
            expected_version=upload.version,
            actor_ref=access.user_id,
            correlation_id=correlation_id,
        )
        if self._scanner is None:
            return self._store.finish_quarantine_scan(
                access.org_id,
                upload_id,
                expected_version=scanning.version,
                target=QuarantineUploadStatus.SCAN_FAILED,
                failure_code="SCANNER_UNAVAILABLE",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )

        try:
            with self._storage.open_quarantine_stream(upload_id) as content:
                before = os.fstat(content.fileno())
                before_sha256, before_size = self._hash_stream(content)
                if before_sha256 != scanning.sha256 or before_size != scanning.size_bytes:
                    return self._store.mark_quarantine_recovery_required(
                        access.org_id,
                        upload_id,
                        expected_version=scanning.version,
                        failure_code="CONTENT_INTEGRITY_MISMATCH",
                        actor_ref=access.user_id,
                        correlation_id=correlation_id,
                    )
                content.seek(0)
                try:
                    scan_result = self._scanner.scan(
                        content,
                        expected_sha256=scanning.sha256 or "",
                        expected_size_bytes=scanning.size_bytes,
                        timeout_seconds=self._policy.scan_timeout_seconds,
                    )
                except TimeoutError:
                    return self._store.finish_quarantine_scan(
                        access.org_id,
                        upload_id,
                        expected_version=scanning.version,
                        target=QuarantineUploadStatus.SCAN_FAILED,
                        failure_code="SCAN_TIMEOUT",
                        actor_ref=access.user_id,
                        correlation_id=correlation_id,
                    )
                except OSError:
                    return self._store.finish_quarantine_scan(
                        access.org_id,
                        upload_id,
                        expected_version=scanning.version,
                        target=QuarantineUploadStatus.SCAN_FAILED,
                        failure_code="SCANNER_UNAVAILABLE",
                        actor_ref=access.user_id,
                        correlation_id=correlation_id,
                    )

                after = os.fstat(content.fileno())
                content.seek(0)
                after_sha256, after_size = self._hash_stream(content)
        except (InputError, OSError, SecurityError):
            return self._store.mark_quarantine_recovery_required(
                access.org_id,
                upload_id,
                expected_version=scanning.version,
                failure_code="QUARANTINE_OBJECT_UNAVAILABLE",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )

        try:
            with self._storage.open_quarantine_stream(upload_id) as current_object:
                current_path_stat = os.fstat(current_object.fileno())
                current_sha256, current_size = self._hash_stream(current_object)
        except (OSError, SecurityError):
            return self._store.mark_quarantine_recovery_required(
                access.org_id,
                upload_id,
                expected_version=scanning.version,
                failure_code="QUARANTINE_OBJECT_REPLACED",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )

        if (
            before.st_dev != after.st_dev
            or before.st_ino != after.st_ino
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or after_sha256 != scanning.sha256
            or after_size != scanning.size_bytes
            or current_path_stat.st_dev != before.st_dev
            or current_path_stat.st_ino != before.st_ino
            or current_path_stat.st_size != before.st_size
            or current_path_stat.st_mtime_ns != before.st_mtime_ns
            or current_sha256 != scanning.sha256
            or current_size != scanning.size_bytes
        ):
            return self._store.mark_quarantine_recovery_required(
                access.org_id,
                upload_id,
                expected_version=scanning.version,
                failure_code="CONTENT_INTEGRITY_MISMATCH",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )
        if not isinstance(scan_result, MalwareScanResult):
            return self._store.finish_quarantine_scan(
                access.org_id,
                upload_id,
                expected_version=scanning.version,
                target=QuarantineUploadStatus.SCAN_FAILED,
                failure_code="INVALID_SCAN_RESULT",
                actor_ref=access.user_id,
                correlation_id=correlation_id,
            )

        target, failure_code = self._scan_state(scan_result, scanning)
        if target is QuarantineUploadStatus.SCAN_CLEAN and (
            scan_result.scanned_sha256 != scanning.sha256
            or scan_result.scanned_size_bytes != scanning.size_bytes
        ):
            target, failure_code = (
                QuarantineUploadStatus.SCAN_FAILED,
                "INVALID_SCAN_RESULT",
            )
        result = self._store.finish_quarantine_scan(
            access.org_id,
            upload_id,
            expected_version=scanning.version,
            target=target,
            failure_code=failure_code,
            scanner_name=scan_result.scanner_name,
            scanner_version=scan_result.scanner_version,
            signature_version=scan_result.signature_version,
            scanned_sha256=scan_result.scanned_sha256,
            scanned_size_bytes=scan_result.scanned_size_bytes,
            actor_ref=access.user_id,
            correlation_id=correlation_id,
        )
        self._require_access(principal, expected_context=context)
        return result

    def _require_access(
        self,
        principal: AuthenticatedPrincipal,
        *,
        expected_context: TenantExecutionContext | None = None,
    ) -> tuple[AuthorizedTenantAccess, TenantExecutionContext]:
        if not isinstance(principal, AuthenticatedPrincipal):
            raise AuthorizationDeniedError()
        access = self._memberships.authorize(principal, MembershipCapability.VIEW_ORGANISATION)
        context = access.tenant_context_for(MembershipCapability.VIEW_ORGANISATION)
        if (
            context.org_id != access.org_id
            or context.actor_id != access.user_id
            or (expected_context is not None and context != expected_context)
        ):
            raise AuthorizationDeniedError()
        assert_registry_context_match(self._storage.context, context, label="quarantine")
        with self._store.connection() as connection:
            row = connection.execute(
                "SELECT tenant_id, status FROM organisations WHERE org_id = ?",
                (access.org_id,),
            ).fetchone()
        if (
            row is None
            or str(row["tenant_id"]) != context.tenant_id
            or str(row["status"]) != "ACTIVE"
        ):
            raise AuthorizationDeniedError()
        return access, context

    def _detect_format(self, path: Path, safe_filename: str, extension: str) -> str:
        if extension in {".csv", ".xlsx"}:
            detection = detect_file_format(
                path,
                declared_filename=safe_filename,
                limits=self._policy.archive_limits,
            )
            if detection.extension_mismatch or detection.detected_format not in {"csv", "xlsx"}:
                raise SecurityError(
                    "File signature does not match an allowed intake format.",
                    code=ErrorCode.INVALID_FILE_SIGNATURE,
                    customer_message="The file contents do not match the selected file type.",
                )
            return detection.detected_format
        detection = detect_document_format(
            path,
            declared_filename=safe_filename,
            allowed_formats=frozenset({"pdf", "jpeg", "png", "tiff"}),
        )
        if detection.extension_mismatch or detection.detected_format not in {
            "pdf",
            "jpeg",
            "png",
            "tiff",
        }:
            raise SecurityError(
                "File signature does not match an allowed intake format.",
                code=ErrorCode.INVALID_FILE_SIGNATURE,
                customer_message="The file contents do not match the selected file type.",
            )
        return detection.detected_format

    def _hash_quarantine_object(self, upload_id: str) -> tuple[str, int]:
        with self._storage.open_quarantine_stream(upload_id) as content:
            return self._hash_stream(content)

    def _hash_stream(self, content: BinaryIO) -> tuple[str, int]:
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = content.read(min(65_536, self._policy.max_file_bytes - total + 1))
            if not chunk:
                return digest.hexdigest(), total
            if not isinstance(chunk, bytes):
                raise InputError(
                    "Quarantine content was not binary.",
                    code=ErrorCode.UNREADABLE_FILE,
                    customer_message="The file could not be read safely.",
                )
            total += len(chunk)
            if total > self._policy.max_file_bytes:
                raise InputError(
                    "Quarantine content exceeded its configured size limit.",
                    code=ErrorCode.FILE_TOO_LARGE,
                    customer_message="The file exceeds the configured size limit.",
                )
            digest.update(chunk)

    @staticmethod
    def _scan_state(
        result: MalwareScanResult, upload: QuarantineUpload
    ) -> tuple[QuarantineUploadStatus, str | None]:
        state_by_result = {
            MalwareScanStatus.CLEAN: (QuarantineUploadStatus.SCAN_CLEAN, None),
            MalwareScanStatus.INFECTED: (QuarantineUploadStatus.REJECTED, "MALWARE_DETECTED"),
            MalwareScanStatus.UNSUPPORTED: (QuarantineUploadStatus.REJECTED, "SCAN_UNSUPPORTED"),
            MalwareScanStatus.TIMEOUT: (QuarantineUploadStatus.SCAN_FAILED, "SCAN_TIMEOUT"),
            MalwareScanStatus.UNAVAILABLE: (
                QuarantineUploadStatus.SCAN_FAILED,
                "SCANNER_UNAVAILABLE",
            ),
            MalwareScanStatus.ERROR: (QuarantineUploadStatus.SCAN_FAILED, "SCANNER_ERROR"),
            MalwareScanStatus.INVALID_RESULT: (
                QuarantineUploadStatus.SCAN_FAILED,
                "INVALID_SCAN_RESULT",
            ),
        }
        target, failure_code = state_by_result[result.status]
        if target is QuarantineUploadStatus.SCAN_CLEAN and (
            result.scanned_sha256 != upload.sha256
            or result.scanned_size_bytes != upload.size_bytes
            or result.scanner_name is None
            or result.scanner_version is None
            or result.signature_version is None
        ):
            return QuarantineUploadStatus.SCAN_FAILED, "INVALID_SCAN_RESULT"
        return target, failure_code
