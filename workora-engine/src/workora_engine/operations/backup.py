"""Versioned, integrity-verified local metadata backup and rollback-safe restore (E10 §12).

Hardened in P1.8.2 and P1.8.2.1:
- Rejects dangling and existing symlinks on workspace, backup, and every destination component.
- Anchors target workspace root opening via parent directory descriptor (`O_NOFOLLOW`), child
  directory traversal via `O_DIRECTORY | O_NOFOLLOW`, temp staging via `O_EXCL | O_NOFOLLOW`,
  publication via `dir_fd`-scoped `os.replace()`, and rollback read/restore/unlink via `dir_fd`.
- Enforces configurable, non-disableable ZIP resource-exhaustion limits during both verification
  and restoration (entry count, single-entry bytes, cumulative bytes, compression ratio, and
  declared-vs-actual size consistency counted live while streaming).
- Enforces explicit verified `TenantExecutionContext` binding for tenant-scoped backups and
  blocks unbound operator restores from overwriting existing tenant-owned partitions.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import zipfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Final
from uuid import uuid4

from workora_engine.core.security import safe_rmtree_under_root
from workora_engine.core.exceptions import (
    DataError,
    ErrorCode,
    InfrastructureError,
    ProcessingError,
    SecurityError,
)
from workora_engine.core.logging import LogContext, get_logger
from workora_engine.core.models import canonical_sha256, utc_now
from workora_engine.ingestion.hashing import compute_sha256_file
from workora_engine.operations.models import (
    BACKUP_FORMAT_VERSION,
    BackupManifest,
    BackupResult,
    RestoreResult,
)
from workora_engine.storage.tenant import (
    TenantExecutionContext,
    require_verified_tenant_context,
)

DEFAULT_MAX_BACKUP_BYTES: Final[int] = 512 * 1024 * 1024
DEFAULT_MAX_ENTRY_BYTES: Final[int] = 64 * 1024 * 1024
DEFAULT_MAX_ARCHIVE_ENTRIES: Final[int] = 50_000
DEFAULT_MAX_COMPRESSION_RATIO: Final[float] = 100.0
_MIN_BYTES_FOR_RATIO_CHECK: Final[int] = 1024
_READ_CHUNK_BYTES: Final[int] = 65_536

_logger = get_logger("operations.backup")

_INCLUDED_NOTE = (
    "Metadata-only backup: includes metadata/, registry/, tenants/, "
    "outputs/**/pipeline/*_manifest.json, execution_summary.json, and "
    "tmp/**/cp_*/checkpoint_*_json. Does NOT include raw customer "
    "input files (inputs/) or large delivered data artifacts (deliveries/, outputs/*.csv/*.xlsx)."
)


def _clamp_limits(
    *,
    max_total_bytes: int | None,
    max_entry_bytes: int | None,
    max_entries: int | None,
    max_compression_ratio: float | None,
) -> tuple[int, int, int, float]:
    def _pos_int(val: int | None, cap: int, label: str) -> int:
        if val is None:
            return cap
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            raise ProcessingError(
                f"{label} must be a positive integer.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        return min(val, cap)

    def _pos_float(val: float | None, cap: float, label: str) -> float:
        if val is None:
            return cap
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
            raise ProcessingError(
                f"{label} must be a positive number.",
                code=ErrorCode.CONFIGURATION_ERROR,
            )
        return min(float(val), cap)

    return (
        _pos_int(max_total_bytes, DEFAULT_MAX_BACKUP_BYTES, "max_total_bytes"),
        _pos_int(max_entry_bytes, DEFAULT_MAX_ENTRY_BYTES, "max_entry_bytes"),
        _pos_int(max_entries, DEFAULT_MAX_ARCHIVE_ENTRIES, "max_entries"),
        _pos_float(
            max_compression_ratio, DEFAULT_MAX_COMPRESSION_RATIO, "max_compression_ratio"
        ),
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
    return bool(pos.parts)


def _extract_entry_tenant(rel_path: str) -> str | None:
    parts = PurePosixPath(rel_path).parts
    if len(parts) >= 2 and parts[0] == "tenants":
        return parts[1]
    if len(parts) >= 3 and parts[0] in {"metadata", "registry"} and parts[1] == "tenants":
        return parts[2]
    return None


def _entry_belongs_to_tenant(rel_path: str, tenant_id: str) -> bool:
    return _extract_entry_tenant(rel_path) == tenant_id


def _has_symlink_component(root: Path, rel_path: str) -> bool:
    cur = root
    for part in PurePosixPath(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _assert_no_symlink_components(root: Path, rel_path: str) -> Path:
    if root.is_symlink():
        raise SecurityError(
            "Destination root must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    if not _is_safe_rel(rel_path):
        raise SecurityError(
            f"Unsafe backup path rejected: {rel_path!r}",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    root_resolved = root.resolve()
    cur = root_resolved
    for part in PurePosixPath(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            raise SecurityError(
                "Symlink component detected in restore destination path.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            )
    resolved = cur.resolve()
    if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
        raise SecurityError(
            "Resolved destination path escapes the target workspace.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    return resolved


def _open_root_dir_nofollow(root: Path) -> int:
    """Open (creating if absent) target root anchored via parent dir fd with O_NOFOLLOW."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if root.is_symlink():
        raise SecurityError(
            "Destination root must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    if not root.name:
        return os.open(root, dir_flags)
    root.parent.mkdir(parents=True, exist_ok=True)
    parent_fd = os.open(root.parent, dir_flags)
    try:
        try:
            root_fd = os.open(root.name, dir_flags, dir_fd=parent_fd)
        except FileNotFoundError:
            os.mkdir(root.name, mode=0o700, dir_fd=parent_fd)
            root_fd = os.open(root.name, dir_flags, dir_fd=parent_fd)
        except OSError as exc:
            raise SecurityError(
                "Destination root is a symlink or invalid directory.",
                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                customer_message="Access denied.",
            ) from exc
        return root_fd
    finally:
        os.close(parent_fd)


def _open_parent_dir_from_root_fd(
    root_fd: int,
    rel_parent_parts: tuple[str, ...],
    *,
    created_dirs: list[tuple[tuple[str, ...], str]] | None = None,
) -> int:
    """Walk/create subdirectories strictly from anchored root_fd using O_DIRECTORY | O_NOFOLLOW."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.dup(root_fd)
    try:
        walked: list[str] = []
        for part in rel_parent_parts:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=fd)
            except FileNotFoundError:
                os.mkdir(part, mode=0o700, dir_fd=fd)
                if created_dirs is not None:
                    created_dirs.append((tuple(walked), part))
                next_fd = os.open(part, dir_flags, dir_fd=fd)
            except OSError as exc:
                raise SecurityError(
                    "Symlink or invalid directory detected during restore.",
                    code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    customer_message="Access denied.",
                ) from exc
            os.fchmod(next_fd, 0o700)
            os.close(fd)
            fd = next_fd
            walked.append(part)
        return fd
    except Exception:
        os.close(fd)
        raise


def _open_existing_parent_dir_from_root_fd(
    root_fd: int, rel_parent_parts: tuple[str, ...]
) -> int:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.dup(root_fd)
    try:
        for part in rel_parent_parts:
            next_fd = os.open(part, dir_flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except Exception:
        os.close(fd)
        raise


def _collect_metadata_files(
    workspace_dir: Path, *, tenant_context: TenantExecutionContext | None = None
) -> list[Path]:
    files: list[Path] = []
    if tenant_context is not None:
        tid = tenant_context.tenant_id
        roots = (
            workspace_dir / "tenants" / tid,
            workspace_dir / "metadata" / "tenants" / tid,
            workspace_dir / "registry" / "tenants" / tid,
        )
        for root in roots:
            rel_root = root.relative_to(workspace_dir).as_posix()
            if _has_symlink_component(workspace_dir, rel_root):
                continue
            if root.exists() and root.is_dir():
                for p in sorted(root.rglob("*.json")):
                    if p.is_file() and not p.is_symlink():
                        rel = p.relative_to(workspace_dir).as_posix()
                        if not _has_symlink_component(workspace_dir, rel):
                            files.append(p)
        return files

    for sub in ("metadata", "registry", "tenants"):
        root = workspace_dir / sub
        if root.exists() and not root.is_symlink():
            for p in sorted(root.rglob("*.json")):
                if p.is_file() and not p.is_symlink():
                    rel = p.relative_to(workspace_dir).as_posix()
                    if not _has_symlink_component(workspace_dir, rel):
                        files.append(p)
    for sub_out in ("outputs", "reports", "dashboards"):
        sub_root = workspace_dir / sub_out
        if sub_root.exists() and not sub_root.is_symlink():
            for p in sorted(sub_root.rglob("*.json")):
                if p.is_file() and not p.is_symlink():
                    if p.name in {
                        "pipeline_manifest.json",
                        "execution_summary.json",
                        "manifest.json",
                    }:
                        rel = p.relative_to(workspace_dir).as_posix()
                        if not _has_symlink_component(workspace_dir, rel):
                            files.append(p)
    tmp_root = workspace_dir / "tmp"
    if tmp_root.exists() and not tmp_root.is_symlink():
        for p in sorted(tmp_root.rglob("checkpoint_*_json")):
            if p.is_file() and not p.is_symlink():
                rel = p.relative_to(workspace_dir).as_posix()
                if not _has_symlink_component(workspace_dir, rel):
                    files.append(p)
    return files


def create_metadata_backup(
    workspace_dir: Path,
    backup_root: Path,
    *,
    label: str = "",
    max_backup_bytes: int = DEFAULT_MAX_BACKUP_BYTES,
    tenant_context: TenantExecutionContext | None = None,
) -> BackupResult:
    """Create and immediately verify a versioned metadata-only ZIP backup."""
    ctx = (
        require_verified_tenant_context(tenant_context)
        if tenant_context is not None
        else None
    )
    if workspace_dir.is_symlink() or not workspace_dir.exists():
        raise ProcessingError(
            "Workspace directory does not exist or is a symlink.",
            code=ErrorCode.FILE_NOT_FOUND,
        )
    if backup_root.is_symlink():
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

    collected = _collect_metadata_files(workspace_dir, tenant_context=ctx)
    entries: list[dict[str, object]] = []
    tree_items: list[dict[str, object]] = []
    total_size = 0

    try:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fpath in collected:
                rel = fpath.relative_to(workspace_dir).as_posix()
                if not _is_safe_rel(rel) or _has_symlink_component(workspace_dir, rel):
                    raise SecurityError(
                        f"Unsafe backup path rejected: {rel!r}",
                        code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                    )
                if ctx is not None and not _entry_belongs_to_tenant(rel, ctx.tenant_id):
                    raise SecurityError(
                        "Cross-tenant entry rejected during backup creation.",
                        code=ErrorCode.ACCESS_VIOLATION,
                        customer_message="Access denied.",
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
            tenant_id=ctx.tenant_id if ctx is not None else None,
        )
        manifest_path.write_text(
            json.dumps(manifest.to_dict(), sort_keys=True, indent=2, ensure_ascii=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(manifest_path, 0o600)
        ok, errs = verify_backup(backup_dir, max_total_bytes=max_backup_bytes)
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
            safe_rmtree_under_root(backup_dir.parent, backup_dir)
        raise InfrastructureError(
            f"Backup creation failed: {type(exc).__name__}",
            code=ErrorCode.DISK_FULL if exc.errno == 28 else ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc


def _stream_verify_zip_entry(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    running_total: int,
    max_entry_bytes: int,
    max_total_bytes: int,
    max_compression_ratio: float,
) -> tuple[str, int, str | None]:
    """Stream-hash one ZIP member while enforcing actual byte & compression-ratio caps."""
    if info.file_size < 0 or info.compress_size < 0:
        return "", 0, f"Negative declared size in archive entry: {info.filename}"
    if info.file_size > max_entry_bytes:
        return "", 0, f"Archive entry exceeds max_entry_bytes: {info.filename}"
    if running_total + info.file_size > max_total_bytes:
        return "", 0, "Archive declared size exceeds max_total_bytes."

    digest = hashlib.sha256()
    actual_sz = 0
    with zf.open(info, "r") as handle:
        while True:
            chunk = handle.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            actual_sz += len(chunk)
            if actual_sz > max_entry_bytes:
                return "", actual_sz, f"Archive entry exceeded max_entry_bytes: {info.filename}"
            if running_total + actual_sz > max_total_bytes:
                return "", actual_sz, "Archive decompressed size exceeded max_total_bytes."
            if actual_sz >= _MIN_BYTES_FOR_RATIO_CHECK:
                if info.compress_size == 0 or (actual_sz / info.compress_size) > (
                    max_compression_ratio
                ):
                    return (
                        "",
                        actual_sz,
                        f"Excessive compression ratio rejected: {info.filename}",
                    )
            digest.update(chunk)

    if actual_sz != info.file_size:
        return "", actual_sz, f"Declared size mismatch in archive entry: {info.filename}"
    return digest.hexdigest(), actual_sz, None


def verify_backup(
    backup_dir: Path,
    *,
    max_total_bytes: int | None = None,
    max_entry_bytes: int | None = None,
    max_entries: int | None = None,
    max_compression_ratio: float | None = None,
) -> tuple[bool, list[str]]:
    """Independently verify backup manifest, archive limits, safety, and SHA-256 hashes."""
    lim_total, lim_entry, lim_entries, lim_ratio = _clamp_limits(
        max_total_bytes=max_total_bytes,
        max_entry_bytes=max_entry_bytes,
        max_entries=max_entries,
        max_compression_ratio=max_compression_ratio,
    )
    errors: list[str] = []
    if backup_dir.is_symlink() or not backup_dir.exists():
        return False, ["Backup directory is missing or a symlink."]
    manifest_path = backup_dir / "BACKUP_MANIFEST.json"
    if manifest_path.is_symlink() or not manifest_path.exists():
        return False, ["BACKUP_MANIFEST.json is missing or a symlink."]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, [f"Malformed BACKUP_MANIFEST.json: {type(exc).__name__}"]
    if not isinstance(manifest, dict):
        return False, ["Malformed BACKUP_MANIFEST.json: root must be a JSON object."]
    if manifest.get("backup_version") != BACKUP_FORMAT_VERSION:
        return False, [f"Unsupported backup_version: {manifest.get('backup_version')!r}"]
    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list):
        return False, ["Malformed BACKUP_MANIFEST.json: entries must be a list."]
    if len(raw_entries) > lim_entries:
        return False, [f"Manifest entry count exceeds max_entries ({lim_entries})."]

    backup_id = str(manifest.get("backup_id", ""))
    if not backup_id or "/" in backup_id or "\\" in backup_id or ".." in backup_id:
        return False, ["Malformed backup_id in manifest."]
    archive_path = backup_dir / f"{backup_id}.zip"
    if archive_path.is_symlink() or not archive_path.exists() or not zipfile.is_zipfile(
        archive_path
    ):
        return False, ["Backup ZIP archive is missing, symlinked, or corrupted."]

    expected: dict[str, tuple[str, int]] = {}
    for entry in raw_entries:
        if not isinstance(entry, dict) or not {"path", "sha256", "size_bytes"}.issubset(entry):
            return False, ["Malformed entry record in BACKUP_MANIFEST.json."]
        e_path = str(entry["path"])
        if not _is_safe_rel(e_path):
            errors.append(f"Unsafe manifest entry path: {e_path}")
            continue
        raw_sz = entry["size_bytes"]
        if isinstance(raw_sz, bool) or not isinstance(raw_sz, int) or raw_sz < 0:
            errors.append(f"Invalid declared size_bytes in manifest for: {e_path}")
            continue
        expected[e_path] = (str(entry["sha256"]), raw_sz)

    actual: dict[str, tuple[str, int]] = {}
    running_total = 0
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > lim_entries:
                return False, [f"Archive entry count exceeds max_entries ({lim_entries})."]
            for info in infos:
                if info.is_dir():
                    continue
                if not _is_safe_rel(info.filename):
                    errors.append(f"Unsafe archive entry: {info.filename}")
                    continue
                mode = (info.external_attr >> 16) & 0o170000
                if mode not in {0, stat.S_IFREG}:
                    errors.append(
                        f"Unsupported non-regular archive entry rejected: {info.filename}"
                    )
                    continue
                if info.filename in actual:
                    errors.append(f"Duplicate archive entry rejected: {info.filename}")
                    continue
                hex_dig, actual_sz, lim_err = _stream_verify_zip_entry(
                    zf,
                    info,
                    running_total=running_total,
                    max_entry_bytes=lim_entry,
                    max_total_bytes=lim_total,
                    max_compression_ratio=lim_ratio,
                )
                if lim_err is not None:
                    return False, [lim_err]
                running_total += actual_sz
                actual[info.filename] = (hex_dig, actual_sz)
    except (zipfile.BadZipFile, OSError, EOFError, RuntimeError) as exc:
        return False, [f"Corrupted or unreadable backup archive: {type(exc).__name__}"]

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


def _validate_restore_ownership(
    manifest: dict[str, object],
    entry_paths: list[str],
    target_workspace_dir: Path,
    tenant_context: TenantExecutionContext | None,
) -> TenantExecutionContext | None:
    manifest_tid = manifest.get("tenant_id")
    if tenant_context is not None:
        ctx = require_verified_tenant_context(tenant_context)
        if manifest_tid is None:
            raise SecurityError(
                "Legacy or unscoped backup cannot be restored into a tenant-scoped operation.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        if str(manifest_tid) != ctx.tenant_id:
            raise SecurityError(
                "Backup tenant identity does not match the verified restore context.",
                code=ErrorCode.ACCESS_VIOLATION,
                customer_message="Access denied.",
            )
        for rel in entry_paths:
            if not _entry_belongs_to_tenant(rel, ctx.tenant_id):
                raise SecurityError(
                    "Backup archive contains entry outside the verified tenant namespace.",
                    code=ErrorCode.ACCESS_VIOLATION,
                    customer_message="Access denied.",
                )
        return ctx

    if manifest_tid is not None:
        raise SecurityError(
            "Tenant-bound backup requires a matching verified TenantExecutionContext to restore.",
            code=ErrorCode.ACCESS_VIOLATION,
            customer_message="Access denied.",
        )

    # Unbound operator restore MUST NOT overwrite or modify existing tenant-owned partitions.
    if target_workspace_dir.exists():
        for rel in entry_paths:
            entry_tid = _extract_entry_tenant(rel)
            if entry_tid is not None:
                dest_candidate = target_workspace_dir / rel
                tenant_dir_candidates = (
                    target_workspace_dir / "tenants" / entry_tid,
                    target_workspace_dir / "metadata" / "tenants" / entry_tid,
                    target_workspace_dir / "registry" / "tenants" / entry_tid,
                )
                if dest_candidate.exists() or dest_candidate.is_symlink() or any(
                    d.exists() or d.is_symlink() for d in tenant_dir_candidates
                ):
                    raise SecurityError(
                        "Unbound restore cannot modify an existing tenant-owned partition; "
                        "supply a matching verified TenantExecutionContext.",
                        code=ErrorCode.ACCESS_VIOLATION,
                        customer_message="Access denied.",
                    )
    return None


def _snapshot_file_dir_fd(
    parent_fd: int, leaf: str, rollback_root_fd: int, rel_parts: tuple[str, ...]
) -> None:
    """Copy an existing regular destination file into rollback storage using anchored dir fds."""
    read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    write_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    rb_parent_fd = _open_parent_dir_from_root_fd(rollback_root_fd, rel_parts[:-1])
    try:
        src_fd = os.open(leaf, read_flags, dir_fd=parent_fd)
        try:
            dst_fd = os.open(leaf, write_flags, 0o600, dir_fd=rb_parent_fd)
            with os.fdopen(src_fd, "rb") as src, os.fdopen(dst_fd, "wb") as dst:
                shutil.copyfileobj(src, dst, length=_READ_CHUNK_BYTES)
                dst.flush()
                os.fsync(dst.fileno())
        except Exception:
            try:
                os.close(src_fd)
            except OSError:
                pass
            raise
    finally:
        os.close(rb_parent_fd)


def _restore_snapshot_dir_fd(
    root_fd: int, rollback_root_fd: int, rel_parts: tuple[str, ...]
) -> None:
    parent_parts, leaf = rel_parts[:-1], rel_parts[-1]
    read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    write_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    rb_parent_fd = _open_existing_parent_dir_from_root_fd(rollback_root_fd, parent_parts)
    live_parent_fd = _open_existing_parent_dir_from_root_fd(root_fd, parent_parts)
    tmp_name = f".rb_{uuid4().hex[:8]}"
    tmp_created = False
    try:
        src_fd = os.open(leaf, read_flags, dir_fd=rb_parent_fd)
        try:
            dst_fd = os.open(tmp_name, write_flags, 0o600, dir_fd=live_parent_fd)
            tmp_created = True
            with os.fdopen(src_fd, "rb") as src, os.fdopen(dst_fd, "wb") as dst:
                shutil.copyfileobj(src, dst, length=_READ_CHUNK_BYTES)
                dst.flush()
                os.fsync(dst.fileno())
        except Exception:
            try:
                os.close(src_fd)
            except OSError:
                pass
            raise
        os.replace(tmp_name, leaf, src_dir_fd=live_parent_fd, dst_dir_fd=live_parent_fd)
        tmp_created = False
    finally:
        if tmp_created:
            try:
                os.unlink(tmp_name, dir_fd=live_parent_fd)
            except OSError:
                pass
        os.close(rb_parent_fd)
        os.close(live_parent_fd)


def _rmtree_dir_fd_nofollow(
    parent_fd: int, name: str, *, _depth: int = 0, _max_depth: int = 64
) -> int:
    """Recursively remove directory `name` under `parent_fd` using dir_fd + O_NOFOLLOW only.

    Never follows symlinks (symlink entries themselves are unlinked), never traverses outside
    `parent_fd`, counts OSError failures, and logs safe error types without exposing paths.
    """
    if _depth > _max_depth:
        _log_rollback_error("rollback_cleanup_depth", RuntimeError("max depth exceeded"))
        return 1
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    errors = 0
    try:
        cur_fd = os.open(name, dir_flags, dir_fd=parent_fd)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        _log_rollback_error("rollback_cleanup_open", exc)
        return 1
    try:
        with os.scandir(cur_fd) as it:
            entries = list(it)
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                errors += _rmtree_dir_fd_nofollow(
                    cur_fd, entry.name, _depth=_depth + 1, _max_depth=_max_depth
                )
            else:
                try:
                    os.unlink(entry.name, dir_fd=cur_fd)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    errors += 1
                    _log_rollback_error("rollback_cleanup_unlink", exc)
    except OSError as exc:
        errors += 1
        _log_rollback_error("rollback_cleanup_scan", exc)
    finally:
        os.close(cur_fd)
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        errors += 1
        _log_rollback_error("rollback_cleanup_rmdir", exc)
    return errors


def _log_rollback_error(stage: str, exc: BaseException) -> None:
    ctx = LogContext(component="operations.backup", stage=stage)
    _logger.warning(
        "Rollback operation encountered an error",
        extra=ctx.to_extra(error_type=type(exc).__name__),
    )


def restore_metadata_backup(
    backup_dir: Path,
    target_workspace_dir: Path,
    *,
    allow_overwrite_newer: bool = False,
    tenant_context: TenantExecutionContext | None = None,
    max_total_bytes: int | None = None,
    max_entry_bytes: int | None = None,
    max_entries: int | None = None,
    max_compression_ratio: float | None = None,
) -> RestoreResult:
    """Validate and safely restore metadata with ZIP limits, dir_fd TOCTOU defense & rollback."""
    lim_total, lim_entry, lim_entries, lim_ratio = _clamp_limits(
        max_total_bytes=max_total_bytes,
        max_entry_bytes=max_entry_bytes,
        max_entries=max_entries,
        max_compression_ratio=max_compression_ratio,
    )
    if backup_dir.is_symlink():
        raise SecurityError(
            "Backup directory must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )
    if target_workspace_dir.is_symlink():
        raise SecurityError(
            "Target workspace directory must not be a symlink.",
            code=ErrorCode.PATH_TRAVERSAL_DETECTED,
            customer_message="Access denied.",
        )

    ok, errs = verify_backup(
        backup_dir,
        max_total_bytes=lim_total,
        max_entry_bytes=lim_entry,
        max_entries=lim_entries,
        max_compression_ratio=lim_ratio,
    )
    if not ok:
        raise ProcessingError(
            f"Backup verification failed prior to restore: {'; '.join(errs)}",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    manifest: dict[str, object] = json.loads(
        (backup_dir / "BACKUP_MANIFEST.json").read_text(encoding="utf-8")
    )
    backup_id = str(manifest["backup_id"])
    try:
        backup_created = datetime.fromisoformat(str(manifest["created_at"]))
    except (KeyError, ValueError) as exc:
        raise ProcessingError(
            "Malformed created_at timestamp in backup manifest.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        ) from exc
    archive_path = backup_dir / f"{backup_id}.zip"
    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list):
        raise ProcessingError(
            "Malformed entries list in backup manifest.",
            code=ErrorCode.OUTPUT_VALIDATION_ERROR,
        )
    entry_paths = [str(e["path"]) for e in raw_entries]

    # Enforce tenant ownership binding before touching target_workspace_dir.
    _validate_restore_ownership(manifest, entry_paths, target_workspace_dir, tenant_context)

    # Pre-validate ALL destination paths BEFORE opening/creating anything.
    if target_workspace_dir.exists():
        for rel in entry_paths:
            dest = _assert_no_symlink_components(target_workspace_dir, rel)
            if not allow_overwrite_newer and dest.exists():
                live_mtime = datetime.fromtimestamp(dest.lstat().st_mtime, tz=UTC)
                if live_mtime > backup_created:
                    raise DataError(
                        f"Live file '{rel}' is newer than backup '{backup_id}'.",
                        code=ErrorCode.CONFLICTING_RECORDS,
                        customer_message=(
                            "Restore refused because newer live metadata exists. "
                            "Pass allow_overwrite_newer=True to override."
                        ),
                    )
    else:
        for rel in entry_paths:
            _assert_no_symlink_components(target_workspace_dir, rel)

    root_fd = _open_root_dir_nofollow(target_workspace_dir)
    rollback_rel = (".restore_rollback", backup_id)
    rollback_root_fd: int | None = None
    restored_parts: list[tuple[str, ...]] = []
    backed_up_parts: list[tuple[str, ...]] = []
    created_dirs: list[tuple[tuple[str, ...], str]] = []
    rolled_back = False
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    running_total = 0

    try:
        rollback_root_fd = _open_parent_dir_from_root_fd(root_fd, rollback_rel)
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = info.filename
                parts = PurePosixPath(rel).parts
                parent_parts, leaf = parts[:-1], parts[-1]
                parent_fd = _open_parent_dir_from_root_fd(
                    root_fd, parent_parts, created_dirs=created_dirs
                )
                tmp_name = f".restore_{uuid4().hex[:8]}"
                tmp_created = False
                try:
                    try:
                        st = os.lstat(leaf, dir_fd=parent_fd)
                        if stat.S_ISLNK(st.st_mode):
                            raise SecurityError(
                                "Symlink detected at restore destination file.",
                                code=ErrorCode.PATH_TRAVERSAL_DETECTED,
                                customer_message="Access denied.",
                            )
                        if stat.S_ISREG(st.st_mode):
                            _snapshot_file_dir_fd(parent_fd, leaf, rollback_root_fd, parts)
                            backed_up_parts.append(parts)
                    except FileNotFoundError:
                        pass

                    tmp_fd = os.open(tmp_name, open_flags, 0o600, dir_fd=parent_fd)
                    tmp_created = True
                    actual_sz = 0
                    with os.fdopen(tmp_fd, "wb") as out, zf.open(info, "r") as src:
                        while True:
                            chunk = src.read(_READ_CHUNK_BYTES)
                            if not chunk:
                                break
                            actual_sz += len(chunk)
                            if actual_sz > lim_entry or running_total + actual_sz > lim_total:
                                raise ProcessingError(
                                    "Restore exceeded configured uncompressed size limit.",
                                    code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
                                )
                            out.write(chunk)
                        out.flush()
                        os.fsync(out.fileno())
                    running_total += actual_sz
                    os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                    tmp_created = False
                    restored_parts.append(parts)
                finally:
                    if tmp_created:
                        try:
                            os.unlink(tmp_name, dir_fd=parent_fd)
                        except OSError as exc:
                            _log_rollback_error("temp_unlink", exc)
                    os.close(parent_fd)
    except Exception as exc:
        rolled_back = True
        rollback_errors = 0
        if rollback_root_fd is not None:
            for parts in backed_up_parts:
                try:
                    _restore_snapshot_dir_fd(root_fd, rollback_root_fd, parts)
                except OSError as rb_exc:
                    rollback_errors += 1
                    _log_rollback_error("rollback_restore", rb_exc)
        existing_set = set(backed_up_parts)
        for parts in restored_parts:
            if parts not in existing_set:
                try:
                    p_fd = _open_existing_parent_dir_from_root_fd(root_fd, parts[:-1])
                    try:
                        os.unlink(parts[-1], dir_fd=p_fd)
                    finally:
                        os.close(p_fd)
                except OSError as rb_exc:
                    rollback_errors += 1
                    _log_rollback_error("rollback_unlink", rb_exc)
        for parent_parts, leaf_dir in reversed(created_dirs):
            try:
                p_fd = _open_existing_parent_dir_from_root_fd(root_fd, parent_parts)
                try:
                    os.rmdir(leaf_dir, dir_fd=p_fd)
                finally:
                    os.close(p_fd)
            except OSError as rb_exc:
                _log_rollback_error("rollback_rmdir", rb_exc)
        if isinstance(exc, (ProcessingError, SecurityError, InfrastructureError)):
            raise
        suffix = (
            f" (with {rollback_errors} rollback error(s) logged)" if rollback_errors else ""
        )
        raise InfrastructureError(
            f"Restore failed and rolled back{suffix}: {type(exc).__name__}",
            code=ErrorCode.STORAGE_UNAVAILABLE,
        ) from exc
    finally:
        if rollback_root_fd is not None:
            os.close(rollback_root_fd)
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            rb_parent_fd = os.open(".restore_rollback", dir_flags, dir_fd=root_fd)
            try:
                _rmtree_dir_fd_nofollow(rb_parent_fd, backup_id)
            finally:
                os.close(rb_parent_fd)
            try:
                os.rmdir(".restore_rollback", dir_fd=root_fd)
            except OSError as rmd_exc:
                # ENOTEMPTY is expected when another concurrent restore is active.
                if rmd_exc.errno not in {None, 2, 39}:  # ENOENT, ENOTEMPTY
                    _log_rollback_error("rollback_parent_cleanup", rmd_exc)
        except FileNotFoundError:
            pass
        except OSError as cln_exc:
            _log_rollback_error("rollback_cleanup", cln_exc)
        os.close(root_fd)

    return RestoreResult(
        backup_id=backup_id,
        target_workspace=str(target_workspace_dir),
        restored_files=len(restored_parts),
        rolled_back=rolled_back,
        message=f"Restored {len(restored_parts)} metadata file(s) from {backup_id}.",
    )
