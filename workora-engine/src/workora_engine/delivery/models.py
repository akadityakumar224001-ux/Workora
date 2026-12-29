"""Immutable models for Milestone E9 artifact management, packaging, and delivery."""

from __future__ import annotations

import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from workora_engine.core.models import canonical_sha256, utc_now

DELIVERY_MANIFEST_VERSION = "1.0.0"


class ArtifactType(StrEnum):
    """Supported Workora artifact categories per Milestone E9 §3."""

    PRIMARY_DATA = "PRIMARY_DATA"
    PROCESSED_DATA = "PROCESSED_DATA"
    CONSOLIDATED_DATA = "CONSOLIDATED_DATA"
    RECONCILIATION_REPORT = "RECONCILIATION_REPORT"
    DUPLICATE_REPORT = "DUPLICATE_REPORT"
    EXCEPTION_REPORT = "EXCEPTION_REPORT"
    QUALITY_REPORT = "QUALITY_REPORT"
    EXECUTION_SUMMARY = "EXECUTION_SUMMARY"
    AUDIT_REPORT = "AUDIT_REPORT"
    MANIFEST = "MANIFEST"
    SUPPORTING_DOCUMENT = "SUPPORTING_DOCUMENT"


class ArtifactValidationStatus(StrEnum):
    """Validation outcome for a discovered artifact."""

    PENDING = "PENDING"
    VALID = "VALID"
    WARNING = "WARNING"
    INVALID = "INVALID"


class PublicationStatus(StrEnum):
    """Lifecycle publication status of an artifact or package."""

    STAGED = "STAGED"
    PUBLISHED = "PUBLISHED"
    SUPERSEDED = "SUPERSEDED"
    QUARANTINED = "QUARANTINED"
    DELETED = "DELETED"


class PackageFormat(StrEnum):
    """Supported delivery package output formats."""

    DIRECTORY = "DIRECTORY"
    ZIP = "ZIP"
    BOTH = "BOTH"


class DeliveryReason(StrEnum):
    """Version creation reason distinguishing executions and corrections (E9 §9)."""

    ORIGINAL_EXECUTION = "ORIGINAL_EXECUTION"
    REEXECUTION_SAME_INPUT = "REEXECUTION_SAME_INPUT"
    REEXECUTION_CHANGED_CONFIG = "REEXECUTION_CHANGED_CONFIG"
    CORRECTED_DELIVERY = "CORRECTED_DELIVERY"
    REPLACEMENT_ARTIFACT = "REPLACEMENT_ARTIFACT"
    NEW_PACKAGE = "NEW_PACKAGE"


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """Configurable retention windows for artifacts, packages, staging, and audit evidence."""

    artifact_retention_days: int = 90
    package_retention_days: int = 90
    temp_retention_hours: int = 24
    failed_package_retention_days: int = 14
    intermediate_retention_days: int = 30
    audit_retention_days: int = 365
    protect_published_immutable: bool = True

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "artifact_retention_days": self.artifact_retention_days,
            "package_retention_days": self.package_retention_days,
            "temp_retention_hours": self.temp_retention_hours,
            "failed_package_retention_days": self.failed_package_retention_days,
            "intermediate_retention_days": self.intermediate_retention_days,
            "audit_retention_days": self.audit_retention_days,
            "protect_published_immutable": self.protect_published_immutable,
        }


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    """Central registry entry for one managed artifact (Milestone E9 §3)."""

    artifact_id: str
    execution_id: str
    job_id: str
    artifact_name: str
    logical_name: str
    artifact_type: ArtifactType
    original_filename: str
    storage_key: str
    file_format: str
    mime_type: str
    size_bytes: int
    sha256: str
    created_at: datetime
    artifact_version: str
    source_stage: str
    lineage_ref: str
    validation_status: ArtifactValidationStatus
    publication_status: PublicationStatus
    retention_until: datetime | None = None
    parent_artifact_id: str | None = None
    replaced_by_artifact_id: str | None = None
    version_reason: str = DeliveryReason.ORIGINAL_EXECUTION.value
    record_count: int | None = None
    tenant_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "execution_id": self.execution_id,
            "job_id": self.job_id,
            "artifact_name": self.artifact_name,
            "logical_name": self.logical_name,
            "artifact_type": self.artifact_type.value,
            "original_filename": self.original_filename,
            "storage_key": self.storage_key,
            "file_format": self.file_format,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "created_at": self.created_at.isoformat(),
            "artifact_version": self.artifact_version,
            "source_stage": self.source_stage,
            "lineage_ref": self.lineage_ref,
            "validation_status": self.validation_status.value,
            "publication_status": self.publication_status.value,
            "retention_until": (
                self.retention_until.isoformat() if self.retention_until is not None else None
            ),
            "parent_artifact_id": self.parent_artifact_id,
            "replaced_by_artifact_id": self.replaced_by_artifact_id,
            "version_reason": self.version_reason,
            "record_count": self.record_count,
            "tenant_id": self.tenant_id,
        }

    def to_customer_safe_dict(self) -> dict[str, Any]:
        """Return artifact metadata without exposing internal storage keys or paths."""
        return {
            "artifact_id": self.artifact_id,
            "job_id": self.job_id,
            "artifact_name": self.artifact_name,
            "artifact_type": self.artifact_type.value,
            "file_format": self.file_format,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "created_at": self.created_at.isoformat(),
            "artifact_version": self.artifact_version,
            "validation_status": self.validation_status.value,
            "publication_status": self.publication_status.value,
            "record_count": self.record_count,
        }


