"""Safe publication, versioning, retrieval, and retention cleanup service (Milestone E9)."""

from __future__ import annotations

import json
import hashlib
import errno
import os
import stat
import zipfile
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import (
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
    WorkoraError,
)
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.core.security import (
    safe_rmtree_under_root,
    storage_lifecycle_lock,
    validate_identifier,
)
from workora_engine.delivery.discovery import discover_and_validate_outputs
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    CleanupAction,
    CleanupReport,
    DeliveryPackageConfig,
    DeliveryReason,
    DeliveryResult,
    PackageFormat,
    PackageRecord,
    PublicationStatus,
    RetentionPolicy,
)
from workora_engine.delivery.packager import stage_delivery_package, verify_delivery_package
from workora_engine.delivery.registry import (
    ArtifactRegistry,
    _deserialize_artifact,
    _deserialize_package,
)
from workora_engine.delivery.journal import (
    DeliveryState,
    list_journals,
    read_journal,
    transition,
    write_journal,
)
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.storage.local import LocalStorageBackend
from workora_engine.storage.tenant_local import require_isolated_local_storage

_ALLOWED_ZIP_MODES = {
    "STORED": zipfile.ZIP_STORED,
    "DEFLATED": zipfile.ZIP_DEFLATED,
}


def _strict_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean.")
    return value


def _strict_int(value: Any, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}.")
    return value


def _delivery_identity(
    *,
    tenant_id: str,
    job_id: str,
    execution_id: str,
    reason: DeliveryReason,
    config_fingerprint: str,
    explicit_parent_package_id: str | None,
    source_entries: Sequence[dict[str, Any]],
) -> str:
    """Return a stable identity excluding generated version and artifact identifiers."""
    identity = {
        "tenant_id": tenant_id,
        "job_id": job_id,
        "execution_id": execution_id,
        "reason": reason.value,
        "config_fp": config_fingerprint,
        "parent_package_id": explicit_parent_package_id,
        "artifacts": sorted(
            source_entries,
            key=lambda item: (str(item["storage_key"]), str(item["logical_name"])),
        ),
    }
    return f"pkg_{canonical_sha256(identity)[:16]}"


