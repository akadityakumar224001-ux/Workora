"""Output discovery, format/safety validation, and deterministic layout mapping (E9 §4-§5)."""

from __future__ import annotations

import json
import mimetypes
import zipfile
from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.core.security import sanitize_filename
from workora_engine.delivery.models import (
    ArtifactRecord,
    ArtifactType,
    ArtifactValidationIssue,
    ArtifactValidationStatus,
    DeliveryFolderRule,
    DeliveryPackageConfig,
    DeliveryReason,
    DiscoveredArtifact,
    PublicationStatus,
)
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.storage.local import LocalStorageBackend

_DISALLOWED_EXTENSIONS = frozenset(
    {".sh", ".bash", ".exe", ".dll", ".bat", ".cmd", ".ps1", ".py", ".js", ".vbs", ".msi"}
)

DEFAULT_FOLDER_RULES: tuple[DeliveryFolderRule, ...] = (
    DeliveryFolderRule(
        folder="01_PRIMARY_OUTPUTS",
        artifact_type=ArtifactType.CONSOLIDATED_DATA,
        match_names=("consolidated_csv", "consolidated_xlsx", "consolidated_data"),
    ),
    DeliveryFolderRule(
        folder="01_PRIMARY_OUTPUTS",
        artifact_type=ArtifactType.PROCESSED_DATA,
        match_names=("retained_records", "retained_records_xlsx", "merged_records"),
    ),
    DeliveryFolderRule(
        folder="02_QUALITY_REPORTS",
        artifact_type=ArtifactType.QUALITY_REPORT,
        match_names=(
            "overall_quality_summary",
            "quality_scorecard",
            "dimension_quality_report",
            "column_quality_report",
            "rule_execution_report",
            "suggested_corrections",
        ),
    ),
    DeliveryFolderRule(
        folder="03_RECONCILIATION",
        artifact_type=ArtifactType.RECONCILIATION_REPORT,
        match_names=(
            "reconciliation_summary",
            "reconciliation_results",
            "reconciliation_results_xlsx",
            "unmatched_source_a",
            "unmatched_source_b",
            "ambiguous_matches",
        ),
    ),
    DeliveryFolderRule(
        folder="03_RECONCILIATION",
        artifact_type=ArtifactType.DUPLICATE_REPORT,
        match_names=(
            "deduplication_summary",
            "duplicate_groups",
            "exact_duplicates",
            "probable_duplicates_review",
            "conflicting_records",
        ),
    ),
    DeliveryFolderRule(
        folder="04_EXCEPTIONS",
        artifact_type=ArtifactType.EXCEPTION_REPORT,
        match_names=(
            "exception_register",
            "exception_register_xlsx",
            "critical_exceptions",
            "rejected_records",
            "records_requiring_review",
            "exceptions",
        ),
    ),
    DeliveryFolderRule(
        folder="05_AUDIT_AND_LINEAGE",
        artifact_type=ArtifactType.AUDIT_REPORT,
        match_names=(
            "lineage_audit",
            "field_lineage",
            "transformation_summary",
            "source_to_output_integrity",
            "unmapped_columns",
        ),
    ),
    DeliveryFolderRule(
        folder="05_AUDIT_AND_LINEAGE",
        artifact_type=ArtifactType.EXECUTION_SUMMARY,
        match_names=("execution_summary",),
    ),
    DeliveryFolderRule(
        folder="05_AUDIT_AND_LINEAGE",
        artifact_type=ArtifactType.MANIFEST,
        match_names=("execution_manifest", "pipeline_manifest"),
    ),
)


def _infer_mime(path: Path, fmt: str) -> str:
    known = {
        "csv": "text/csv",
        "json": "application/json",
        "txt": "text/plain",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "parquet": "application/vnd.apache.parquet",
        "zip": "application/zip",
    }
    if fmt.lower() in known:
        return known[fmt.lower()]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _match_rule(
    logical_name: str, rules: Sequence[DeliveryFolderRule]
) -> tuple[str, ArtifactType, str | None, bool]:
    for rule in rules:
        if logical_name in rule.match_names:
            return rule.folder, rule.artifact_type, rule.business_filename, rule.required
    return "06_SUPPORTING_FILES/additional_outputs", ArtifactType.SUPPORTING_DOCUMENT, None, False


