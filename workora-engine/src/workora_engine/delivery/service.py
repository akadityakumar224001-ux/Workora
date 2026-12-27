"""Safe publication, versioning, retrieval, and retention cleanup service (Milestone E9)."""

from __future__ import annotations

import json
import os
import shutil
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
)
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.core.security import validate_identifier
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
from workora_engine.delivery.registry import ArtifactRegistry
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.storage.local import LocalStorageBackend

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
        """Discover outputs from an E8 pipeline_manifest.json, verify, and publish atomically."""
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
                    "storage_key": summary_sibling.relative_to(self._storage.root_dir).as_posix(),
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

        pkg_digest = canonical_sha256(
            {
                "job_id": job_id,
                "execution_id": exec_id,
                "version": pkg_version,
                "reason": delivery_reason.value,
                "config_fp": cfg.config_fingerprint(),
            }
        )
        package_id = f"pkg_{pkg_digest[:16]}"
        staging = (
            self._storage.root_dir / "tmp" / job_id / exec_id / "delivery_staging" / package_id
        )
        dest_root = self._storage.root_dir / "deliveries" / job_id / package_id / pkg_version
        if dest_root.exists():
            raise ProcessingError(
                f"Immutable delivery destination already exists: {pkg_version}",
                code=ErrorCode.DUPLICATE_EXECUTION,
            )

        staging.mkdir(parents=True, exist_ok=True)
        os.chmod(staging, 0o700)
        published = False
        build_zip = cfg.format in {PackageFormat.ZIP, PackageFormat.BOTH}
        keep_dir = cfg.format in {PackageFormat.DIRECTORY, PackageFormat.BOTH}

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

            dest_root.mkdir(parents=True, exist_ok=True)
            os.chmod(dest_root, 0o700)
            dir_key: str | None = None
            zip_key: str | None = None
            if keep_dir:
                dest_dir = dest_root / cfg.package_root_name
                os.replace(pkg_dir, dest_dir)
                dir_key = dest_dir.relative_to(self._storage.root_dir).as_posix()
                manifest_key = f"{dir_key}/DELIVERY_MANIFEST.json"
                readme_key = f"{dir_key}/README.txt"
            else:
                # Persist manifest and README sidecar when only ZIP is requested.
                m_dest = dest_root / "DELIVERY_MANIFEST.json"
                r_dest = dest_root / "README.txt"
                os.replace(pkg_dir / "DELIVERY_MANIFEST.json", m_dest)
                os.replace(pkg_dir / "README.txt", r_dest)
                manifest_key = m_dest.relative_to(self._storage.root_dir).as_posix()
                readme_key = r_dest.relative_to(self._storage.root_dir).as_posix()

            if zip_path is not None:
                dest_zip = dest_root / zip_path.name
                os.replace(zip_path, dest_zip)
                zip_key = dest_zip.relative_to(self._storage.root_dir).as_posix()

            now = utc_now()
            ret_until = now + timedelta(days=cfg.retention.package_retention_days)
            published_artifacts: list[ArtifactRecord] = []
            for item in discovered:
                pub_rec = replace(item.artifact, publication_status=PublicationStatus.PUBLISHED)
                self._registry.register_artifact(pub_rec)
                if pub_rec.parent_artifact_id is not None:
                    self._registry.mark_artifact_replaced(
                        pub_rec.parent_artifact_id, pub_rec.artifact_id
                    )
                published_artifacts.append(pub_rec)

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
            )
            self._registry.register_package(pkg_rec)
            published = True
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
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            if not published and dest_root.exists():
                shutil.rmtree(dest_root, ignore_errors=True)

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
        """Execute auditable, idempotent retention cleanup (never deletes unexpired/immutable)."""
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

            pkg_root = (
                self._storage.root_dir
                / "deliveries"
                / pkg.job_id
                / pkg.package_id
                / pkg.package_version
            )
            rel_key = pkg_root.relative_to(self._storage.root_dir).as_posix()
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
                if pkg_root.exists():
                    sz = sum(p.stat().st_size for p in pkg_root.rglob("*") if p.is_file())
                    shutil.rmtree(pkg_root)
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
        tmp_root = self._storage.root_dir / "tmp"
        if tmp_root.exists():
            cutoff = ref_now - timedelta(hours=self._config.retention.temp_retention_hours)
            for job_dir in sorted(tmp_root.iterdir()):
                if not job_dir.is_dir():
                    continue
                for exec_dir in sorted(job_dir.iterdir()):
                    if not exec_dir.is_dir():
                        continue
                    if exec_dir.name in active_recovery_exec_ids:
                        skipped += 1
                        continue
                    mtime = datetime.fromtimestamp(exec_dir.stat().st_mtime, tz=ref_now.tzinfo)
                    if mtime >= cutoff:
                        skipped += 1
                        continue
                    rel_key = exec_dir.relative_to(self._storage.root_dir).as_posix()
                    if dry_run:
                        removed += 1
                        actions.append(
                            CleanupAction(
                                "TEMP_DIR", exec_dir.name, rel_key, "DRY_RUN_DELETE", "Stale tmp."
                            )
                        )
                        continue
                    try:
                        sz = sum(p.stat().st_size for p in exec_dir.rglob("*") if p.is_file())
                        shutil.rmtree(exec_dir)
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
