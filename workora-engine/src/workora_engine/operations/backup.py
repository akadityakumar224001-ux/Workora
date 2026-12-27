"""Versioned, integrity-verified local metadata backup and rollback-safe restore (E10 §12)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from uuid import uuid4

from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.operations.models import (
    BACKUP_FORMAT_VERSION,
    BackupManifest,
    BackupResult,
    RestoreResult,
)

_INCLUDED_NOTE = (
    "Metadata-only backup: includes metadata/, registry/, outputs/**/pipeline/*_manifest.json, "
    "execution_summary.json, and tmp/**/cp_*/checkpoint_*_json. Does NOT include raw customer "
    "input files (inputs/) or large delivered data artifacts (deliveries/, outputs/*.csv/*.xlsx)."
)


def _is_safe_rel(name: str) -> bool:
    if not name or "\x00" in name or "\\" in name:
        return False
    pos = PurePosixPath(name)
    win = PureWindowsPath(name)
    if pos.is_absolute() or win.is_absolute() or win.drive:
        return False
    if ".." in pos.parts or "." in pos.parts:
        return False
    return True


def _collect_metadata_files(workspace_dir: Path) -> list[Path]:
    files: list[Path] = []
    for sub in ("metadata", "registry"):
        root = workspace_dir / sub
        if root.exists() and not root.is_symlink():
            for p in sorted(root.rglob("*.json")):
                if p.is_file() and not p.is_symlink():
                    files.append(p)
    outputs_root = workspace_dir / "outputs"
    if outputs_root.exists() and not outputs_root.is_symlink():
        for p in sorted(outputs_root.rglob("*.json")):
            if p.is_file() and not p.is_symlink():
                if p.name in {"pipeline_manifest.json", "execution_summary.json", "manifest.json"}:
                    files.append(p)
    tmp_root = workspace_dir / "tmp"
    if tmp_root.exists() and not tmp_root.is_symlink():
        for p in sorted(tmp_root.rglob("checkpoint_*_json")):
            if p.is_file() and not p.is_symlink():
                files.append(p)
    return files


def create_metadata_backup(
    workspace_dir: Path,
    backup_root: Path,
    *,
    label: str = "",
    max_backup_bytes: int = 512 * 1024 * 1024,
) -> BackupResult:
    """Create and immediately verify a versioned metadata-only ZIP backup."""
    if not workspace_dir.exists() or workspace_dir.is_symlink():
        raise ProcessingError(
            "Workspace directory does not exist or is a symlink.",
            code=ErrorCode.FILE_NOT_FOUND,
        )
    if backup_root.exists() and backup_root.is_symlink():
        raise SecurityError(
            "Backup root must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
        )
    backup_id = f"bkp_{utc_now().strftime('%Y%m%dT%H%M%SZ')}_{uuid4().hex[:8]}"
    backup_dir = backup_root / backup_id
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    archive_path = backup_dir / f"{backup_id}.zip"
    manifest_path = backup_dir / "BACKUP_MANIFEST.json"

    collected = _collect_metadata_files(workspace_dir)
    entries: list[dict[str, object]] = []
    tree_items: list[dict[str, object]] = []
    total_size = 0

    try:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fpath in collected:
                rel = fpath.relative_to(workspace_dir).as_posix()
                if not _is_safe_rel(rel):
                    raise SecurityError(
                        f"Unsafe backup path rejected: {rel!r}",
                        code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    )
                sha, sz = compute_sha256_file(fpath)
                total_size += sz
                if total_size > max_backup_bytes:
                    raise ProcessingError(
                        f"Backup exceeded max_backup_bytes ({max_backup_bytes}).",
                        code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                    )
                mtime = datetime.fromtimestamp(fpath.stat().st_mtime, tz=UTC).isoformat()
                zf.write(fpath, arcname=rel)
                entries.append({"path": rel, "sha256": sha, "size_bytes": sz, "mtime": mtime})
                tree_items.append({"path": rel, "sha256": sha, "size_bytes": sz})

        os.chmod(archive_path, 0o600)
        tree_sha = canonical_sha256(sorted(tree_items, key=lambda i: str(i["path"])))
        manifest = BackupManifest(
            backup_version=BACKUP_FORMAT_VERSION,
            backup_id=backup_id,
            label=label,
            created_at=utc_now().isoformat(),
            source_workspace=workspace_dir.name,
            included_scopes=("metadata", "registry", "manifests", "checkpoint_metadata"),
            excluded_note=_INCLUDED_NOTE,
            file_count=len(entries),
            total_size_bytes=total_size,
            entries=tuple(entries),
            content_tree_sha256=tree_sha,
        )
        manifest_path.write_text(
            json.dumps(manifest.to_dict(), sort_keys=True, indent=2, ensure_ascii=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(manifest_path, 0o600)
        ok, errs = verify_backup(backup_dir)
        if not ok:
            raise ProcessingError(
                f"Created backup failed verification: {'; '.join(errs)}",
                code=ErrorCode.OUTPUT_VALIDATION_ERROR,
            )
        return BackupResult(
            backup_id=backup_id,
            backup_dir=str(backup_dir),
            archive_path=str(archive_path),
            manifest_path=str(manifest_path),
            file_count=len(entries),
            total_size_bytes=total_size,
            content_tree_sha256=tree_sha,
            verified=True,
        )
    except OSError as exc:
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        raise InfrastructureError(
            f"Backup creation failed: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc


def verify_backup(backup_dir: Path) -> tuple[bool, list[str]]:
    """Independently verify backup manifest, archive safety, and content SHA-256 hashes."""
    errors: list[str] = []
    manifest_path = backup_dir / "BACKUP_MANIFEST.json"
    if not manifest_path.exists() or manifest_path.is_symlink():
        return False, ["BACKUP_MANIFEST.json is missing or a symlink."]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, [f"Malformed BACKUP_MANIFEST.json: {type(exc).__name__}"]

    backup_id = str(manifest.get("backup_id", ""))
    archive_path = backup_dir / f"{backup_id}.zip"
    if not archive_path.exists() or not zipfile.is_zipfile(archive_path):
        return False, ["Backup ZIP archive is missing or corrupted."]

    expected = {
        str(e["path"]): (str(e["sha256"]), int(e["size_bytes"]))
        for e in manifest.get("entries", [])
    }
    actual: dict[str, tuple[str, int]] = {}
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if not _is_safe_rel(info.filename):
                errors.append(f"Unsafe archive entry: {info.filename}")
                continue
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                errors.append(f"Symlink archive entry rejected: {info.filename}")
                continue
            digest = hashlib.sha256()
            sz = 0
            with zf.open(info, "r") as h:
                while True:
                    chunk = h.read(65_536)
                    if not chunk:
                        break
                    sz += len(chunk)
                    digest.update(chunk)
            actual[info.filename] = (digest.hexdigest(), sz)

    for rel, (exp_sha, exp_sz) in sorted(expected.items()):
        if rel not in actual:
            errors.append(f"Missing file in backup archive: {rel}")
        elif actual[rel] != (exp_sha, exp_sz):
            errors.append(f"Checksum mismatch in backup archive: {rel}")

    extra = sorted(set(actual.keys()) - set(expected.keys()))
    if extra:
        errors.append(f"Unexpected entries in backup archive: {', '.join(extra[:5])}")

    tree_sha = canonical_sha256(
        [{"path": p, "sha256": h, "size_bytes": s} for p, (h, s) in sorted(actual.items())]
    )
    if manifest.get("content_tree_sha256") != tree_sha:
        errors.append("content_tree_sha256 mismatch.")

    return not errors, errors


def restore_metadata_backup(
    backup_dir: Path,
    target_workspace_dir: Path,
    *,
    allow_overwrite_newer: bool = False,
) -> RestoreResult:
    """Validate and safely restore metadata with rollback snapshot on failure."""
    ok, errs = verify_backup(backup_dir)
    if not ok:
        raise ProcessingError(
            f"Backup verification failed prior to restore: {'; '.join(errs)}",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    manifest = json.loads((backup_dir / "BACKUP_MANIFEST.json").read_text(encoding="utf-8"))
    backup_id = str(manifest["backup_id"])
    backup_created = datetime.fromisoformat(str(manifest["created_at"]))
    archive_path = backup_dir / f"{backup_id}.zip"

    # Refuse to silently overwrite newer live metadata unless explicitly permitted.
    if not allow_overwrite_newer and target_workspace_dir.exists():
        for entry in manifest.get("entries", []):
            live = target_workspace_dir / str(entry["path"])
            if live.exists():
                live_mtime = datetime.fromtimestamp(live.stat().st_mtime, tz=UTC)
                if live_mtime > backup_created:
                    raise DataError(
                        f"Live file '{entry['path']}' is newer than backup '{backup_id}'.",
                        code=ErrorCode.CONFLICTING_RECORDS,
                        customer_message=(
                            "Restore refused because newer live metadata exists. "
                            "Pass allow_overwrite_newer=True to override."
                        ),
                    )

    target_workspace_dir.mkdir(parents=True, exist_ok=True)
    rollback_dir = target_workspace_dir / ".restore_rollback" / backup_id
    restored_paths: list[Path] = []
    backed_up_existing: list[tuple[Path, Path]] = []
    rolled_back = False

    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if not _is_safe_rel(info.filename):
                    raise SecurityError(
                        f"Unsafe entry in backup archive: {info.filename}",
                        code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    )
                dest = target_workspace_dir / info.filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.chmod(dest.parent, 0o700)
                if dest.exists():
                    snap = rollback_dir / info.filename
                    snap.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(dest, snap)
                    backed_up_existing.append((snap, dest))
                tmp = dest.parent / f".restore_{uuid4().hex[:8]}"
                with zf.open(info, "r") as src, tmp.open("wb") as out:
                    shutil.copyfileobj(src, out, length=65_536)
                os.chmod(tmp, 0o600)
                os.replace(tmp, dest)
                restored_paths.append(dest)
    except Exception as exc:
        # Roll back every modified live file to preserve existing state safely.
        rolled_back = True
        for snap, live in backed_up_existing:
            if snap.exists():
                shutil.copy2(snap, live)
        existing_targets = {live for _, live in backed_up_existing}
        for created in restored_paths:
            if created not in existing_targets and created.exists():
                created.unlink(missing_ok=True)
        if rollback_dir.exists():
            shutil.rmtree(rollback_dir, ignore_errors=True)
        if isinstance(exc, (ProcessingError, SecurityError, InfrastructureError)):
            raise
        raise InfrastructureError(
            f"Restore failed and rolled back cleanly: {type(exc).__name__}",
            code=ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    finally:
        if rollback_dir.exists():
            shutil.rmtree(rollback_dir, ignore_errors=True)
        parent_rb = target_workspace_dir / ".restore_rollback"
        if parent_rb.exists() and not any(parent_rb.iterdir()):
            parent_rb.rmdir()

    return RestoreResult(
        backup_id=backup_id,
        target_workspace=str(target_workspace_dir),
        restored_files=len(restored_paths),
        rolled_back=rolled_back,
        message=f"Restored {len(restored_paths)} metadata file(s) from {backup_id}.",
    )