def _validate_format_content(path: Path, fmt: str) -> tuple[bool, str]:
    suffix = path.suffix.lower()
    if suffix in _DISALLOWED_EXTENSIONS:
        return False, f"Disallowed executable/script extension: {suffix}"
    if fmt == "json" or suffix == ".json":
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return False, f"Invalid JSON content: {type(exc).__name__}"
    elif fmt == "xlsx" or suffix == ".xlsx":
        if not zipfile.is_zipfile(path):
            return False, "XLSX file does not have a valid ZIP/OOXML container."
    elif fmt == "csv" or suffix == ".csv":
        try:
            with path.open("rb") as handle:
                sample = handle.read(4096)
            if b"\x00" in sample:
                return False, "CSV file contains unexpected NUL bytes."
            sample.decode("utf-8", errors="strict")
        except (OSError, UnicodeDecodeError) as exc:
            return False, f"CSV content validation failed: {type(exc).__name__}"
    return True, "ok"


def _unique_package_path(folder: str, filename: str, used: set[str]) -> str:
    safe_name = sanitize_filename(filename)
    candidate = f"{folder}/{safe_name}"
    if candidate not in used:
        used.add(candidate)
        return candidate
    stem = Path(safe_name).stem
    suffix = Path(safe_name).suffix
    idx = 2
    while True:
        alt = f"{folder}/{stem}_{idx}{suffix}"
        if alt not in used:
            used.add(alt)
            return alt
        idx += 1


def _infer_stage_from_key(storage_key: str) -> str:
    if "/consolidation/" in storage_key or "/consolidated" in storage_key:
        return "STANDARDISATION_CONSOLIDATION"
    if "/deduplication/" in storage_key or "/reconciliation/" in storage_key:
        return "DEDUPLICATION_RECONCILIATION"
    if "/quality/" in storage_key:
        return "DATA_QUALITY_ASSESSMENT"
    if "/pipeline/" in storage_key:
        return "DELIVERY_PREPARATION"
    return "UNKNOWN_STAGE"