@dataclass(frozen=True, slots=True)
class ArtifactValidationIssue:
    """Structured issue raised while discovering or validating an output artifact."""

    artifact_name: str
    storage_key: str
    error_code: str
    severity: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_name": self.artifact_name,
            "storage_key": self.storage_key,
            "error_code": self.error_code,
            "severity": self.severity,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class DiscoveredArtifact:
    """Validated candidate artifact mapped into a delivery package path."""

    artifact: ArtifactRecord
    package_relative_path: str
    is_required: bool = False


@dataclass(frozen=True, slots=True)
class DeliveryFolderRule:
    """Maps a logical artifact name or type into a delivery package subfolder."""

    folder: str
    artifact_type: ArtifactType
    match_names: tuple[str, ...] = ()
    business_filename: str | None = None
    required: bool = False


@dataclass(frozen=True, slots=True)
class DeliveryPackageConfig:
    """Validated configuration governing E9 discovery, layout, archive, and retention."""

    package_root_name: str = "WORKORA_DELIVERY"
    format: PackageFormat = PackageFormat.BOTH
    include_audit_info: bool = True
    include_intermediates: bool = False
    allow_empty_files: bool = False
    max_single_file_bytes: int = 209_715_200  # 200 MiB
    max_package_bytes: int = 1_073_741_824  # 1 GiB
    max_artifacts: int = 500
    zip_compression: int = zipfile.ZIP_DEFLATED
    zip_compresslevel: int = 6
    required_artifact_types: tuple[ArtifactType, ...] = (
        ArtifactType.CONSOLIDATED_DATA,
        ArtifactType.QUALITY_REPORT,
    )
    allowed_extensions: tuple[str, ...] = (".csv", ".xlsx", ".json", ".txt", ".parquet")
    folder_rules: tuple[DeliveryFolderRule, ...] = ()
    retention: RetentionPolicy = field(default_factory=RetentionPolicy)
    config_version: str = "1.0.0"

    def config_fingerprint(self) -> str:
        return canonical_sha256(
            {
                "package_root_name": self.package_root_name,
                "format": self.format.value,
                "include_audit_info": self.include_audit_info,
                "include_intermediates": self.include_intermediates,
                "allow_empty_files": self.allow_empty_files,
                "max_single_file_bytes": self.max_single_file_bytes,
                "max_package_bytes": self.max_package_bytes,
                "max_artifacts": self.max_artifacts,
                "required_artifact_types": [t.value for t in self.required_artifact_types],
                "allowed_extensions": list(self.allowed_extensions),
                "retention": self.retention.to_canonical_dict(),
                "config_version": self.config_version,
            }
        )


@dataclass(frozen=True, slots=True)
class DeliveryManifestArtifact:
    """One entry inside DELIVERY_MANIFEST.json."""

    artifact_id: str
    artifact_name: str
    artifact_type: str
    package_path: str
    file_format: str
    size_bytes: int
    sha256: str
    artifact_version: str
    source_stage: str
    record_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "artifact_name": self.artifact_name,
            "artifact_type": self.artifact_type,
            "package_path": self.package_path,
            "file_format": self.file_format,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "artifact_version": self.artifact_version,
            "source_stage": self.source_stage,
            "record_count": self.record_count,
        }


@dataclass(frozen=True, slots=True)
class DeliveryManifest:
    """Machine-readable versioned DELIVERY_MANIFEST.json (no checksum self-reference)."""

    manifest_version: str
    job_id: str
    execution_id: str
    package_id: str
    package_version: str
    version_number: int
    delivery_reason: str
    parent_package_id: str | None
    created_at: str
    pipeline_version: str
    config_fingerprint: str
    execution_status: str
    artifacts: tuple[DeliveryManifestArtifact, ...]
    quality_summary: Mapping[str, Any]
    exception_summary: Mapping[str, Any]
    warning_summary: tuple[str, ...]
    content_tree_sha256: str
    validation_results: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_version": self.manifest_version,
            "job_id": self.job_id,
            "execution_id": self.execution_id,
            "package_id": self.package_id,
            "package_version": self.package_version,
            "version_number": self.version_number,
            "delivery_reason": self.delivery_reason,
            "parent_package_id": self.parent_package_id,
            "created_at": self.created_at,
            "pipeline_version": self.pipeline_version,
            "config_fingerprint": self.config_fingerprint,
            "execution_status": self.execution_status,
            "artifacts": [a.to_dict() for a in self.artifacts],
            "quality_summary": dict(self.quality_summary),
            "exception_summary": dict(self.exception_summary),
            "warning_summary": list(self.warning_summary),
            "content_tree_sha256": self.content_tree_sha256,
            "validation_results": dict(self.validation_results),
        }