def load_delivery_config(path: Path) -> DeliveryPackageConfig:
    """Load and strictly validate a DeliveryPackageConfig JSON file."""
    if path.suffix.lower() != ".json" or not path.exists() or not path.is_file():
        raise ProcessingError(
            "Delivery configuration JSON file does not exist or has invalid extension.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProcessingError(
            f"Failed to parse delivery config JSON: {type(exc).__name__}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc
    if not isinstance(raw, dict):
        raise ProcessingError(
            "Delivery config root must be a JSON object.",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    allowed = {
        "config_version",
        "package_root_name",
        "format",
        "include_audit_info",
        "include_intermediates",
        "allow_empty_files",
        "max_single_file_bytes",
        "max_package_bytes",
        "max_artifacts",
        "zip_compression",
        "zip_compresslevel",
        "required_artifact_types",
        "allowed_extensions",
        "retention",
    }
    unknown = sorted(set(raw.keys()) - allowed)
    if unknown:
        raise ProcessingError(
            f"Unknown delivery config key(s): {', '.join(unknown)}",
            code=ErrorCode.CONFIGURATION_ERROR,
        )

    try:
        ret_raw = dict(raw.get("retention", {}))
        d_ret = RetentionPolicy()
        retention = RetentionPolicy(
            artifact_retention_days=_strict_int(
                ret_raw.get("artifact_retention_days", d_ret.artifact_retention_days),
                "retention.artifact_retention_days",
                minimum=1,
            ),
            package_retention_days=_strict_int(
                ret_raw.get("package_retention_days", d_ret.package_retention_days),
                "retention.package_retention_days",
                minimum=1,
            ),
            temp_retention_hours=_strict_int(
                ret_raw.get("temp_retention_hours", d_ret.temp_retention_hours),
                "retention.temp_retention_hours",
                minimum=1,
            ),
            failed_package_retention_days=_strict_int(
                ret_raw.get("failed_package_retention_days", d_ret.failed_package_retention_days),
                "retention.failed_package_retention_days",
                minimum=1,
            ),
            intermediate_retention_days=_strict_int(
                ret_raw.get("intermediate_retention_days", d_ret.intermediate_retention_days),
                "retention.intermediate_retention_days",
                minimum=1,
            ),
            audit_retention_days=_strict_int(
                ret_raw.get("audit_retention_days", d_ret.audit_retention_days),
                "retention.audit_retention_days",
                minimum=1,
            ),
            protect_published_immutable=_strict_bool(
                ret_raw.get("protect_published_immutable", True),
                "retention.protect_published_immutable",
            ),
        )
        z_name = str(raw.get("zip_compression", "DEFLATED")).upper()
        if z_name not in _ALLOWED_ZIP_MODES:
            raise ValueError(f"Unsupported zip_compression: {z_name}")
        return DeliveryPackageConfig(
            package_root_name=str(raw.get("package_root_name", "WORKORA_DELIVERY")),
            format=PackageFormat(str(raw.get("format", "BOTH")).upper()),
            include_audit_info=_strict_bool(
                raw.get("include_audit_info", True), "include_audit_info"
            ),
            include_intermediates=_strict_bool(
                raw.get("include_intermediates", False), "include_intermediates"
            ),
            allow_empty_files=_strict_bool(
                raw.get("allow_empty_files", False), "allow_empty_files"
            ),
            max_single_file_bytes=_strict_int(
                raw.get("max_single_file_bytes", 209_715_200),
                "max_single_file_bytes",
                minimum=1,
            ),
            max_package_bytes=_strict_int(
                raw.get("max_package_bytes", 1_073_741_824),
                "max_package_bytes",
                minimum=1,
            ),
            max_artifacts=_strict_int(
                raw.get("max_artifacts", 500), "max_artifacts", minimum=1
            ),
            zip_compression=_ALLOWED_ZIP_MODES[z_name],
            zip_compresslevel=_strict_int(
                raw.get("zip_compresslevel", 6), "zip_compresslevel", minimum=0
            ),
            required_artifact_types=tuple(
                ArtifactType(str(t).upper())
                for t in raw.get(
                    "required_artifact_types", ["CONSOLIDATED_DATA", "QUALITY_REPORT"]
                )
            ),
            allowed_extensions=tuple(
                str(e).lower()
                for e in raw.get("allowed_extensions", [".csv", ".xlsx", ".json", ".txt"])
            ),
            retention=retention,
            config_version=str(raw.get("config_version", "1.0.0")),
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise ProcessingError(
            f"Invalid delivery config value: {exc}",
            code=ErrorCode.CONFIGURATION_ERROR,
        ) from exc


class DeliveryService:
    """Packages verified E8 execution outputs with atomic publication, retrieval, and cleanup."""

    def __init__(
        self,
        storage: LocalStorageBackend,
        registry: ArtifactRegistry,
        config: DeliveryPackageConfig | None = None,
    ) -> None:
        require_isolated_local_storage(storage, label="DeliveryService")
        self._storage = storage
        self._registry = registry
        self._config = config if config is not None else DeliveryPackageConfig()

    @property
    def registry(self) -> ArtifactRegistry:
        return self._registry

    def build_and_publish_from_manifest(
        self,
        manifest_storage_key: str,
        *,
        delivery_reason: DeliveryReason = DeliveryReason.ORIGINAL_EXECUTION,
        version_reason: str = "Standard delivery package creation.",
        parent_package_id: str | None = None,
        allow_non_completed_execution: bool = False,
        config_override: DeliveryPackageConfig | None = None,
        extra_output_entries: Sequence[dict[str, Any]] = (),
    ) -> DeliveryResult:
        """Serialize publication/recovery operations within this private storage root."""
        root = require_isolated_local_storage(self._storage, label="DeliveryService")
        with storage_lifecycle_lock(root, root / "delivery_journal" / "_root_lock"):
            return self._build_and_publish_from_manifest(
                manifest_storage_key,
                delivery_reason=delivery_reason,
                version_reason=version_reason,
                parent_package_id=parent_package_id,
                allow_non_completed_execution=allow_non_completed_execution,
                config_override=config_override,
                extra_output_entries=extra_output_entries,
            )

    def _build_and_publish_from_manifest(
        self,
        manifest_storage_key: str,
        *,
        delivery_reason: DeliveryReason = DeliveryReason.ORIGINAL_EXECUTION,
        version_reason: str = "Standard delivery package creation.",
        parent_package_id: str | None = None,
        allow_non_completed_execution: bool = False,
        config_override: DeliveryPackageConfig | None = None,
        extra_output_entries: Sequence[dict[str, Any]] = (),
    ) -> DeliveryResult:
        """Discover outputs from an E8 pipeline_manifest.json, verify, and publish atomically."""
        root = require_isolated_local_storage(self._storage, label="DeliveryService")
        cfg = config_override if config_override is not None else self._config
        manifest_path = self._storage.resolve_internal_path(manifest_storage_key)
        try:
            e8_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProcessingError(
                f"Failed to read E8 execution manifest: {type(exc).__name__}",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            ) from exc

        job_id = str(e8_manifest["job_id"])
        exec_id = str(e8_manifest["execution_id"])
        exec_status = str(e8_manifest["execution_status"])
        validate_identifier(job_id, label="job_id")
        validate_identifier(exec_id, label="execution_id")

        if (
            not allow_non_completed_execution
            and exec_status not in {"COMPLETED", "COMPLETED_WITH_WARNINGS"}
        ):
            raise ProcessingError(
                f"Cannot publish delivery package for non-completed execution ({exec_status}).",
                code=ErrorCode.INVALID_STATE_TRANSITION,
                customer_message="Delivery packaging requires a completed processing execution.",
            )

        # Prevent duplicate publication for same execution unless creating a new explicit version.
        prior_for_exec = self._registry.list_packages(job_id=job_id, execution_id=exec_id)
        if prior_for_exec and delivery_reason is DeliveryReason.ORIGINAL_EXECUTION:
            existing = prior_for_exec[-1]
            raise ProcessingError(
                f"Execution '{exec_id}' already has published package '{existing.package_id}'.",
                code=ErrorCode.DUPLICATE_EXECUTION,
            )

        # Include pipeline manifest itself + optional extra entries + E8 output artifacts.
        man_sha, man_size = compute_sha256_file(manifest_path)
        entries: list[dict[str, Any]] = [dict(x) for x in e8_manifest.get("output_files", ())]
        entries.extend(dict(x) for x in extra_output_entries)
        entries.append(
            {
                "artifact_id": "pipeline_manifest",
                "storage_key": manifest_storage_key,
                "format": "json",
                "size_bytes": man_size,
                "sha256": man_sha,
                "record_count": None,
            }
        )
        summary_sibling = manifest_path.parent / "execution_summary.json"
        if summary_sibling.exists() and summary_sibling.is_file():
            s_sha, s_size = compute_sha256_file(summary_sibling)
            entries.append(
                {
                    "artifact_id": "execution_summary",
                    "storage_key": summary_sibling.relative_to(root).as_posix(),
                    "format": "json",
                    "size_bytes": s_size,
                    "sha256": s_sha,
                    "record_count": None,
                }
            )

        ver_num = self._registry.next_version_number(job_id)
        pkg_version = f"v{ver_num}"
        resolved_parent = parent_package_id
        if resolved_parent is None and delivery_reason in {
            DeliveryReason.CORRECTED_DELIVERY,
            DeliveryReason.REPLACEMENT_ARTIFACT,
        }:
            prior_job_pkgs = self._registry.list_packages(job_id=job_id)
            if prior_job_pkgs:
                resolved_parent = prior_job_pkgs[-1].package_id

        parent_art_map: dict[str, str] = {}
        if resolved_parent is not None:
            for pa in self._registry.list_artifacts(job_id=job_id):
                parent_art_map[f"{pa.source_stage}:{pa.logical_name}"] = pa.artifact_id

        discovered, issues = discover_and_validate_outputs(
            job_id=job_id,
            execution_id=exec_id,
            output_entries=entries,
            storage=self._storage,
            config=cfg,
            package_version=pkg_version,
            delivery_reason=delivery_reason,
            parent_artifacts_by_name=parent_art_map,
        )
        blocking = [i for i in issues if i.severity in {"ERROR", "CRITICAL"}]
        if blocking:
            summary_msg = "; ".join(f"{b.artifact_name}: {b.message}" for b in blocking[:5])
            raise ProcessingError(
                f"Output discovery/validation failed: {summary_msg}",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                customer_message="One or more required outputs failed validation for delivery.",
            )

        tenant_id = self._registry.tenant_id
        package_id = _delivery_identity(
            tenant_id=tenant_id,
            job_id=job_id,
            execution_id=exec_id,
            reason=delivery_reason,
            config_fingerprint=cfg.config_fingerprint(),
            explicit_parent_package_id=parent_package_id,
            source_entries=[
                {
                    "storage_key": item.artifact.storage_key,
                    "logical_name": item.artifact.logical_name,
                    "size_bytes": item.artifact.size_bytes,
                    "sha256": item.artifact.sha256,
                }
                for item in discovered
            ],
        )
        staging = root / "tmp" / job_id / exec_id / "delivery_staging" / package_id
        dest_root = root / "deliveries" / job_id / package_id / pkg_version
        journal_path = root / "delivery_journal" / tenant_id / f"{package_id}.json"
        if journal_path.exists() or journal_path.is_symlink():
            existing_journal = read_journal(root, tenant_id, package_id)
            if existing_journal["state"] == DeliveryState.COMPLETED.value:
                raise ProcessingError(
                    f"Delivery identity '{package_id}' has already been completed.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            recovery = self._recover_journal(existing_journal)
            if recovery["outcome"] != "retry_ready":
                raise ProcessingError(
                    "Existing delivery journal was reconciled or requires operator review; "
                    "the request was not published a second time.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
        existing_package = self._registry.get_package(package_id)
        if existing_package is not None:
            raise ProcessingError(
                f"Delivery identity '{package_id}' already exists in the tenant registry.",
                code=ErrorCode.DUPLICATE_EXECUTION,
            )
        if dest_root.exists():
            raise ProcessingError(
                f"Immutable delivery destination already exists: {pkg_version}",
                code=ErrorCode.DUPLICATE_EXECUTION,
            )

        build_zip = cfg.format in {PackageFormat.ZIP, PackageFormat.BOTH}
        keep_dir = cfg.format in {PackageFormat.DIRECTORY, PackageFormat.BOTH}
        journal: dict[str, Any] = {
            "schema_version": 1,
            "tenant_id": tenant_id,
            "org_id": self._registry.context.org_id,
            "delivery_id": package_id,
            "job_id": job_id,
            "execution_id": exec_id,
            "package_version": pkg_version,
            "state": DeliveryState.PREPARING.value,
            "stage_dir": staging.relative_to(root).as_posix(),
            "destination_dir": dest_root.relative_to(root).as_posix(),
            "targets": [],
            "published_targets": [],
        }
        write_journal(root, tenant_id, journal)
        staging.mkdir(parents=True, exist_ok=True)
        os.chmod(staging, 0o700)

        try:
            pkg_dir, zip_path, manifest, manifest_sha, zip_sha, total_bytes = (
                stage_delivery_package(
                    staging_dir=staging,
                    config=cfg,
                    package_id=package_id,
                    package_version=pkg_version,
                    version_number=ver_num,
                    job_id=job_id,
                    execution_id=exec_id,
                    execution_status=exec_status,
                    pipeline_version=str(e8_manifest.get("pipeline_version", "")),
                    config_fingerprint=str(e8_manifest.get("config_fingerprint", "")),
                    delivery_reason=delivery_reason,
                    parent_package_id=resolved_parent,
                    discovered=discovered,
                    storage=self._storage,
                    quality_summary=dict(e8_manifest.get("quality_summary", {})),
                    exception_summary=dict(e8_manifest.get("exception_counts", {})),
                    warnings=tuple(str(w) for w in e8_manifest.get("warning_summary", ())),
                    validation_results={
                        "issues_count": len(issues),
                        "blocking_issues": 0,
                        "status": "PASSED",
                    },
                    build_zip=build_zip,
                )
            )
            # Independently verify BEFORE publication!
            dir_verify = verify_delivery_package(
                pkg_dir,
                expected_manifest_sha256=manifest_sha,
                max_package_bytes=cfg.max_package_bytes,
            )
            if not dir_verify.valid:
                raise ProcessingError(
                    f"Staged directory package failed verification: {dir_verify.errors}",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            verification = dir_verify
            if zip_path is not None:
                zip_verify = verify_delivery_package(
                    zip_path,
                    expected_manifest_sha256=manifest_sha,
                    max_package_bytes=cfg.max_package_bytes,
                )
                if not zip_verify.valid:
                    raise ProcessingError(
                        f"Staged ZIP package failed verification: {zip_verify.errors}",
                        code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                    )
                verification = zip_verify

            dir_key: str | None = None
            zip_key: str | None = None
            if keep_dir:
                dest_dir = dest_root / cfg.package_root_name
                dir_key = dest_dir.relative_to(root).as_posix()
                manifest_key = f"{dir_key}/DELIVERY_MANIFEST.json"
                readme_key = f"{dir_key}/README.txt"
            else:
                m_dest = dest_root / "DELIVERY_MANIFEST.json"
                r_dest = dest_root / "README.txt"
                manifest_key = m_dest.relative_to(root).as_posix()
                readme_key = r_dest.relative_to(root).as_posix()

            if zip_path is not None:
                dest_zip = dest_root / zip_path.name
                zip_key = dest_zip.relative_to(root).as_posix()

            now = utc_now()
            ret_until = now + timedelta(days=cfg.retention.package_retention_days)
            published_artifacts: list[ArtifactRecord] = []
            for item in discovered:
                published_artifacts.append(
                    replace(
                        item.artifact,
                        publication_status=PublicationStatus.PUBLISHED,
                        tenant_id=tenant_id,
                    )
                )

            pkg_rec = PackageRecord(
                package_id=package_id,
                package_version=pkg_version,
                version_number=ver_num,
                job_id=job_id,
                execution_id=exec_id,
                delivery_reason=delivery_reason,
                version_reason=version_reason,
                parent_package_id=resolved_parent,
                replaced_by_package_id=None,
                directory_key=dir_key,
                zip_key=zip_key,
                manifest_key=manifest_key,
                readme_key=readme_key,
                content_tree_sha256=manifest.content_tree_sha256,
                zip_sha256=zip_sha,
                manifest_sha256=manifest_sha,
                total_size_bytes=total_bytes,
                artifact_ids=tuple(a.artifact_id for a in published_artifacts),
                publication_status=PublicationStatus.PUBLISHED,
                created_at=now,
                retention_until=ret_until,
                tenant_id=tenant_id,
            )

            target_pairs: list[tuple[Path, Path]] = []
            if keep_dir:
                dest_dir = dest_root / cfg.package_root_name
                for source in sorted(pkg_dir.rglob("*")):
                    if source.is_symlink():
                        raise ProcessingError(
                            "Staged delivery contains a symlink.",
                            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                        )
                    if source.is_file():
                        target_pairs.append((source, dest_dir / source.relative_to(pkg_dir)))
            else:
                target_pairs.extend(
                    (
                        (pkg_dir / "DELIVERY_MANIFEST.json", dest_root / "DELIVERY_MANIFEST.json"),
                        (pkg_dir / "README.txt", dest_root / "README.txt"),
                    )
                )
            if zip_path is not None:
                target_pairs.append((zip_path, dest_root / zip_path.name))

            targets: list[dict[str, Any]] = []
            for source, destination in target_pairs:
                digest = hashlib.sha256()
                size = 0
                with source.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(65_536), b""):
                        digest.update(chunk)
                        size += len(chunk)
                    os.fsync(fh.fileno())
                targets.append(
                    {
                        "source": source.relative_to(root).as_posix(),
                        "destination": destination.relative_to(root).as_posix(),
                        "size_bytes": size,
                        "sha256": digest.hexdigest(),
                    }
                )
            journal.update(
                {
                    "targets": targets,
                    "artifact_records": [record.to_dict() for record in published_artifacts],
                    "package_record": pkg_rec.to_dict(),
                }
            )
            journal = transition(journal, DeliveryState.STAGED)
            write_journal(root, tenant_id, journal)
            journal = transition(journal, DeliveryState.PUBLISHING)
            write_journal(root, tenant_id, journal)
            published = set(journal.get("published_targets", ()))
            for target in targets:
                identity = self._publish_journal_target(root, target)
                target.update(identity)
                published.add(target["destination"])
                journal["published_targets"] = sorted(published)
                write_journal(root, tenant_id, journal)
            journal = transition(journal, DeliveryState.FILES_PUBLISHED)
            write_journal(root, tenant_id, journal)
            journal = transition(journal, DeliveryState.REGISTERING_METADATA)
            write_journal(root, tenant_id, journal)
            for record in published_artifacts:
                self._registry.ensure_artifact(record)
                if record.parent_artifact_id is not None:
                    self._registry.mark_artifact_replaced(
                        record.parent_artifact_id, record.artifact_id
                    )
            self._registry.ensure_package(pkg_rec)
            journal = transition(journal, DeliveryState.COMPLETED)
            write_journal(root, tenant_id, journal)
            return DeliveryResult(
                package=pkg_rec,
                manifest=manifest,
                verification=verification,
                artifacts=tuple(published_artifacts),
                validation_issues=issues,
            )
        except OSError as exc:
            raise InfrastructureError(
                f"Storage error during package publication: {type(exc).__name__}",
                code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
            ) from exc
        finally:
            final_journal = read_journal(root, tenant_id, package_id)
            if final_journal["state"] == DeliveryState.COMPLETED.value and staging.exists():
                safe_rmtree_under_root(root, staging)

    def publish_prepared_package(
        self,
        *,
        staging_dir: Path,
        delivery_reason: DeliveryReason,
        config_fingerprint: str,
        identity_entries: Sequence[dict[str, Any]],
        target_destinations: dict[str, str],
        artifacts: Sequence[ArtifactRecord],
        package: PackageRecord,
    ) -> tuple[PackageRecord, tuple[ArtifactRecord, ...]]:
        """Publish verified producer output through the authoritative delivery journal."""
        root = require_isolated_local_storage(self._storage, label="DeliveryService")
        context = self._registry.context
        tenant_id = context.tenant_id
        if package.tenant_id != tenant_id or any(
            artifact.tenant_id != tenant_id for artifact in artifacts
        ):
            raise SecurityError(
                "Prepared package metadata does not match the verified registry tenant.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        if (
            package.delivery_reason is not delivery_reason
            or package.artifact_ids != tuple(artifact.artifact_id for artifact in artifacts)
            or any(
                artifact.job_id != package.job_id
                or artifact.execution_id != package.execution_id
                for artifact in artifacts
            )
        ):
            raise SecurityError(
                "Prepared package and artifact ownership metadata are inconsistent.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        delivery_id = _delivery_identity(
            tenant_id=tenant_id,
            job_id=package.job_id,
            execution_id=package.execution_id,
            reason=delivery_reason,
            config_fingerprint=config_fingerprint,
            explicit_parent_package_id=package.parent_package_id,
            source_entries=identity_entries,
        )
        if package.package_id != delivery_id:
            raise SecurityError(
                "Prepared package does not match its stable delivery identity.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        validate_identifier(package.job_id, label="job_id")
        validate_identifier(package.execution_id, label="execution_id")
        validate_identifier(package.package_version, label="package_version")
        expected_stage = (
            root / "tmp" / package.job_id / package.execution_id / "delivery_staging" / delivery_id
        )
        expected_stage = self._journal_path(
            root, expected_stage.relative_to(root).as_posix()
        )
        supplied_stage = self._journal_path(
            root, staging_dir.relative_to(root).as_posix()
        )
        source_parts = supplied_stage.relative_to(root).parts
        if (
            len(source_parts) < 5
            or source_parts[:4]
            != ("tmp", package.job_id, package.execution_id, "dex9_preparation")
            or not supplied_stage.is_dir()
        ):
            raise SecurityError(
                "Prepared package staging is outside tenant-owned DEX9 preparation.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Package staging is unavailable.",
            )
        destination_root = (
            root / "deliveries" / package.job_id / delivery_id / package.package_version
        )
        destination_root = self._journal_path(
            root, destination_root.relative_to(root).as_posix()
        )
        journal_path = root / "delivery_journal" / tenant_id / f"{delivery_id}.json"
        with storage_lifecycle_lock(root, root / "delivery_journal" / "_root_lock"):
            if journal_path.exists() or journal_path.is_symlink():
                existing = read_journal(root, tenant_id, delivery_id)
                if existing["state"] != DeliveryState.COMPLETED.value:
                    self._recover_journal(existing)
                raise ProcessingError(
                    "This DEX9 delivery identity already has a journal; inspect its recovery "
                    "state before retrying.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            if self._registry.get_package(delivery_id) is not None:
                raise ProcessingError(
                    "A package with this delivery identity already exists.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            if destination_root.exists() or destination_root.is_symlink():
                raise ProcessingError(
                    "Immutable DEX9 destination already exists.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            if not target_destinations:
                raise ProcessingError(
                    "Prepared package has no publication targets.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )

            if expected_stage.exists() or expected_stage.is_symlink():
                raise ProcessingError(
                    "DEX9 delivery staging identity already exists.",
                    code=ErrorCode.DUPLICATE_EXECUTION,
                )
            journal: dict[str, Any] = {
                "schema_version": 1,
                "tenant_id": tenant_id,
                "org_id": context.org_id,
                "delivery_id": delivery_id,
                "job_id": package.job_id,
                "execution_id": package.execution_id,
                "package_version": package.package_version,
                "state": DeliveryState.PREPARING.value,
                "stage_dir": expected_stage.relative_to(root).as_posix(),
                "destination_dir": destination_root.relative_to(root).as_posix(),
                "targets": [],
                "published_targets": [],
            }
            write_journal(root, tenant_id, journal)
            expected_stage.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            supplied_stage.rename(expected_stage)
            staging_dir = expected_stage

            targets: list[dict[str, Any]] = []
            seen_sources: set[str] = set()
            for source_relative, destination_key in sorted(target_destinations.items()):
                if source_relative in seen_sources:
                    raise ProcessingError(
                        "Prepared package contains duplicate output names.",
                        code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                    )
                seen_sources.add(source_relative)
                source = self._journal_path(
                    root, (staging_dir / source_relative).relative_to(root).as_posix()
                )
                destination = self._journal_path(root, destination_key)
                try:
                    destination.relative_to(destination_root)
                except ValueError as exc:
                    raise SecurityError(
                        "Prepared package destination escapes its delivery root.",
                        code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    ) from exc
                if not source.is_file():
                    raise ProcessingError(
                        "Prepared package source is missing.",
                        code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                    )
                digest, size = compute_sha256_file(source)
                targets.append(
                    {
                        "source": source.relative_to(root).as_posix(),
                        "destination": destination.relative_to(root).as_posix(),
                        "size_bytes": size,
                        "sha256": digest,
                    }
                )
            targets_by_destination = {item["destination"]: item for item in targets}
            for artifact in artifacts:
                target = targets_by_destination.get(artifact.storage_key)
                if target is None or target["size_bytes"] != artifact.size_bytes or target[
                    "sha256"
                ] != artifact.sha256:
                    raise ProcessingError(
                        "Prepared artifact metadata does not match staged bytes.",
                        code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                    )
            required_keys = {package.manifest_key, package.readme_key}
            if package.zip_key is not None:
                required_keys.add(package.zip_key)
            if not required_keys.issubset(targets_by_destination):
                raise ProcessingError(
                    "Prepared package metadata references unpublished files.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )

            journal["targets"] = targets
            journal["artifact_records"] = [artifact.to_dict() for artifact in artifacts]
            journal["package_record"] = package.to_dict()
            journal = transition(journal, DeliveryState.STAGED)
            write_journal(root, tenant_id, journal)
            journal = transition(journal, DeliveryState.PUBLISHING)
            write_journal(root, tenant_id, journal)
            published: set[str] = set()
            try:
                for target in targets:
                    target.update(self._publish_journal_target(root, target))
                    published.add(target["destination"])
                    journal["published_targets"] = sorted(published)
                    write_journal(root, tenant_id, journal)
                journal = transition(journal, DeliveryState.FILES_PUBLISHED)
                write_journal(root, tenant_id, journal)
                journal = transition(journal, DeliveryState.REGISTERING_METADATA)
                write_journal(root, tenant_id, journal)
                for artifact in artifacts:
                    self._registry.ensure_artifact(artifact)
                self._registry.ensure_package(package)
                journal = transition(journal, DeliveryState.COMPLETED)
                write_journal(root, tenant_id, journal)
            except OSError as exc:
                raise InfrastructureError(
                    f"Storage error during prepared package publication: {type(exc).__name__}",
                    code=ErrorCode.STORAGE_UNAVAILABLE,
                ) from exc
            safe_rmtree_under_root(root, staging_dir)
            return package, tuple(artifacts)

    def ensure_completed_delivery(
        self,
        delivery_id: str,
    ) -> tuple[PackageRecord, tuple[ArtifactRecord, ...]]:
        """Reconcile a tenant-owned delivery journal and return only proven completion."""
        root = require_isolated_local_storage(self._storage, label="DeliveryService")
        tenant_id = self._registry.tenant_id
        with storage_lifecycle_lock(root, root / "delivery_journal" / "_root_lock"):
            journal = read_journal(root, tenant_id, delivery_id)
            if journal["org_id"] != self._registry.context.org_id:
                raise SecurityError(
                    "Delivery journal organisation does not match the registry context.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
            result = self._recover_journal(journal)
            if result.get("state") != DeliveryState.COMPLETED.value:
                raise ProcessingError(
                    "Delivery recovery did not establish completion.",
                    code=ErrorCode.INVALID_STATE_TRANSITION,
                )
            package = self._registry.get_package(delivery_id)
            if package is None:
                raise ProcessingError(
                    "Completed delivery has no package registry record.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            artifacts = tuple(
                artifact
                for artifact_id in package.artifact_ids
                if (artifact := self._registry.get_artifact(artifact_id)) is not None
            )
            if len(artifacts) != len(package.artifact_ids):
                raise ProcessingError(
                    "Completed delivery has missing artifact metadata.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            return package, artifacts

    def _journal_path(self, root: Path, relative: str) -> Path:
        """Resolve a journal path while rejecting symlink components and traversal."""
        target = root
        parts = relative.split("/")
        if not relative or any(part in {"", ".", ".."} for part in parts):
            raise SecurityError(
                "Delivery journal contains an unsafe path.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            )
        for part in parts:
            target = target / part
            if target.is_symlink():
                raise SecurityError(
                    "Delivery recovery encountered a symlink path.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
        if not target.resolve().is_relative_to(root.resolve()):
            raise SecurityError(
                "Delivery recovery path escaped its storage root.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            )
        return target

    def _publish_journal_target(
        self,
        root: Path,
        target: dict[str, Any],
        *,
        require_recorded_identity: bool = False,
    ) -> dict[str, int]:
        source_rel = str(target["source"])
        destination_rel = str(target["destination"])
        self._journal_path(root, source_rel)
        self._journal_path(root, destination_rel)
        expected_size = int(target["size_bytes"])
        expected_hash = str(target["sha256"])
        if os.name != "posix" or any(
            function not in os.supports_dir_fd for function in (os.open, os.mkdir, os.link)
        ):
            raise InfrastructureError(
                "Descriptor-relative delivery publication is unsupported on this platform.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
            )
        source_parts = source_rel.split("/")
        destination_parts = destination_rel.split("/")
        source_name = source_parts.pop()
        destination_name = destination_parts.pop()
        try:
            source_fd: int | None = self._open_directory_chain(root, source_parts, create=False)
        except FileNotFoundError:
            source_fd = None
        destination_fd = self._open_directory_chain(
            root, destination_parts, create=not require_recorded_identity
        )
        try:
            source_info: os.stat_result | None = None
            if source_fd is not None:
                source_digest, source_size, source_info = self._hash_file_at(
                    source_fd, source_name
                )
                if source_size != expected_size or source_digest != expected_hash:
                    raise ProcessingError(
                        "Delivery staging file is missing or failed integrity verification.",
                        code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                    )

            def verify_existing_destination() -> dict[str, int]:
                destination_digest, destination_size, destination_info = self._hash_file_at(
                    destination_fd, destination_name
                )
                if destination_size != expected_size or destination_digest != expected_hash:
                    raise ProcessingError(
                        "Delivery destination conflicts with the journal's expected file.",
                        code=ErrorCode.DUPLICATE_EXECUTION,
                    )
                recorded_identity = (
                    target.get("device") == destination_info.st_dev
                    and target.get("inode") == destination_info.st_ino
                )
                source_identity = source_info is not None and (
                    source_info.st_dev == destination_info.st_dev
                    and source_info.st_ino == destination_info.st_ino
                )
                if not recorded_identity and not source_identity:
                    raise ProcessingError(
                        "Delivery destination content matches but ownership cannot be proven.",
                        code=ErrorCode.DUPLICATE_EXECUTION,
                    )
                if require_recorded_identity and not recorded_identity:
                    raise ProcessingError(
                        "Completed delivery destination identity changed.",
                        code=ErrorCode.DUPLICATE_EXECUTION,
                    )
                os.fsync(destination_fd)
                return {"device": destination_info.st_dev, "inode": destination_info.st_ino}

            try:
                existing_info = os.stat(
                    destination_name, dir_fd=destination_fd, follow_symlinks=False
                )
            except FileNotFoundError:
                existing_info = None
            if existing_info is not None:
                return verify_existing_destination()
            if source_fd is None or source_info is None:
                raise ProcessingError(
                    "Delivery staging file is missing and no owned destination exists.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            try:
                os.link(
                    source_name,
                    destination_name,
                    src_dir_fd=source_fd,
                    dst_dir_fd=destination_fd,
                    follow_symlinks=False,
                )
            except FileExistsError:
                return verify_existing_destination()
            destination_digest, destination_size, destination_info = self._hash_file_at(
                destination_fd, destination_name
            )
            if (
                destination_size != expected_size
                or destination_digest != expected_hash
                or destination_info.st_dev != source_info.st_dev
                or destination_info.st_ino != source_info.st_ino
            ):
                raise ProcessingError(
                    "Published delivery file failed integrity verification.",
                    code=ErrorCode.OUTPUT_VALIDATION_ERROR,
                )
            os.fsync(destination_fd)
            return {"device": destination_info.st_dev, "inode": destination_info.st_ino}
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                raise InfrastructureError(
                    "Delivery staging and destination are on different filesystems.",
                    code=ErrorCode.STORAGE_UNAVAILABLE,
                ) from exc
            raise
        finally:
            if source_fd is not None:
                os.close(source_fd)
            os.close(destination_fd)

    @staticmethod
    def _open_directory_chain(root: Path, parts: list[str], *, create: bool) -> int:
        """Open a root-relative directory chain without following substituted symlinks."""
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        current_fd = os.open(root, flags)
        try:
            for part in parts:
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=current_fd)
                    except FileExistsError:
                        pass
                next_fd = os.open(part, flags, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = next_fd
            return current_fd
        except BaseException:
            os.close(current_fd)
            raise

    @staticmethod
    def _hash_file_at(directory_fd: int, name: str) -> tuple[str, int, os.stat_result]:
        """Hash a regular file opened relative to a verified directory descriptor."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        file_fd = os.open(name, flags, dir_fd=directory_fd)
        try:
            info = os.fstat(file_fd)
            if not stat.S_ISREG(info.st_mode):
                raise SecurityError(
                    "Delivery target is not a regular file.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                )
            digest = hashlib.sha256()
            size = 0
            while True:
                chunk = os.read(file_fd, 65_536)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
            os.fsync(file_fd)
            return digest.hexdigest(), size, info
        finally:
            os.close(file_fd)

    def _recover_journal(self, journal: dict[str, Any]) -> dict[str, str]:
        """Resume one verified journal; ambiguous state is retained and escalated."""
        root = require_isolated_local_storage(self._storage, label="DeliveryService")
        tenant_id = self._registry.tenant_id
        if journal.get("tenant_id") != tenant_id:
            raise SecurityError(
                "Cross-tenant delivery recovery was rejected.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        if journal.get("org_id") != self._registry.context.org_id:
            raise SecurityError(
                "Delivery journal organisation ownership does not match.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        state = DeliveryState(str(journal["state"]))
        delivery_id = str(journal["delivery_id"])
        if state is DeliveryState.COMPLETED:
            try:
                for target in journal["targets"]:
                    self._publish_journal_target(
                        root, target, require_recorded_identity=True
                    )
                self._ensure_journal_metadata(journal)
                return {
                    "delivery_id": delivery_id,
                    "state": state.value,
                    "outcome": "already_complete",
                }
            except (OSError, ValueError, KeyError, TypeError, WorkoraError) as exc:
                journal["resume_state"] = state.value
                journal = transition(journal, DeliveryState.RECOVERY_REQUIRED)
                journal["failure_class"] = type(exc).__name__
                write_journal(root, tenant_id, journal)
                return {
                    "delivery_id": delivery_id,
                    "state": DeliveryState.RECOVERY_REQUIRED.value,
                    "outcome": "escalation_required",
                }
        if state is DeliveryState.PREPARING:
            stage = self._journal_path(root, str(journal["stage_dir"]))
            destination = self._journal_path(root, str(journal["destination_dir"]))
            if journal.get("targets") or destination.exists():
                journal["resume_state"] = state.value
                journal = transition(journal, DeliveryState.RECOVERY_REQUIRED)
                write_journal(root, tenant_id, journal)
                return {
                    "delivery_id": delivery_id,
                    "state": DeliveryState.RECOVERY_REQUIRED.value,
                    "outcome": "escalation_required",
                }
            if stage.exists():
                _removed, cleanup_errors = safe_rmtree_under_root(root, stage)
                if cleanup_errors:
                    journal["resume_state"] = state.value
                    journal = transition(journal, DeliveryState.RECOVERY_REQUIRED)
                    journal["failure_class"] = "StagingCleanupError"
                    write_journal(root, tenant_id, journal)
                    return {
                        "delivery_id": delivery_id,
                        "state": DeliveryState.RECOVERY_REQUIRED.value,
                        "outcome": "escalation_required",
                    }
            path = root / "delivery_journal" / tenant_id / f"{delivery_id}.json"
            path.unlink(missing_ok=True)
            return {
                "delivery_id": delivery_id,
                "state": state.value,
                "outcome": "retry_ready",
            }
        if state is DeliveryState.RECOVERY_REQUIRED:
            return {
                "delivery_id": delivery_id,
                "state": state.value,
                "outcome": "escalation_required",
            }
        try:
            if state in {DeliveryState.STAGED, DeliveryState.PUBLISHING}:
                if state is DeliveryState.STAGED:
                    journal = transition(journal, DeliveryState.PUBLISHING)
                    write_journal(root, tenant_id, journal)
                for target in journal["targets"]:
                    identity = self._publish_journal_target(root, target)
                    target.update(identity)
                    journal["published_targets"] = sorted(
                        set(journal.get("published_targets", ())) | {target["destination"]}
                    )
                    write_journal(root, tenant_id, journal)
                journal = transition(journal, DeliveryState.FILES_PUBLISHED)
                write_journal(root, tenant_id, journal)
                state = DeliveryState.FILES_PUBLISHED
            if state in {
                DeliveryState.FILES_PUBLISHED,
                DeliveryState.REGISTERING_METADATA,
            }:
                for target in journal["targets"]:
                    identity = self._publish_journal_target(root, target)
                    target.update(identity)
                    write_journal(root, tenant_id, journal)
            if state is DeliveryState.FILES_PUBLISHED:
                journal = transition(journal, DeliveryState.REGISTERING_METADATA)
                write_journal(root, tenant_id, journal)
                state = DeliveryState.REGISTERING_METADATA
            if state is DeliveryState.REGISTERING_METADATA:
                self._ensure_journal_metadata(journal)
                journal = transition(journal, DeliveryState.COMPLETED)
                write_journal(root, tenant_id, journal)
                stage = self._journal_path(root, str(journal["stage_dir"]))
                if stage.exists():
                    safe_rmtree_under_root(root, stage)
                return {
                    "delivery_id": delivery_id,
                    "state": DeliveryState.COMPLETED.value,
                    "outcome": "recovered",
                }
        except (OSError, ValueError, KeyError, TypeError, WorkoraError) as exc:
            journal["resume_state"] = str(journal["state"])
            journal = transition(journal, DeliveryState.RECOVERY_REQUIRED)
            journal["failure_class"] = type(exc).__name__
            write_journal(root, tenant_id, journal)
            return {
                "delivery_id": delivery_id,
                "state": DeliveryState.RECOVERY_REQUIRED.value,
                "outcome": "escalation_required",
            }
        return {"delivery_id": delivery_id, "state": state.value, "outcome": "unchanged"}

    def _ensure_journal_metadata(self, journal: dict[str, Any]) -> None:
        """Ensure each journal-bound metadata record and related supersession is exact."""
        for raw in journal["artifact_records"]:
            record = _deserialize_artifact(raw)
            self._registry.ensure_artifact(record)
            if record.parent_artifact_id is not None:
                parent = self._registry.get_artifact(record.parent_artifact_id)
                if parent is not None and parent.replaced_by_artifact_id != record.artifact_id:
                    self._registry.mark_artifact_replaced(
                        record.parent_artifact_id, record.artifact_id
                    )
                elif parent is not None:
                    self._registry.record_audit(
                        "ARTIFACT_SUPERSEDED",
                        record.parent_artifact_id,
                        {"replaced_by": record.artifact_id},
                        idempotency_key=(
                            f"artifact-superseded:{self._registry.tenant_id}:"
                            f"{record.parent_artifact_id}:{record.artifact_id}"
                        ),
                    )
        package = _deserialize_package(journal["package_record"])
        self._registry.ensure_package(package)

    def recover_incomplete_deliveries(self) -> tuple[dict[str, str], ...]:
        """Reconcile only journals owned by this service's verified registry tenant."""
        root = require_isolated_local_storage(self._storage, label="DeliveryService")
        tenant_id = self._registry.tenant_id
        with storage_lifecycle_lock(root, root / "delivery_journal" / "_root_lock"):
            results: list[dict[str, str]] = []
            for journal in list_journals(root, tenant_id):
                results.append(self._recover_journal(journal))
            return tuple(results)

    def retrieve_artifact(self, artifact_id: str) -> tuple[ArtifactRecord, bytes]:
        """Retrieve a registered artifact's metadata and verified bytes safely."""
        validate_identifier(artifact_id, label="artifact_id")
        rec = self._registry.get_artifact(artifact_id)
        if rec is None or rec.publication_status is PublicationStatus.DELETED:
            raise ProcessingError(
                f"Artifact not available: '{artifact_id}'.",
                code=ErrorCode.FILE_NOT_FOUND,
            )
        try:
            data = self._storage.retrieve_input(rec.storage_key)
        except SecurityError:
            raise
        return rec, data

    def retrieve_package(self, package_id: str) -> PackageRecord:
        """Retrieve metadata for a registered delivery package."""
        validate_identifier(package_id, label="package_id")
        pkg = self._registry.get_package(package_id)
        if pkg is None or pkg.publication_status is PublicationStatus.DELETED:
            raise ProcessingError(
                f"Package not available: '{package_id}'.",
                code=ErrorCode.FILE_NOT_FOUND,
            )
        return pkg

    def run_cleanup(
        self,
        *,
        dry_run: bool = True,
        now: datetime | None = None,
        active_recovery_exec_ids: frozenset[str] = frozenset(),
    ) -> CleanupReport:
        """Serialize retention cleanup with package publication and recovery."""
        root = require_isolated_local_storage(self._storage, label="DeliveryService.run_cleanup")
        with storage_lifecycle_lock(root, root / "delivery_journal" / "_root_lock"):
            return self._run_cleanup(
                dry_run=dry_run,
                now=now,
                active_recovery_exec_ids=active_recovery_exec_ids,
            )

    def _run_cleanup(
        self,
        *,
        dry_run: bool = True,
        now: datetime | None = None,
        active_recovery_exec_ids: frozenset[str] = frozenset(),
    ) -> CleanupReport:
        """Execute auditable, idempotent retention cleanup (never deletes unexpired/immutable)."""
        root = require_isolated_local_storage(self._storage, label="DeliveryService.run_cleanup")
        ref_now = now if now is not None else utc_now()
        actions: list[CleanupAction] = []
        removed = 0
        skipped = 0
        failed = 0
        reclaimed = 0

        # 1. Expired packages.
        for pkg in self._registry.list_packages():
            if pkg.publication_status is PublicationStatus.DELETED:
                continue
            if pkg.execution_id in active_recovery_exec_ids:
                skipped += 1
                actions.append(
                    CleanupAction(
                        "PACKAGE",
                        pkg.package_id,
                        pkg.directory_key or pkg.zip_key or "",
                        "SKIP_ACTIVE_RECOVERY",
                        "Protected by active recovery execution.",
                    )
                )
                continue
            if pkg.retention_until is None or ref_now < pkg.retention_until:
                skipped += 1
                actions.append(
                    CleanupAction(
                        "PACKAGE",
                        pkg.package_id,
                        pkg.directory_key or pkg.zip_key or "",
                        "SKIP_UNEXPIRED",
                        "Within configured retention period.",
                    )
                )
                continue
            if (
                self._config.retention.protect_published_immutable
                and pkg.publication_status is PublicationStatus.PUBLISHED
            ):
                skipped += 1
                actions.append(
                    CleanupAction(
                        "PACKAGE",
                        pkg.package_id,
                        pkg.directory_key or pkg.zip_key or "",
                        "SKIP_IMMUTABLE_PUBLISHED",
                        "Published immutable version protected by retention policy.",
                    )
                )
                continue

            pkg_root = root / "deliveries" / pkg.job_id / pkg.package_id / pkg.package_version
            rel_key = pkg_root.relative_to(root).as_posix()
            if dry_run:
                removed += 1
                actions.append(
                    CleanupAction(
                        "PACKAGE", pkg.package_id, rel_key, "DRY_RUN_DELETE", "Retention expired."
                    )
                )
                continue
            try:
                sz = 0
                if pkg_root.exists() and not pkg_root.is_symlink():
                    sz = sum(
                        p.stat().st_size
                        for p in pkg_root.rglob("*")
                        if p.is_file() and not p.is_symlink()
                    )
                    _cnt, del_errs = safe_rmtree_under_root(root, pkg_root)
                    if del_errs:
                        failed += 1
                        actions.append(
                            CleanupAction(
                                "PACKAGE",
                                pkg.package_id,
                                rel_key,
                                "DELETE_FAILED",
                                "Cleanup failed under descriptor-relative validation.",
                                succeeded=False,
                            )
                        )
                        continue
                self._registry.mark_package_deleted(pkg.package_id, "Retention expired.")
                removed += 1
                reclaimed += sz
                actions.append(
                    CleanupAction(
                        "PACKAGE", pkg.package_id, rel_key, "DELETED", "Retention expired.", sz
                    )
                )
            except OSError as exc:
                failed += 1
                actions.append(
                    CleanupAction(
                        "PACKAGE",
                        pkg.package_id,
                        rel_key,
                        "DELETE_FAILED",
                        f"OS error: {type(exc).__name__}",
                        succeeded=False,
                    )
                )

        # 2. Stale temporary staging directories.
        tmp_root = root / "tmp"
        protected_stages: set[str] = set()
        journal_scan_ok = True
        try:
            for journal in list_journals(root, self._registry.tenant_id):
                if journal["state"] != DeliveryState.COMPLETED.value:
                    protected_stages.add(str(journal["stage_dir"]))
        except (OSError, ValueError, WorkoraError):
            journal_scan_ok = False
            failed += 1
            actions.append(
                CleanupAction(
                    "DELIVERY_JOURNAL",
                    "tenant_scope",
                    "",
                    "SKIP_TEMP_CLEANUP",
                    "A journal could not be validated; temporary cleanup is blocked.",
                    succeeded=False,
                )
            )
        if tmp_root.exists() and not tmp_root.is_symlink():
            cutoff = ref_now - timedelta(hours=self._config.retention.temp_retention_hours)
            for job_dir in sorted(tmp_root.iterdir()):
                if not job_dir.is_dir() or job_dir.is_symlink():
                    continue
                for exec_dir in sorted(job_dir.iterdir()):
                    if not exec_dir.is_dir() or exec_dir.is_symlink():
                        continue
                    if exec_dir.name in active_recovery_exec_ids:
                        skipped += 1
                        continue
                    exec_prefix = exec_dir.relative_to(root).as_posix() + "/"
                    if not journal_scan_ok or any(
                        stage.startswith(exec_prefix) for stage in protected_stages
                    ):
                        skipped += 1
                        actions.append(
                            CleanupAction(
                                "TEMP_DIR",
                                exec_dir.name,
                                exec_dir.relative_to(root).as_posix(),
                                "SKIP_DELIVERY_RECOVERY",
                                "Protected by an incomplete delivery journal.",
                            )
                        )
                        continue
                    mtime = datetime.fromtimestamp(exec_dir.stat().st_mtime, tz=ref_now.tzinfo)
                    if mtime >= cutoff:
                        skipped += 1
                        continue
                    rel_key = exec_dir.relative_to(root).as_posix()
                    if dry_run:
                        removed += 1
                        actions.append(
                            CleanupAction(
                                "TEMP_DIR", exec_dir.name, rel_key, "DRY_RUN_DELETE", "Stale tmp."
                            )
                        )
                        continue
                    try:
                        sz = sum(
                            p.stat().st_size
                            for p in exec_dir.rglob("*")
                            if p.is_file() and not p.is_symlink()
                        )
                        _cnt, del_errs = safe_rmtree_under_root(root, exec_dir)
                        if del_errs:
                            failed += 1
                            actions.append(
                                CleanupAction(
                                    "TEMP_DIR",
                                    exec_dir.name,
                                    rel_key,
                                    "DELETE_FAILED",
                                    "Cleanup failed under descriptor-relative validation.",
                                    succeeded=False,
                                )
                            )
                            continue
                        removed += 1
                        reclaimed += sz
                        actions.append(
                            CleanupAction(
                                "TEMP_DIR", exec_dir.name, rel_key, "DELETED", "Stale tmp.", sz
                            )
                        )
                    except OSError as exc:
                        failed += 1
                        actions.append(
                            CleanupAction(
                                "TEMP_DIR",
                                exec_dir.name,
                                rel_key,
                                "DELETE_FAILED",
                                f"OS error: {type(exc).__name__}",
                                succeeded=False,
                            )
                        )

        report = CleanupReport(
            dry_run=dry_run,
            actions=tuple(actions),
            total_removed=removed,
            total_skipped=skipped,
            total_failed=failed,
            bytes_reclaimed=reclaimed,
        )
        self._registry.record_audit(
            "RETENTION_CLEANUP",
            "workspace",
            {
                "dry_run": dry_run,
                "removed": removed,
                "skipped": skipped,
                "failed": failed,
                "bytes_reclaimed": reclaimed,
            },
        )
        return report
