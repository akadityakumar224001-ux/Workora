"""Deterministic streaming delivery packager and independent verifier (Milestone E9 §6-§8)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from workora_engine.core.exceptions import ErrorCode, ProcessingError, SecurityError
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.delivery.models import (
    DELIVERY_MANIFEST_VERSION,
    DeliveryManifest,
    DeliveryManifestArtifact,
    DeliveryPackageConfig,
    DeliveryReason,
    DiscoveredArtifact,
    PackageVerificationResult,
)
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.storage.local import LocalStorageBackend

_CHUNK_BYTES = 65_536
_DETERMINISTIC_ZIP_DT = (2020, 1, 1, 0, 0, 0)
# Highly repetitive CSVs legitimately compress >200x; max_package_bytes caps total expansion.
_MAX_ZIP_RATIO = 1000.0
_MANIFEST_NAME = "DELIVERY_MANIFEST.json"
_README_NAME = "README.txt"


def _is_safe_archive_entry(name: str) -> bool:
    if not name or "\x00" in name or "\\" in name:
        return False
    p_win = PureWindowsPath(name)
    p_pos = PurePosixPath(name)
    if p_pos.is_absolute() or p_win.is_absolute() or p_win.drive:
        return False
    if ".." in p_pos.parts or "." in p_pos.parts:
        return False
    if any(part.startswith(".") for part in p_pos.parts):
        return False
    return True


def _stream_copy_and_hash(src: Path, dst: Path, *, max_bytes: int) -> tuple[str, int]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(dst.parent, 0o700)
    digest = hashlib.sha256()
    total = 0
    with src.open("rb") as inp, dst.open("wb") as out:
        while True:
            chunk = inp.read(_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ProcessingError(
                    "Artifact exceeded streaming copy limit.",
                    code=ErrorCode.FILE_TOO_LARGE,
                )
            digest.update(chunk)
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    os.chmod(dst, 0o600)
    return digest.hexdigest(), total


def compute_content_tree_hash(entries: Sequence[tuple[str, str, int]]) -> str:
    """Compute SHA-256 over sorted `(rel_path, sha256, size_bytes)` excluding manifest itself."""
    ordered = sorted(entries, key=lambda item: item[0])
    return canonical_sha256(
        [{"path": p, "sha256": h, "size_bytes": s} for p, h, s in ordered]
    )


def render_delivery_readme(
    *,
    package_id: str,
    package_version: str,
    job_id: str,
    execution_id: str,
    execution_status: str,
    pipeline_version: str,
    artifacts: Sequence[DiscoveredArtifact],
    quality_summary: Mapping[str, Any],
    exception_summary: Mapping[str, Any],
    warnings: Sequence[str],
) -> str:
    """Render a business-friendly plain-text delivery summary using actual E8 metrics."""
    lines = [
        "WORKORA DELIVERY PACKAGE SUMMARY",
        "=" * 40,
        f"Package ID:       {package_id}",
        f"Package Version:  {package_version}",
        f"Job ID:           {job_id}",
        f"Execution ID:     {execution_id}",
        f"Pipeline Version: {pipeline_version}",
        f"Execution Status: {execution_status}",
        "",
        "INCLUDED OUTPUTS",
        "-" * 40,
    ]
    for item in sorted(artifacts, key=lambda d: d.package_relative_path):
        lines.append(
            f"- {item.package_relative_path} "
            f"[{item.artifact.artifact_type.value}, {item.artifact.size_bytes} bytes]"
        )

    lines.extend(["", "QUALITY SUMMARY", "-" * 40])
    if quality_summary:
        lines.append(f"Quality Status:   {quality_summary.get('quality_status', 'UNAVAILABLE')}")
        lines.append(f"Overall Score:    {quality_summary.get('overall_score', 'N/A')}")
        lines.append(f"Records Assessed: {quality_summary.get('total_records_assessed', 'N/A')}")
        lines.append(f"Total Issues:     {quality_summary.get('total_issues', 'N/A')}")
    else:
        lines.append("Quality summary metrics were not supplied for this package.")

    lines.extend(["", "EXCEPTIONS & WARNINGS", "-" * 40])
    if exception_summary:
        for sev, count in sorted(exception_summary.items()):
            lines.append(f"- {sev}: {count}")
    else:
        lines.append("- No exception counts recorded.")
    if warnings:
        lines.append("")
        lines.append("Warnings:")
        for w in warnings[:25]:
            lines.append(f"  * {w}")

    lines.extend(
        [
            "",
            "INTEGRITY VERIFICATION",
            "-" * 40,
            "Verify this package using Workora:",
            "  python3 -m workora_engine verify-package <path-to-directory-or-zip>",
            "",
            "All artifact SHA-256 checksums are listed in DELIVERY_MANIFEST.json.",
            "Please review all exception reports and warnings before business sign-off.",
        ]
    )
    return "\n".join(lines) + "\n"


def stage_delivery_package(
    *,
    staging_dir: Path,
    config: DeliveryPackageConfig,
    package_id: str,
    package_version: str,
    version_number: int,
    job_id: str,
    execution_id: str,
    execution_status: str,
    pipeline_version: str,
    config_fingerprint: str,
    delivery_reason: DeliveryReason,
    parent_package_id: str | None,
    discovered: Sequence[DiscoveredArtifact],
    storage: LocalStorageBackend,
    quality_summary: Mapping[str, Any],
    exception_summary: Mapping[str, Any],
    warnings: Sequence[str],
    validation_results: Mapping[str, Any],
    build_zip: bool,
) -> tuple[Path, Path | None, DeliveryManifest, str, str | None, int]:
    """Build directory package and optional streaming ZIP in isolated staging directory."""
    root_name = config.package_root_name
    if not _is_safe_archive_entry(root_name):
        raise SecurityError(
            f"Unsafe package_root_name: {root_name!r}",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    pkg_dir = staging_dir / root_name
    pkg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(pkg_dir, 0o700)

    total_bytes = 0
    tree_entries: list[tuple[str, str, int]] = []
    manifest_artifacts: list[DeliveryManifestArtifact] = []

    for item in sorted(discovered, key=lambda d: d.package_relative_path):
        rel = item.package_relative_path
        if not _is_safe_archive_entry(rel):
            raise SecurityError(
                f"Unsafe package entry path rejected: {rel!r}",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            )
        src_path = storage.resolve_internal_path(item.artifact.storage_key)
        dst_path = pkg_dir / rel
        copied_sha, copied_size = _stream_copy_and_hash(
            src_path, dst_path, max_bytes=config.max_single_file_bytes
        )
        if copied_sha != item.artifact.sha256:
            raise ProcessingError(
                f"Artifact changed while staging package: '{item.artifact.artifact_id}'.",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )
        total_bytes += copied_size
        if total_bytes > config.max_package_bytes:
            raise ProcessingError(
                f"Delivery package exceeded max_package_bytes ({config.max_package_bytes}).",
                code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
            )
        tree_entries.append((rel, copied_sha, copied_size))
        manifest_artifacts.append(
            DeliveryManifestArtifact(
                artifact_id=item.artifact.artifact_id,
                artifact_name=item.artifact.artifact_name,
                artifact_type=item.artifact.artifact_type.value,
                package_path=rel,
                file_format=item.artifact.file_format,
                size_bytes=copied_size,
                sha256=copied_sha,
                artifact_version=item.artifact.artifact_version,
                source_stage=item.artifact.source_stage,
                record_count=item.artifact.record_count,
            )
        )

    readme_text = render_delivery_readme(
        package_id=package_id,
        package_version=package_version,
        job_id=job_id,
        execution_id=execution_id,
        execution_status=execution_status,
        pipeline_version=pipeline_version,
        artifacts=discovered,
        quality_summary=quality_summary,
        exception_summary=exception_summary,
        warnings=warnings,
    )
    readme_bytes = readme_text.encode("utf-8")
    readme_path = pkg_dir / _README_NAME
    readme_path.write_bytes(readme_bytes)
    os.chmod(readme_path, 0o600)
    readme_sha = hashlib.sha256(readme_bytes).hexdigest()
    total_bytes += len(readme_bytes)
    tree_entries.append((_README_NAME, readme_sha, len(readme_bytes)))

    tree_sha = compute_content_tree_hash(tree_entries)
    manifest = DeliveryManifest(
        manifest_version=DELIVERY_MANIFEST_VERSION,
        job_id=job_id,
        execution_id=execution_id,
        package_id=package_id,
        package_version=package_version,
        version_number=version_number,
        delivery_reason=delivery_reason.value,
        parent_package_id=parent_package_id,
        created_at=utc_now().isoformat(),
        pipeline_version=pipeline_version,
        config_fingerprint=config_fingerprint,
        execution_status=execution_status,
        artifacts=tuple(manifest_artifacts),
        quality_summary=dict(quality_summary),
        exception_summary=dict(exception_summary),
        warning_summary=tuple(warnings),
        content_tree_sha256=tree_sha,
        validation_results=dict(validation_results),
    )
    manifest_bytes = json.dumps(
        manifest.to_dict(), sort_keys=True, indent=2, ensure_ascii=True
    ).encode("utf-8")
    manifest_path = pkg_dir / _MANIFEST_NAME
    manifest_path.write_bytes(manifest_bytes)
    os.chmod(manifest_path, 0o600)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    total_bytes += len(manifest_bytes)
    if total_bytes > config.max_package_bytes:
        raise ProcessingError(
            f"Delivery package exceeded max_package_bytes ({config.max_package_bytes}).",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )

    zip_path: Path | None = None
    zip_sha: str | None = None
    if build_zip:
        zip_path = staging_dir / f"{root_name}_{package_id}.zip"
        files_to_zip = sorted(
            (p for p in pkg_dir.rglob("*") if p.is_file()),
            key=lambda p: p.relative_to(pkg_dir).as_posix(),
        )
        with zipfile.ZipFile(
            zip_path,
            mode="w",
            compression=config.zip_compression,
            compresslevel=config.zip_compresslevel,
            allowZip64=True,
        ) as zf:
            for fpath in files_to_zip:
                rel_in_pkg = fpath.relative_to(pkg_dir).as_posix()
                arcname = f"{root_name}/{rel_in_pkg}"
                if not _is_safe_archive_entry(arcname):
                    raise SecurityError(
                        f"Unsafe ZIP entry rejected: {arcname!r}",
                        code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    )
                info = zipfile.ZipInfo(filename=arcname, date_time=_DETERMINISTIC_ZIP_DT)
                info.compress_type = config.zip_compression
                info.external_attr = 0o600 << 16
                with fpath.open("rb") as src_h, zf.open(info, "w") as dst_h:
                    while True:
                        chunk = src_h.read(_CHUNK_BYTES)
                        if not chunk:
                            break
                        dst_h.write(chunk)
        os.chmod(zip_path, 0o600)
        zip_sha, _ = compute_sha256_file(zip_path)

    return pkg_dir, zip_path, manifest, manifest_sha, zip_sha, total_bytes


def verify_delivery_package(
    package_path: Path,
    *,
    expected_manifest_sha256: str | None = None,
    max_package_bytes: int = 1_073_741_824,
) -> PackageVerificationResult:
    """Independently verify integrity, safety, and manifest match of a dir or ZIP package."""
    if not package_path.exists():
        return PackageVerificationResult(
            valid=False,
            package_id=None,
            checked_files=0,
            errors=("Package path does not exist.",),
        )
    if package_path.is_symlink():
        return PackageVerificationResult(
            valid=False,
            package_id=None,
            checked_files=0,
            unsafe_entries=(str(package_path.name),),
            errors=("Package root must not be a symlink.",),
        )

    if package_path.is_dir():
        return _verify_directory_package(
            package_path,
            expected_manifest_sha256=expected_manifest_sha256,
            max_package_bytes=max_package_bytes,
        )
    if zipfile.is_zipfile(package_path):
        return _verify_zip_package(
            package_path,
            expected_manifest_sha256=expected_manifest_sha256,
            max_package_bytes=max_package_bytes,
        )
    return PackageVerificationResult(
        valid=False,
        package_id=None,
        checked_files=0,
        errors=("Unsupported package format (expected directory or ZIP archive).",),
    )


def _check_manifest_and_entries(
    manifest_raw: bytes,
    actual_files: Mapping[str, tuple[str, int]],
    *,
    expected_manifest_sha256: str | None,
    unsafe_entries: list[str],
    errors: list[str],
) -> PackageVerificationResult:
    actual_manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
    if expected_manifest_sha256 and actual_manifest_sha != expected_manifest_sha256:
        return PackageVerificationResult(
            valid=False,
            package_id=None,
            checked_files=len(actual_files),
            checksum_mismatches=(_MANIFEST_NAME,),
            unsafe_entries=tuple(unsafe_entries),
            errors=("DELIVERY_MANIFEST.json SHA-256 mismatch.",),
        )
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return PackageVerificationResult(
            valid=False,
            package_id=None,
            checked_files=len(actual_files),
            unsafe_entries=tuple(unsafe_entries),
            errors=(f"Malformed DELIVERY_MANIFEST.json: {type(exc).__name__}",),
        )
    if not isinstance(manifest, dict):
        return PackageVerificationResult(
            valid=False,
            package_id=None,
            checked_files=len(actual_files),
            errors=("Manifest root must be a JSON object.",),
        )

    pkg_id = str(manifest.get("package_id", "")) or None
    expected_artifacts = manifest.get("artifacts", [])
    expected_paths: dict[str, tuple[str, int]] = {}
    for entry in expected_artifacts:
        p = str(entry["package_path"])
        if not _is_safe_archive_entry(p):
            unsafe_entries.append(p)
            continue
        expected_paths[p] = (str(entry["sha256"]), int(entry["size_bytes"]))

    missing: list[str] = []
    mismatches: list[str] = []
    for exp_path, (exp_sha, exp_size) in sorted(expected_paths.items()):
        if exp_path not in actual_files:
            missing.append(exp_path)
            continue
        act_sha, act_size = actual_files[exp_path]
        if act_sha != exp_sha or act_size != exp_size:
            mismatches.append(exp_path)

    allowed_extra = set(expected_paths.keys()) | {_README_NAME}
    unexpected = sorted(p for p in actual_files if p not in allowed_extra)

    tree_entries = [(p, h, s) for p, (h, s) in actual_files.items()]
    recomputed_tree = compute_content_tree_hash(tree_entries)
    if manifest.get("content_tree_sha256") != recomputed_tree:
        errors.append("content_tree_sha256 does not match actual package contents.")

    valid = (
        not missing
        and not unexpected
        and not mismatches
        and not unsafe_entries
        and not errors
    )
    return PackageVerificationResult(
        valid=valid,
        package_id=pkg_id,
        checked_files=len(actual_files),
        missing_files=tuple(sorted(missing)),
        unexpected_files=tuple(unexpected),
        checksum_mismatches=tuple(sorted(mismatches)),
        unsafe_entries=tuple(sorted(unsafe_entries)),
        errors=tuple(errors),
    )


def _verify_directory_package(
    pkg_dir: Path,
    *,
    expected_manifest_sha256: str | None,
    max_package_bytes: int,
) -> PackageVerificationResult:
    unsafe: list[str] = []
    errors: list[str] = []
    actual_files: dict[str, tuple[str, int]] = {}
    manifest_raw: bytes | None = None
    total_bytes = 0

    for item in sorted(pkg_dir.rglob("*"), key=lambda p: p.relative_to(pkg_dir).as_posix()):
        rel = item.relative_to(pkg_dir).as_posix()
        if item.is_symlink():
            unsafe.append(rel)
            continue
        if not item.is_file():
            continue
        if not _is_safe_archive_entry(rel):
            unsafe.append(rel)
            continue
        if rel == _MANIFEST_NAME:
            manifest_raw = item.read_bytes()
            total_bytes += len(manifest_raw)
            continue
        sha, sz = compute_sha256_file(item)
        total_bytes += sz
        if total_bytes > max_package_bytes:
            errors.append("Package exceeded max_package_bytes during verification.")
            break
        actual_files[rel] = (sha, sz)

    if manifest_raw is None:
        return PackageVerificationResult(
            valid=False,
            package_id=None,
            checked_files=len(actual_files),
            missing_files=(_MANIFEST_NAME,),
            unsafe_entries=tuple(unsafe),
            errors=("DELIVERY_MANIFEST.json is missing.",),
        )
    return _check_manifest_and_entries(
        manifest_raw,
        actual_files,
        expected_manifest_sha256=expected_manifest_sha256,
        unsafe_entries=unsafe,
        errors=errors,
    )


def _verify_zip_package(
    zip_path: Path,
    *,
    expected_manifest_sha256: str | None,
    max_package_bytes: int,
) -> PackageVerificationResult:
    unsafe: list[str] = []
    errors: list[str] = []
    actual_files: dict[str, tuple[str, int]] = {}
    manifest_raw: bytes | None = None
    total_uncompressed = 0
    total_compressed = max(1, zip_path.stat().st_size)

    with zipfile.ZipFile(zip_path, mode="r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            if not _is_safe_archive_entry(name):
                unsafe.append(name)
                continue
            # Reject symlinks encoded in POSIX external_attr.
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                unsafe.append(name)
                continue
            total_uncompressed += info.file_size
            if total_uncompressed > max_package_bytes:
                errors.append("ZIP uncompressed size exceeded max_package_bytes.")
                break
            if (
                (total_uncompressed / total_compressed) > _MAX_ZIP_RATIO
                and total_uncompressed > 50_000_000
            ):
                errors.append("ZIP compression ratio exceeded safe threshold.")
                break

            parts = name.split("/", 1)
            rel = parts[1] if len(parts) == 2 else name
            if rel == _MANIFEST_NAME:
                manifest_raw = zf.read(info)
                continue
            digest = hashlib.sha256()
            size = 0
            with zf.open(info, "r") as handle:
                while True:
                    chunk = handle.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    size += len(chunk)
                    digest.update(chunk)
            actual_files[rel] = (digest.hexdigest(), size)

    if manifest_raw is None:
        return PackageVerificationResult(
            valid=False,
            package_id=None,
            checked_files=len(actual_files),
            missing_files=(_MANIFEST_NAME,),
            unsafe_entries=tuple(unsafe),
            errors=("DELIVERY_MANIFEST.json is missing inside ZIP archive.",),
        )
    return _check_manifest_and_entries(
        manifest_raw,
        actual_files,
        expected_manifest_sha256=expected_manifest_sha256,
        unsafe_entries=unsafe,
        errors=errors,
    )