@dataclass(frozen=True, slots=True)
class PackageRecord:
    """Immutable registry entry for a published delivery package version."""

    package_id: str
    package_version: str
    version_number: int
    job_id: str
    execution_id: str
    delivery_reason: DeliveryReason
    version_reason: str
    parent_package_id: str | None
    replaced_by_package_id: str | None
    directory_key: str | None
    zip_key: str | None
    manifest_key: str
    readme_key: str
    content_tree_sha256: str
    zip_sha256: str | None
    manifest_sha256: str
    total_size_bytes: int
    artifact_ids: tuple[str, ...]
    publication_status: PublicationStatus
    created_at: datetime = field(default_factory=utc_now)
    retention_until: datetime | None = None
    tenant_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_id": self.package_id,
            "package_version": self.package_version,
            "version_number": self.version_number,
            "job_id": self.job_id,
            "execution_id": self.execution_id,
            "delivery_reason": self.delivery_reason.value,
            "version_reason": self.version_reason,
            "parent_package_id": self.parent_package_id,
            "replaced_by_package_id": self.replaced_by_package_id,
            "directory_key": self.directory_key,
            "zip_key": self.zip_key,
            "manifest_key": self.manifest_key,
            "readme_key": self.readme_key,
            "content_tree_sha256": self.content_tree_sha256,
            "zip_sha256": self.zip_sha256,
            "manifest_sha256": self.manifest_sha256,
            "total_size_bytes": self.total_size_bytes,
            "artifact_ids": list(self.artifact_ids),
            "publication_status": self.publication_status.value,
            "created_at": self.created_at.isoformat(),
            "retention_until": (
                self.retention_until.isoformat() if self.retention_until is not None else None
            ),
            "tenant_id": self.tenant_id,
        }


@dataclass(frozen=True, slots=True)
class PackageVerificationResult:
    """Outcome of independently verifying a directory or ZIP delivery package."""

    valid: bool
    package_id: str | None
    checked_files: int
    missing_files: tuple[str, ...] = ()
    unexpected_files: tuple[str, ...] = ()
    checksum_mismatches: tuple[str, ...] = ()
    unsafe_entries: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "package_id": self.package_id,
            "checked_files": self.checked_files,
            "missing_files": list(self.missing_files),
            "unexpected_files": list(self.unexpected_files),
            "checksum_mismatches": list(self.checksum_mismatches),
            "unsafe_entries": list(self.unsafe_entries),
            "errors": list(self.errors),
        }


@dataclass(frozen=True, slots=True)
class CleanupAction:
    """One recorded retention cleanup decision or execution."""

    target_type: str
    target_id: str
    storage_key: str
    action: str
    reason: str
    bytes_reclaimed: int = 0
    succeeded: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_type": self.target_type,
            "target_id": self.target_id,
            "storage_key": self.storage_key,
            "action": self.action,
            "reason": self.reason,
            "bytes_reclaimed": self.bytes_reclaimed,
            "succeeded": self.succeeded,
        }


@dataclass(frozen=True, slots=True)
class CleanupReport:
    """Summary of a dry-run or executed retention cleanup pass."""

    dry_run: bool
    actions: tuple[CleanupAction, ...]
    total_removed: int
    total_skipped: int
    total_failed: int
    bytes_reclaimed: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "total_removed": self.total_removed,
            "total_skipped": self.total_skipped,
            "total_failed": self.total_failed,
            "bytes_reclaimed": self.bytes_reclaimed,
            "actions": [a.to_dict() for a in self.actions],
        }


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """Complete immutable outcome returned by DeliveryService.build_and_publish()."""

    package: PackageRecord
    manifest: DeliveryManifest
    verification: PackageVerificationResult
    artifacts: tuple[ArtifactRecord, ...]
    validation_issues: tuple[ArtifactValidationIssue, ...]
    reused_existing: bool = False

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "package_id": self.package.package_id,
            "package_version": self.package.package_version,
            "version_number": self.package.version_number,
            "job_id": self.package.job_id,
            "execution_id": self.package.execution_id,
            "publication_status": self.package.publication_status.value,
            "delivery_reason": self.package.delivery_reason.value,
            "directory_key": self.package.directory_key,
            "zip_key": self.package.zip_key,
            "manifest_key": self.package.manifest_key,
            "content_tree_sha256": self.package.content_tree_sha256,
            "zip_sha256": self.package.zip_sha256,
            "total_size_bytes": self.package.total_size_bytes,
            "artifacts_count": len(self.artifacts),
            "verification_valid": self.verification.valid,
            "reused_existing": self.reused_existing,
            "validation_issues_count": len(self.validation_issues),
        }