def discover_and_validate_outputs(
    *,
    job_id: str,
    execution_id: str,
    output_entries: Sequence[Mapping[str, Any]],
    storage: LocalStorageBackend,
    config: DeliveryPackageConfig,
    package_version: str,
    delivery_reason: DeliveryReason = DeliveryReason.ORIGINAL_EXECUTION,
    parent_artifacts_by_name: Mapping[str, str] | None = None,
) -> tuple[tuple[DiscoveredArtifact, ...], tuple[ArtifactValidationIssue, ...]]:
    """Discover, validate, hash, and map E8 outputs without overwriting colliding names."""
    rules = config.folder_rules if config.folder_rules else DEFAULT_FOLDER_RULES
    allowed_exts = {e.lower() for e in config.allowed_extensions}
    now = utc_now()
    ret_until = now + timedelta(days=config.retention.artifact_retention_days)
    used_paths: set[str] = set()
    discovered: list[DiscoveredArtifact] = []
    issues: list[ArtifactValidationIssue] = []
    seen_storage_keys: set[str] = set()

    if len(output_entries) > config.max_artifacts:
        raise ProcessingError(
            f"Artifact count ({len(output_entries)}) exceeds limit ({config.max_artifacts}).",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )

    for entry in sorted(
        output_entries,
        key=lambda e: (str(e.get("storage_key", "")), str(e.get("artifact_id", ""))),
    ):
        logical_name = str(entry.get("artifact_id", "")).strip()
        storage_key = str(entry.get("storage_key", "")).strip()
        expected_sha = str(entry.get("sha256", "")).strip()
        fmt = str(entry.get("format", "")).strip().lower()
        rec_count = entry.get("record_count")

        if not storage_key or storage_key in seen_storage_keys:
            continue
        seen_storage_keys.add(storage_key)

        filename = Path(storage_key).name
        if filename.startswith(".") or ".tmp_" in filename:
            issues.append(
                ArtifactValidationIssue(
                    logical_name,
                    storage_key,
                    ErrorCode.UNSUPPORTED_FORMAT.value,
                    "ERROR",
                    "Temporary or hidden file rejected from delivery.",
                )
            )
            continue

        folder, art_type, override_name, is_req = _match_rule(logical_name, rules)
        if not config.include_audit_info and art_type in {
            ArtifactType.AUDIT_REPORT,
            ArtifactType.MANIFEST,
        }:
            continue

        try:
            path = storage.resolve_internal_path(storage_key)
        except (SecurityError, Exception) as exc:
            issues.append(
                ArtifactValidationIssue(
                    logical_name,
                    storage_key,
                    ErrorCode.FILE_NOT_FOUND.value,
                    "ERROR",
                    f"Artifact missing or inaccessible: {type(exc).__name__}",
                )
            )
            continue

        ext = path.suffix.lower()
        if ext in _DISALLOWED_EXTENSIONS or (allowed_exts and ext not in allowed_exts):
            issues.append(
                ArtifactValidationIssue(
                    logical_name,
                    storage_key,
                    ErrorCode.UNSUPPORTED_FORMAT.value,
                    "ERROR",
                    f"Unsupported or unsafe artifact extension '{ext}'.",
                )
            )
            continue

        size = path.stat().st_size
        if size == 0 and not config.allow_empty_files:
            issues.append(
                ArtifactValidationIssue(
                    logical_name,
                    storage_key,
                    ErrorCode.EMPTY_FILE.value,
                    "ERROR",
                    "Artifact file is empty and empty files are disallowed.",
                )
            )
            continue
        if size > config.max_single_file_bytes:
            issues.append(
                ArtifactValidationIssue(
                    logical_name,
                    storage_key,
                    ErrorCode.FILE_TOO_LARGE.value,
                    "ERROR",
                    f"Artifact exceeds max_single_file_bytes ({config.max_single_file_bytes}).",
                )
            )
            continue

        fmt_ok, fmt_msg = _validate_format_content(path, fmt or ext.lstrip("."))
        if not fmt_ok:
            issues.append(
                ArtifactValidationIssue(
                    logical_name,
                    storage_key,
                    ErrorCode.CORRUPTED_FILE.value,
                    "ERROR",
                    fmt_msg,
                )
            )
            continue

        actual_sha, actual_size = compute_sha256_file(path)
        if expected_sha and actual_sha != expected_sha:
            issues.append(
                ArtifactValidationIssue(
                    logical_name,
                    storage_key,
                    ErrorCode.OUTPUT_VALIDATION_ERROR.value,
                    "ERROR",
                    "Registered SHA-256 checksum mismatch.",
                )
            )
            continue

        # Collision-free deterministic filename inside delivery folder.
        stage_label = _infer_stage_from_key(storage_key)
        desired_name = override_name if override_name else filename
        if logical_name in {"execution_manifest", "exceptions", "lineage_audit"}:
            stage_slug = stage_label.lower().split("_")[0]
            desired_name = f"{stage_slug}_{desired_name}"
        pkg_rel_path = _unique_package_path(folder, desired_name, used_paths)

        # Unique registry artifact_id derived from execution + storage key + version.
        art_digest = canonical_sha256(
            {
                "execution_id": execution_id,
                "storage_key": storage_key,
                "package_version": package_version,
            }
        )
        art_id = f"art_{art_digest[:16]}"
        parent_id = (
            parent_artifacts_by_name.get(f"{stage_label}:{logical_name}")
            if parent_artifacts_by_name is not None
            else None
        )
        record = ArtifactRecord(
            artifact_id=art_id,
            execution_id=execution_id,
            job_id=job_id,
            artifact_name=Path(pkg_rel_path).name,
            logical_name=logical_name or Path(filename).stem,
            artifact_type=art_type,
            original_filename=filename,
            storage_key=storage_key,
            file_format=fmt or ext.lstrip("."),
            mime_type=_infer_mime(path, fmt or ext.lstrip(".")),
            size_bytes=actual_size,
            sha256=actual_sha,
            created_at=now,
            artifact_version=package_version,
            source_stage=stage_label,
            lineage_ref=f"{execution_id}:{stage_label}:{logical_name}",
            validation_status=ArtifactValidationStatus.VALID,
            publication_status=PublicationStatus.STAGED,
            retention_until=ret_until,
            parent_artifact_id=parent_id,
            version_reason=delivery_reason.value,
            record_count=int(rec_count) if rec_count is not None else None,
        )
        discovered.append(
            DiscoveredArtifact(
                artifact=record,
                package_relative_path=pkg_rel_path,
                is_required=is_req,
            )
        )

    # Enforce mandatory artifact types explicitly (never silently omit required outputs!).
    found_types = {d.artifact.artifact_type for d in discovered}
    for req_type in config.required_artifact_types:
        if req_type not in found_types:
            issues.append(
                ArtifactValidationIssue(
                    req_type.value,
                    "",
                    ErrorCode.OUTPUT_VALIDATION_ERROR.value,
                    "CRITICAL",
                    f"Required artifact category '{req_type.value}' is missing.",
                )
            )

    return tuple(discovered), tuple(issues)
