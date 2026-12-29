"""SQLite persistence for Workora-owned business state.

Connections are short-lived and thread-local by construction. The module does not
share connections, execute engine work, publish files, or provide user authorization.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import urllib.parse
from _thread import LockType
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Final
from uuid import uuid4

from workora_engine.application.domain import (
    CoordinatedSnapshot,
    CustomerApproval,
    DataHold,
    DeletionReason,
    DeletionTombstone,
    DeletionTombstoneStatus,
    DpcExecution,
    DpcExecutionState,
    DpcQaStatus,
    DpcReviewDecision,
    DpcReviewDecisionReason,
    DpcReviewDecisionType,
    DpcReviewFinding,
    DpcReviewReason,
    ExternalIdentity,
    HoldReasonCategory,
    HoldStatus,
    InputFileReference,
    MembershipRole,
    Organisation,
    OrganisationMembership,
    ProcessingJobReference,
    ProcessingPreference,
    QuarantineUpload,
    QuarantineUploadStatus,
    RecoveryIntent,
    RecoveryIntentState,
    RequestScopeVersion,
    RequestStatus,
    RetentionDataCategory,
    RetentionPolicy,
    RetentionPolicyStatus,
    RetentionStartEvent,
    ServiceRequest,
    SnapshotStatus,
    WorkoraUser,
    new_id,
    utc_now,
)
from workora_engine.application.migrations import MIGRATIONS
from workora_engine.storage.process_guard import acquire_storage_root

_BUSY_TIMEOUT_MS: Final[int] = 5_000
_MIN_SQLITE_VERSION: Final[tuple[int, int, int]] = (3, 37, 0)
_DATABASE_WRITE_LOCKS: Final[dict[str, LockType]] = {}
_DATABASE_WRITE_LOCKS_GUARD = Lock()
_REQUEST_EVENT: Final[str] = "REQUEST_CREATED"
_ALLOWED_REQUEST_TRANSITIONS: Final[dict[RequestStatus, frozenset[RequestStatus]]] = {
    RequestStatus.DRAFT: frozenset({RequestStatus.SUBMITTED, RequestStatus.CANCELLED}),
    RequestStatus.SUBMITTED: frozenset(
        {RequestStatus.TRIAGE, RequestStatus.ON_HOLD, RequestStatus.DECLINED}
    ),
    RequestStatus.TRIAGE: frozenset(
        {
            RequestStatus.NEEDS_INFORMATION,
            RequestStatus.QUOTED,
            RequestStatus.ON_HOLD,
            RequestStatus.DECLINED,
        }
    ),
    RequestStatus.NEEDS_INFORMATION: frozenset(
        {RequestStatus.TRIAGE, RequestStatus.CANCELLED, RequestStatus.ON_HOLD}
    ),
    RequestStatus.QUOTED: frozenset(
        {
            RequestStatus.ACCEPTED,
            RequestStatus.TRIAGE,
            RequestStatus.CANCELLED,
            RequestStatus.DECLINED,
        }
    ),
    RequestStatus.ACCEPTED: frozenset(
        {RequestStatus.INTAKE_PENDING, RequestStatus.CANCELLED, RequestStatus.ON_HOLD}
    ),
    RequestStatus.INTAKE_PENDING: frozenset(
        {
            RequestStatus.READY,
            RequestStatus.NEEDS_INFORMATION,
            RequestStatus.CANCELLED,
            RequestStatus.ON_HOLD,
        }
    ),
    RequestStatus.READY: frozenset(
        {RequestStatus.PROCESSING, RequestStatus.CANCELLED, RequestStatus.ON_HOLD}
    ),
    RequestStatus.PROCESSING: frozenset(
        {
            RequestStatus.QUALITY_REVIEW,
            RequestStatus.REWORK_REQUIRED,
            RequestStatus.CANCELLED,
            RequestStatus.ON_HOLD,
        }
    ),
    RequestStatus.QUALITY_REVIEW: frozenset(
        {
            RequestStatus.DELIVERY_READY,
            RequestStatus.REWORK_REQUIRED,
            RequestStatus.ON_HOLD,
        }
    ),
    RequestStatus.REWORK_REQUIRED: frozenset(
        {RequestStatus.PROCESSING, RequestStatus.QUALITY_REVIEW, RequestStatus.ON_HOLD}
    ),
    RequestStatus.DELIVERY_READY: frozenset({RequestStatus.DELIVERED, RequestStatus.ON_HOLD}),
    RequestStatus.DELIVERED: frozenset({RequestStatus.COMPLETED, RequestStatus.ON_HOLD}),
    RequestStatus.ON_HOLD: frozenset(),
    RequestStatus.COMPLETED: frozenset(),
    RequestStatus.DECLINED: frozenset(),
    RequestStatus.CANCELLED: frozenset(),
}
_RECOVERY_TRANSITIONS: Final[dict[RecoveryIntentState, frozenset[RecoveryIntentState]]] = {
    RecoveryIntentState.PREPARED: frozenset(
        {RecoveryIntentState.FILESYSTEM_APPLIED, RecoveryIntentState.RECOVERY_REQUIRED}
    ),
    RecoveryIntentState.FILESYSTEM_APPLIED: frozenset(
        {RecoveryIntentState.COMPLETED, RecoveryIntentState.RECOVERY_REQUIRED}
    ),
    RecoveryIntentState.RECOVERY_REQUIRED: frozenset(
        {RecoveryIntentState.FILESYSTEM_APPLIED, RecoveryIntentState.COMPLETED}
    ),
    RecoveryIntentState.COMPLETED: frozenset(),
}
_RECOVERY_OPERATIONS: Final[frozenset[str]] = frozenset({"FILE_PROMOTION"})
_DPC_EXECUTION_TRANSITIONS: Final[dict[DpcExecutionState, frozenset[DpcExecutionState]]] = {
    DpcExecutionState.ACCEPTED: frozenset(
        {
            DpcExecutionState.PROCESSING,
            DpcExecutionState.FAILED,
            DpcExecutionState.HUMAN_REVIEW_REQUIRED,
        }
    ),
    DpcExecutionState.PROCESSING: frozenset(
        {
            DpcExecutionState.COMPLETED,
            DpcExecutionState.FAILED,
            DpcExecutionState.HUMAN_REVIEW_REQUIRED,
            DpcExecutionState.QA_REJECTED,
        }
    ),
    DpcExecutionState.COMPLETED: frozenset(
        {
            DpcExecutionState.DELIVERY_PENDING,
            DpcExecutionState.HUMAN_REVIEW_REQUIRED,
            DpcExecutionState.QA_REJECTED,
        }
    ),
    DpcExecutionState.FAILED: frozenset(),
    DpcExecutionState.HUMAN_REVIEW_REQUIRED: frozenset(
        {DpcExecutionState.DELIVERY_PENDING, DpcExecutionState.QA_REJECTED}
    ),
    DpcExecutionState.QA_REJECTED: frozenset(),
    DpcExecutionState.DELIVERY_PENDING: frozenset({DpcExecutionState.DELIVERED}),
    DpcExecutionState.DELIVERED: frozenset(),
}
_RETENTION_POLICY_TRANSITIONS: Final[
    dict[RetentionPolicyStatus, frozenset[RetentionPolicyStatus]]
] = {
    RetentionPolicyStatus.UNCONFIGURED: frozenset(
        {RetentionPolicyStatus.DRAFT, RetentionPolicyStatus.RETIRED}
    ),
    RetentionPolicyStatus.DRAFT: frozenset(
        {RetentionPolicyStatus.ACTIVE, RetentionPolicyStatus.RETIRED}
    ),
    RetentionPolicyStatus.ACTIVE: frozenset(
        {RetentionPolicyStatus.SUPERSEDED, RetentionPolicyStatus.RETIRED}
    ),
    RetentionPolicyStatus.SUPERSEDED: frozenset({RetentionPolicyStatus.RETIRED}),
    RetentionPolicyStatus.RETIRED: frozenset(),
}
_DELETION_TOMBSTONE_TRANSITIONS: Final[
    dict[DeletionTombstoneStatus, frozenset[DeletionTombstoneStatus]]
] = {
    DeletionTombstoneStatus.PENDING: frozenset(
        {
            DeletionTombstoneStatus.DELETING,
            DeletionTombstoneStatus.FAILED,
            DeletionTombstoneStatus.CANCELLED,
        }
    ),
    DeletionTombstoneStatus.DELETING: frozenset(
        {
            DeletionTombstoneStatus.PARTIAL,
            DeletionTombstoneStatus.BACKUP_EXPIRY_PENDING,
            DeletionTombstoneStatus.COMPLETED,
            DeletionTombstoneStatus.FAILED,
            DeletionTombstoneStatus.CANCELLED,
        }
    ),
    DeletionTombstoneStatus.PARTIAL: frozenset(
        {
            DeletionTombstoneStatus.DELETING,
            DeletionTombstoneStatus.BACKUP_EXPIRY_PENDING,
            DeletionTombstoneStatus.FAILED,
            DeletionTombstoneStatus.CANCELLED,
        }
    ),
    DeletionTombstoneStatus.BACKUP_EXPIRY_PENDING: frozenset(
        {
            DeletionTombstoneStatus.COMPLETED,
            DeletionTombstoneStatus.FAILED,
            DeletionTombstoneStatus.CANCELLED,
        }
    ),
    DeletionTombstoneStatus.COMPLETED: frozenset(),
    DeletionTombstoneStatus.FAILED: frozenset(
        {DeletionTombstoneStatus.DELETING, DeletionTombstoneStatus.CANCELLED}
    ),
    DeletionTombstoneStatus.CANCELLED: frozenset(),
}
_DATA_HOLD_TRANSITIONS: Final[dict[HoldStatus, frozenset[HoldStatus]]] = {
    HoldStatus.ACTIVE: frozenset({HoldStatus.RELEASED, HoldStatus.EXPIRED}),
    HoldStatus.RELEASED: frozenset(),
    HoldStatus.EXPIRED: frozenset({HoldStatus.RELEASED}),
}
_QUARANTINE_TRANSITIONS: Final[dict[QuarantineUploadStatus, frozenset[QuarantineUploadStatus]]] = {
    QuarantineUploadStatus.RECEIVING: frozenset(
        {
            QuarantineUploadStatus.VALIDATION_FAILED,
            QuarantineUploadStatus.SCAN_PENDING,
            QuarantineUploadStatus.REJECTED,
            QuarantineUploadStatus.RECOVERY_REQUIRED,
        }
    ),
    QuarantineUploadStatus.VALIDATION_FAILED: frozenset(),
    QuarantineUploadStatus.SCAN_PENDING: frozenset(
        {QuarantineUploadStatus.SCANNING, QuarantineUploadStatus.RECOVERY_REQUIRED}
    ),
    QuarantineUploadStatus.SCANNING: frozenset(
        {
            QuarantineUploadStatus.SCAN_CLEAN,
            QuarantineUploadStatus.SCAN_FAILED,
            QuarantineUploadStatus.REJECTED,
            QuarantineUploadStatus.RECOVERY_REQUIRED,
        }
    ),
    QuarantineUploadStatus.SCAN_CLEAN: frozenset(),
    QuarantineUploadStatus.SCAN_FAILED: frozenset(
        {QuarantineUploadStatus.SCANNING, QuarantineUploadStatus.RECOVERY_REQUIRED}
    ),
    QuarantineUploadStatus.REJECTED: frozenset({QuarantineUploadStatus.RECOVERY_REQUIRED}),
    QuarantineUploadStatus.RECOVERY_REQUIRED: frozenset(),
}


class PersistenceError(RuntimeError):
    """A persistence operation cannot safely proceed."""


class SchemaVersionError(PersistenceError):
    """The database schema is unsupported or has not been migrated."""


class IdempotencyConflictError(PersistenceError):
    """An idempotency key was reused for different canonical content."""


class OptimisticConcurrencyError(PersistenceError):
    """A record changed since the caller's expected version."""


class RecordNotFoundError(PersistenceError):
    """A tenant-scoped business record does not exist."""


class IdentityProvisioningConflictError(PersistenceError):
    """A verified external identity is already associated with an account."""


class InvalidStateTransitionError(PersistenceError):
    """A persisted business state transition is not permitted."""


@dataclass(frozen=True, slots=True)
class DatabaseHealth:
    ready: bool
    sqlite_version: str
    sqlite_threadsafe_mode: int
    dbapi_threadsafety: int
    schema_version: int
    journal_mode: str
    synchronous: int
    foreign_keys_enabled: bool
    busy_timeout_ms: int
    online_backup_supported: bool
    integrity: str
    foreign_key_violations: int
    wal_bytes: int


@dataclass(frozen=True, slots=True)
class WalCheckpoint:
    mode: str
    busy: int
    log_pages: int
    checkpointed_pages: int


@dataclass(frozen=True, slots=True)
class BackupVerification:
    path: Path
    schema_version: int
    integrity: str
    foreign_key_violations: int
    size_bytes: int


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _read_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise PersistenceError("Persisted timestamps must include a timezone.")
    return parsed.astimezone(UTC)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _database_write_lock(path: Path) -> LockType:
    key = os.path.normcase(str(path))
    with _DATABASE_WRITE_LOCKS_GUARD:
        lock = _DATABASE_WRITE_LOCKS.get(key)
        if lock is None:
            lock = Lock()
            _DATABASE_WRITE_LOCKS[key] = lock
        return lock


def _check_actor(actor_ref: str, correlation_id: str) -> None:
    if not actor_ref or len(actor_ref) > 128 or "\x00" in actor_ref:
        raise ValueError("actor_ref must be non-empty and at most 128 characters.")
    if not correlation_id or len(correlation_id) > 128 or "\x00" in correlation_id:
        raise ValueError("correlation_id must be non-empty and at most 128 characters.")


def _canonical_request_hash(request: ServiceRequest, scope: RequestScopeVersion) -> str:
    body = {
        "org_id": request.org_id,
        "requester_ref": request.requester_ref,
        "service_code": request.service_code,
        "scope_version": scope.scope_version,
        "scope_sha256": scope.scope_sha256,
        "configuration_version": request.configuration_version,
        "processing_preference": request.processing_preference.value,
        "processing_policy_version": request.processing_policy_version,
    }
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return _sha256_text(encoded)


def _safe_db_path(path: Path, *, must_exist: bool) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    candidate = Path(os.path.abspath(candidate))
    if candidate.is_symlink():
        raise PersistenceError("The SQLite database path must not be a symlink.")
    parent = candidate.parent
    if parent.is_symlink():
        raise PersistenceError("The SQLite database parent must not be a symlink.")
    for component in reversed(parent.parents):
        if component.is_symlink():
            raise PersistenceError("The SQLite database path must not contain symlink directories.")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if parent.is_symlink() or not parent.is_dir():
        raise PersistenceError("The SQLite database parent must be a local directory.")
    parent_stat = parent.stat()
    if hasattr(os, "getuid") and parent_stat.st_uid != os.getuid():
        raise PersistenceError("The SQLite database directory must be owned by this user.")
    parent_mode = stat.S_IMODE(parent_stat.st_mode)
    if parent_mode & 0o077 or parent_mode & 0o700 != 0o700:
        raise PersistenceError("The SQLite database directory must be owner-only (mode 0700).")
    try:
        file_stat = candidate.lstat()
    except FileNotFoundError:
        if must_exist:
            raise PersistenceError("The SQLite database does not exist.") from None
        return parent.resolve() / candidate.name
    if not stat.S_ISREG(file_stat.st_mode):
        raise PersistenceError("The SQLite database must be a regular file.")
    if hasattr(os, "getuid") and file_stat.st_uid != os.getuid():
        raise PersistenceError("The SQLite database file must be owned by this user.")
    if file_stat.st_nlink != 1:
        raise PersistenceError("The SQLite database file must not have hard-link aliases.")
    if stat.S_IMODE(file_stat.st_mode) & 0o077:
        raise PersistenceError("The SQLite database file must be owner-only (mode 0600).")
    return parent.resolve() / candidate.name


def _open_connection(path: Path, *, check_wal: bool = True) -> sqlite3.Connection:
    uri = f"file:{urllib.parse.quote(str(path), safe='/')}?mode=rw"
    connection = sqlite3.connect(
        uri, uri=True, timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA synchronous = FULL")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise PersistenceError("SQLite foreign-key enforcement could not be enabled.")
        if connection.execute("PRAGMA synchronous").fetchone()[0] != 2:
            raise PersistenceError("SQLite FULL synchronous mode could not be enabled.")
        if connection.execute("PRAGMA busy_timeout").fetchone()[0] != _BUSY_TIMEOUT_MS:
            raise PersistenceError("SQLite busy timeout does not match the bounded configuration.")
        if sqlite3.threadsafety == 0 or _sqlite_threadsafe_mode() == 0:
            raise PersistenceError("SQLite was compiled without thread-safe connection support.")
        if check_wal:
            mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if mode != "wal":
                raise PersistenceError("SQLite WAL is unavailable; business writes are blocked.")
        return connection
    except sqlite3.DatabaseError as exc:
        connection.close()
        raise PersistenceError("SQLite database is corrupt or unavailable.") from exc
    except BaseException:
        connection.close()
        raise


def _execute_script(connection: sqlite3.Connection, script: str) -> None:
    pending = ""
    for line in script.splitlines():
        pending += line + "\n"
        if sqlite3.complete_statement(pending):
            statement = pending.strip()
            pending = ""
            if statement:
                connection.execute(statement)
    if pending.strip():
        raise SchemaVersionError("A database migration contains an incomplete SQL statement.")


def _migration_checksum(sql: str) -> str:
    return _sha256_text(sql)


@lru_cache(maxsize=1)
def _sqlite_threadsafe_mode() -> int:
    with sqlite3.connect(":memory:") as connection:
        options = tuple(str(row[0]) for row in connection.execute("PRAGMA compile_options"))
    option = next((item for item in options if item.startswith("THREADSAFE=")), None)
    if option is None:
        raise PersistenceError("SQLite thread-safety compile mode is unavailable.")
    return int(option.partition("=")[2])


def _verify_connection(connection: sqlite3.Connection) -> tuple[str, int, int]:
    integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
    integrity = "; ".join(str(row[0]) for row in integrity_rows)
    foreign_key_violations = len(connection.execute("PRAGMA foreign_key_check").fetchall())
    schema_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    return integrity, foreign_key_violations, schema_version


def _backup_connection(connection: sqlite3.Connection, destination: Path) -> BackupVerification:
    dest_path = _safe_db_path(destination, must_exist=False)
    if dest_path.exists():
        raise PersistenceError("Backup destination already exists.")
    backup_connection = sqlite3.connect(dest_path)
    try:
        os.chmod(dest_path, 0o600)
        connection.backup(backup_connection, pages=256, sleep=0.05)
        backup_connection.commit()
    finally:
        backup_connection.close()
    return verify_database_backup(dest_path)


def _migrate(connection: sqlite3.Connection, database_path: Path) -> None:
    current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    target_version = MIGRATIONS[-1].version if MIGRATIONS else 0
    if current_version > target_version:
        raise SchemaVersionError(
            f"Database schema {current_version} is newer than supported schema {target_version}."
        )
    if current_version == target_version:
        _verify_migration_history(connection)
        return
    if current_version == 0:
        existing_tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if existing_tables:
            raise SchemaVersionError("Unversioned database contains application tables.")
    else:
        backup_path = database_path.with_name(
            f"{database_path.name}.pre-migration-{uuid4().hex}.sqlite"
        )
        verification = _backup_connection(connection, backup_path)
        if verification.integrity != "ok" or verification.foreign_key_violations:
            raise PersistenceError("Pre-migration backup failed integrity verification.")

    for migration in MIGRATIONS:
        if migration.version <= current_version:
            continue
        connection.execute("BEGIN EXCLUSIVE")
        try:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                ) STRICT"""
            )
            _execute_script(connection, migration.sql)
            connection.execute(
                "INSERT INTO schema_migrations "
                "(version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
                (
                    migration.version,
                    migration.name,
                    _migration_checksum(migration.sql),
                    _utc_text(utc_now()),
                ),
            )
            connection.execute(f"PRAGMA user_version = {migration.version}")
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
    _verify_migration_history(connection)


def _verify_migration_history(
    connection: sqlite3.Connection, schema_version: int | None = None
) -> None:
    version = (
        int(connection.execute("PRAGMA user_version").fetchone()[0])
        if schema_version is None
        else schema_version
    )
    try:
        rows = connection.execute(
            "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise SchemaVersionError("Database migration history is missing or unreadable.") from exc
    expected = {
        migration.version: migration for migration in MIGRATIONS if migration.version <= version
    }
    if len(rows) != len(expected):
        raise SchemaVersionError("Database migration history does not match supported migrations.")
    for row in rows:
        migration = expected.get(int(row["version"]))
        if (
            migration is None
            or row["name"] != migration.name
            or row["checksum"] != _migration_checksum(migration.sql)
        ):
            raise SchemaVersionError("Database migration history checksum does not match.")
    if version != (max(expected, default=0)):
        raise SchemaVersionError("Database user_version does not match the applied migrations.")


def initialize_database(path: Path) -> Path:
    """Create or explicitly migrate a private WAL database; never call from request startup."""
    if sqlite3.sqlite_version_info < _MIN_SQLITE_VERSION:
        raise PersistenceError(
            f"SQLite {'.'.join(map(str, _MIN_SQLITE_VERSION))} or newer is required "
            "for STRICT tables."
        )
    if sqlite3.threadsafety == 0 or _sqlite_threadsafe_mode() == 0:
        raise PersistenceError("SQLite was compiled without thread-safe connection support.")
    database_path = _safe_db_path(path, must_exist=False)
    acquire_storage_root(database_path.parent)
    with _database_write_lock(database_path):
        connection = sqlite3.connect(
            database_path, timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        try:
            os.chmod(database_path, 0o600)
            mode = str(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
            if mode != "wal":
                raise PersistenceError(
                    "SQLite refused WAL mode; refusing a silent journal-mode fallback."
                )
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA synchronous = FULL")
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise PersistenceError("SQLite foreign-key enforcement could not be enabled.")
            if connection.execute("PRAGMA synchronous").fetchone()[0] != 2:
                raise PersistenceError("SQLite FULL synchronous mode could not be enabled.")
            if connection.execute("PRAGMA busy_timeout").fetchone()[0] != _BUSY_TIMEOUT_MS:
                raise PersistenceError(
                    "SQLite busy timeout does not match the bounded configuration."
                )
            _migrate(connection, database_path)
            integrity, fk_violations, version = _verify_connection(connection)
            if integrity != "ok" or fk_violations or version != MIGRATIONS[-1].version:
                raise PersistenceError(
                    "SQLite initialization did not pass integrity/schema checks."
                )
        finally:
            connection.close()
        os.chmod(database_path, 0o600)
    return database_path


def verify_database_backup(path: Path) -> BackupVerification:
    """Verify an online SQLite backup using read-only integrity and FK checks."""
    backup_path = _safe_db_path(path, must_exist=True)
    uri = f"file:{urllib.parse.quote(str(backup_path), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.row_factory = sqlite3.Row
        integrity, fk_violations, schema_version = _verify_connection(connection)
        if integrity != "ok" or fk_violations:
            raise PersistenceError("SQLite backup failed integrity or foreign-key verification.")
        _verify_migration_history(connection, schema_version)
    finally:
        connection.close()
    return BackupVerification(
        path=backup_path,
        schema_version=schema_version,
        integrity=integrity,
        foreign_key_violations=fk_violations,
        size_bytes=backup_path.stat().st_size,
    )


def backup_database(source: Path, destination: Path) -> BackupVerification:
    """Take a consistent online backup; copying the database file is not supported."""
    source_path = _safe_db_path(source, must_exist=True)
    destination_path = _safe_db_path(destination, must_exist=False)
    if source_path == destination_path or destination_path.exists():
        raise PersistenceError("Backup destination must be a new, separate file.")
    acquire_storage_root(source_path.parent)
    connection = _open_connection(source_path)
    try:
        return _backup_connection(connection, destination_path)
    finally:
        connection.close()


class BusinessStore:
    """Transactional repository for Workora business references and lifecycle state."""

    def __init__(self, path: Path) -> None:
        self.path = _safe_db_path(path, must_exist=True)
        acquire_storage_root(self.path.parent)
        self.schema_version = MIGRATIONS[-1].version
        connection = _open_connection(self.path)
        try:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version != self.schema_version:
                raise SchemaVersionError(
                    "Database schema is not current; run explicit database migration "
                    "before startup."
                )
            _verify_migration_history(connection, version)
        finally:
            connection.close()

    @classmethod
    def create(cls, path: Path) -> BusinessStore:
        """Explicit setup helper for tests/admin bootstrap; normal startup uses open()."""
        return cls(initialize_database(path))

    @classmethod
    def open(cls, path: Path) -> BusinessStore:
        """Open only an already-migrated database; normal startup never migrates."""
        return cls(path)

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Yield an independent connection for a short read or write operation."""
        connection = _open_connection(self.path)
        try:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version != self.schema_version:
                raise SchemaVersionError(
                    "Database schema changed; reopen the business store after maintenance."
                )
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a short, serialized write transaction with rollback on every failure."""
        with _database_write_lock(self.path), self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise

    def health(self) -> DatabaseHealth:
        with self.connection() as connection:
            integrity, fk_violations, schema_version = _verify_connection(connection)
            journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            synchronous = int(connection.execute("PRAGMA synchronous").fetchone()[0])
            foreign_keys_enabled = int(connection.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
            busy_timeout_ms = int(connection.execute("PRAGMA busy_timeout").fetchone()[0])
        sqlite_threadsafe_mode = _sqlite_threadsafe_mode()
        online_backup_supported = hasattr(sqlite3.Connection, "backup")
        wal_path = Path(f"{self.path}-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        return DatabaseHealth(
            ready=(
                integrity == "ok"
                and fk_violations == 0
                and schema_version == MIGRATIONS[-1].version
                and journal_mode == "wal"
                and synchronous == 2
                and foreign_keys_enabled
                and busy_timeout_ms == _BUSY_TIMEOUT_MS
                and sqlite_threadsafe_mode > 0
                and sqlite3.threadsafety > 0
                and online_backup_supported
            ),
            sqlite_version=sqlite3.sqlite_version,
            sqlite_threadsafe_mode=sqlite_threadsafe_mode,
            dbapi_threadsafety=sqlite3.threadsafety,
            schema_version=schema_version,
            journal_mode=journal_mode,
            synchronous=synchronous,
            foreign_keys_enabled=foreign_keys_enabled,
            busy_timeout_ms=busy_timeout_ms,
            online_backup_supported=online_backup_supported,
            integrity=integrity,
            foreign_key_violations=fk_violations,
            wal_bytes=wal_bytes,
        )

    def checkpoint_wal(self, mode: str = "PASSIVE", *, maintenance: bool = False) -> WalCheckpoint:
        """Checkpoint WAL; blocking modes require an explicit maintenance window."""
        normalized = mode.upper()
        if normalized not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError("Checkpoint mode must be PASSIVE, FULL, RESTART, or TRUNCATE.")
        if normalized != "PASSIVE" and not maintenance:
            raise ValueError("Blocking WAL checkpoints require a maintenance window.")
        with self.connection() as connection:
            result = connection.execute(f"PRAGMA wal_checkpoint({normalized})").fetchone()
        return WalCheckpoint(
            mode=normalized,
            busy=int(result[0]),
            log_pages=int(result[1]),
            checkpointed_pages=int(result[2]),
        )

    def create_organisation(
        self, organisation: Organisation, *, actor_ref: str, correlation_id: str
    ) -> Organisation:
        _check_actor(actor_ref, correlation_id)
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO organisations "
                "(org_id, tenant_id, display_name, created_at, status, updated_at, version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    organisation.org_id,
                    organisation.tenant_id,
                    organisation.display_name,
                    _utc_text(organisation.created_at),
                    organisation.status.value,
                    _utc_text(organisation.updated_at),
                    organisation.version,
                ),
            )
            self._append_event(
                connection,
                org_id=organisation.org_id,
                actor_ref=actor_ref,
                event_type="ORGANISATION_CREATED",
                entity_type="organisation",
                entity_ref=organisation.org_id,
                correlation_id=correlation_id,
            )
        return organisation

    def provision_user(
        self,
        user: WorkoraUser,
        identity: ExternalIdentity,
        *,
        actor_ref: str,
        correlation_id: str,
    ) -> WorkoraUser:
        _check_actor(actor_ref, correlation_id)
        if (
            user.status.value != "ACTIVE"
            or user.version != 0
            or identity.status.value != "ACTIVE"
            or identity.version != 0
            or not identity.email_verified
            or identity.user_id != user.user_id
        ):
            raise ValueError("New accounts require an active user and verified identity.")
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO users (user_id, status, created_at, updated_at, version)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    user.user_id,
                    user.status.value,
                    _utc_text(user.created_at),
                    _utc_text(user.updated_at),
                    user.version,
                ),
            )
            cursor = connection.execute(
                """INSERT INTO external_identities (
                    identity_id, user_id, issuer, subject, email_verified, status, created_at,
                    revoked_by_ref, revoked_at, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?) ON CONFLICT (issuer, subject)
                   DO NOTHING""",
                (
                    identity.identity_id,
                    identity.user_id,
                    identity.issuer,
                    identity.subject,
                    int(identity.email_verified),
                    identity.status.value,
                    _utc_text(identity.created_at),
                    identity.version,
                ),
            )
            if cursor.rowcount != 1:
                raise IdentityProvisioningConflictError(
                    "The verified identity is already associated with an account."
                )
            self._append_audit_only(
                connection,
                org_id=None,
                actor_ref=actor_ref,
                event_type="USER_CREATED",
                entity_type="user",
                entity_ref=user.user_id,
                correlation_id=correlation_id,
            )
            self._append_audit_only(
                connection,
                org_id=None,
                actor_ref=actor_ref,
                event_type="IDENTITY_ASSOCIATED",
                entity_type="external_identity",
                entity_ref=identity.identity_id,
                correlation_id=correlation_id,
            )
        return user

    def provision_organisation(
        self,
        organisation: Organisation,
        owner_membership: OrganisationMembership,
        *,
        actor_ref: str,
        correlation_id: str,
    ) -> Organisation:
        _check_actor(actor_ref, correlation_id)
        if (
            owner_membership.org_id != organisation.org_id
            or owner_membership.role is not MembershipRole.OWNER
            or owner_membership.status.value != "ACTIVE"
            or owner_membership.can_approve_quotes
            or owner_membership.version != 0
        ):
            raise ValueError("Organisation provisioning requires its initial active owner.")
        with self.transaction() as connection:
            eligible_owner = connection.execute(
                """SELECT 1 FROM users AS u
                   JOIN external_identities AS i ON i.user_id = u.user_id
                   WHERE u.user_id = ? AND u.status = 'ACTIVE'
                     AND i.status = 'ACTIVE' AND i.email_verified = 1
                   LIMIT 1""",
                (owner_membership.user_id,),
            ).fetchone()
            if eligible_owner is None:
                raise ValueError("Initial organisation owner must have a verified identity.")
            connection.execute(
                """INSERT INTO organisations (
                    org_id, tenant_id, display_name, created_at, status, updated_at, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    organisation.org_id,
                    organisation.tenant_id,
                    organisation.display_name,
                    _utc_text(organisation.created_at),
                    organisation.status.value,
                    _utc_text(organisation.updated_at),
                    organisation.version,
                ),
            )
            connection.execute(
                """INSERT INTO organisation_memberships (
                    membership_id, org_id, user_id, role, status, can_approve_quotes,
                    granted_by_ref, created_at, updated_at, revoked_by_ref, revoked_at, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)""",
                (
                    owner_membership.membership_id,
                    owner_membership.org_id,
                    owner_membership.user_id,
                    owner_membership.role.value,
                    owner_membership.status.value,
                    int(owner_membership.can_approve_quotes),
                    owner_membership.granted_by_ref,
                    _utc_text(owner_membership.created_at),
                    _utc_text(owner_membership.updated_at),
                    owner_membership.version,
                ),
            )
            self._append_event(
                connection,
                org_id=organisation.org_id,
                actor_ref=actor_ref,
                event_type="ORGANISATION_CREATED",
                entity_type="organisation",
                entity_ref=organisation.org_id,
                correlation_id=correlation_id,
            )
            self._append_event(
                connection,
                org_id=organisation.org_id,
                actor_ref=actor_ref,
                event_type="MEMBERSHIP_CREATED",
                entity_type="organisation_membership",
                entity_ref=owner_membership.membership_id,
                correlation_id=correlation_id,
                to_state=owner_membership.role.value,
            )
        return organisation

    def record_authorization_denied(
        self,
        *,
        actor_ref: str,
        capability: str,
        reason_code: str,
        correlation_id: str,
        org_id: str | None = None,
    ) -> None:
        _check_actor(actor_ref, correlation_id)
        _check_actor(capability, correlation_id)
        _check_actor(reason_code, correlation_id)
        with self.transaction() as connection:
            if (
                org_id is not None
                and connection.execute(
                    "SELECT 1 FROM organisations WHERE org_id = ?", (org_id,)
                ).fetchone()
                is None
            ):
                org_id = None
            self._append_audit_only(
                connection,
                org_id=org_id,
                actor_ref=actor_ref,
                event_type="AUTHORIZATION_DENIED",
                entity_type="authorization",
                entity_ref="identity_boundary",
                correlation_id=correlation_id,
                from_state=reason_code,
                to_state=capability,
                outcome="REJECTED",
            )

    def create_request(
        self,
        request: ServiceRequest,
        scope: RequestScopeVersion,
        *,
        idempotency_key: str,
        correlation_id: str,
    ) -> ServiceRequest:
        _check_actor(request.requester_ref, correlation_id)
        if request.status is not RequestStatus.DRAFT or request.version != 0:
            raise ValueError("New requests must begin in DRAFT at version zero.")
        if request.request_id != scope.request_id or request.org_id != scope.org_id:
            raise ValueError("Request and scope identifiers must match.")
        if (
            request.scope_version != scope.scope_version
            or request.configuration_version != scope.configuration_version
        ):
            raise ValueError("Request and immutable scope version do not match.")
        if len(idempotency_key) < 16 or len(idempotency_key) > 255 or "\x00" in idempotency_key:
            raise ValueError("Idempotency keys must contain between 16 and 255 characters.")
        key_hash = _sha256_text(idempotency_key)
        body_hash = _canonical_request_hash(request, scope)
        with self.transaction() as connection:
            prior = connection.execute(
                """SELECT body_sha256, entity_ref FROM idempotency_records
                   WHERE org_id = ? AND actor_ref = ? AND operation = ? AND key_sha256 = ?""",
                (request.org_id, request.requester_ref, "CREATE_REQUEST", key_hash),
            ).fetchone()
            if prior is not None:
                if prior["body_sha256"] != body_hash:
                    raise IdempotencyConflictError(
                        "Idempotency key was used with different request content."
                    )
                return self._load_request(connection, request.org_id, str(prior["entity_ref"]))
            connection.execute(
                """INSERT INTO service_requests (
                    request_id, org_id, requester_ref, service_code, status, scope_version,
                    configuration_version, processing_preference, processing_policy_version,
                    created_at, updated_at, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    request.request_id,
                    request.org_id,
                    request.requester_ref,
                    request.service_code,
                    request.status.value,
                    request.scope_version,
                    request.configuration_version,
                    request.processing_preference.value,
                    request.processing_policy_version,
                    _utc_text(request.created_at),
                    _utc_text(request.updated_at),
                    request.version,
                ),
            )
            connection.execute(
                """INSERT INTO request_scope_versions (
                    request_id, org_id, scope_version, configuration_version, scope_json,
                    scope_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    scope.request_id,
                    scope.org_id,
                    scope.scope_version,
                    scope.configuration_version,
                    scope.scope_json,
                    scope.scope_sha256,
                    _utc_text(scope.created_at),
                ),
            )
            connection.execute(
                """INSERT INTO idempotency_records (
                    org_id, actor_ref, operation, key_sha256, body_sha256, entity_ref, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    request.org_id,
                    request.requester_ref,
                    "CREATE_REQUEST",
                    key_hash,
                    body_hash,
                    request.request_id,
                    _utc_text(utc_now()),
                ),
            )
            self._append_event(
                connection,
                org_id=request.org_id,
                actor_ref=request.requester_ref,
                event_type=_REQUEST_EVENT,
                entity_type="request",
                entity_ref=request.request_id,
                correlation_id=correlation_id,
            )
        return request

    def get_request(self, org_id: str, request_id: str) -> ServiceRequest:
        with self.connection() as connection:
            return self._load_request(connection, org_id, request_id)

    def get_request_scope(self, org_id: str, request_id: str, version: int) -> RequestScopeVersion:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT s.* FROM request_scope_versions AS s
                   JOIN service_requests AS r ON r.request_id = s.request_id AND r.org_id = s.org_id
                   WHERE s.org_id = ? AND s.request_id = ? AND s.scope_version = ?""",
                (org_id, request_id, version),
            ).fetchone()
        if row is None:
            raise RecordNotFoundError("Request scope was not found in this organisation.")
        return RequestScopeVersion(
            request_id=str(row["request_id"]),
            org_id=str(row["org_id"]),
            scope_version=int(row["scope_version"]),
            configuration_version=str(row["configuration_version"]),
            scope_json=str(row["scope_json"]),
            scope_sha256=str(row["scope_sha256"]),
            created_at=_read_datetime(str(row["created_at"])),
        )

    def transition_request(
        self,
        org_id: str,
        request_id: str,
        target: RequestStatus,
        *,
        expected_version: int,
        actor_ref: str,
        correlation_id: str,
    ) -> ServiceRequest:
        _check_actor(actor_ref, correlation_id)
        if not isinstance(target, RequestStatus):
            raise ValueError("target must be a RequestStatus.")
        with self.transaction() as connection:
            current = self._load_request(connection, org_id, request_id)
            if current.version != expected_version:
                raise OptimisticConcurrencyError("Request version changed; reload before retrying.")
            if target not in _ALLOWED_REQUEST_TRANSITIONS[current.status]:
                raise InvalidStateTransitionError(
                    f"Request transition {current.status.value} -> {target.value} is not allowed."
                )
            now = utc_now()
            updated_version = current.version + 1
            result = connection.execute(
                """UPDATE service_requests SET status = ?, updated_at = ?, version = ?
                   WHERE org_id = ? AND request_id = ? AND version = ?""",
                (
                    target.value,
                    _utc_text(now),
                    updated_version,
                    org_id,
                    request_id,
                    expected_version,
                ),
            )
            if result.rowcount != 1:
                raise OptimisticConcurrencyError("Request version changed during transition.")
            self._append_event(
                connection,
                org_id=org_id,
                actor_ref=actor_ref,
                event_type="REQUEST_TRANSITIONED",
                entity_type="request",
                entity_ref=request_id,
                correlation_id=correlation_id,
                from_state=current.status.value,
                to_state=target.value,
            )
            return ServiceRequest(
                request_id=current.request_id,
                org_id=current.org_id,
                requester_ref=current.requester_ref,
                service_code=current.service_code,
                status=target,
                scope_version=current.scope_version,
                configuration_version=current.configuration_version,
                processing_preference=current.processing_preference,
                processing_policy_version=current.processing_policy_version,
                created_at=current.created_at,
                updated_at=now,
                version=updated_version,
            )

    def create_dpc_execution(
        self,
        execution: DpcExecution,
        *,
        actor_ref: str,
        correlation_id: str,
    ) -> DpcExecution:
        _check_actor(actor_ref, correlation_id)
        if actor_ref != execution.actor_ref:
            raise ValueError("DPC execution actor must match the authorized actor.")
        if (
            execution.state is not DpcExecutionState.ACCEPTED
            or execution.version != 0
            or execution.qa_status is not None
            or execution.failure_code is not None
            or execution.delivery_id is not None
            or execution.output_manifest_key is not None
        ):
            raise ValueError("New DPC executions must begin ACCEPTED at version zero.")
        with self.transaction() as connection:
            existing = connection.execute(
                """SELECT * FROM dpc_executions
                   WHERE org_id = ? AND actor_ref = ? AND idempotency_key_hash = ?""",
                (execution.org_id, actor_ref, execution.idempotency_key_hash),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["request_sha256"]) != execution.request_sha256
                    or (
                        str(existing["retry_of_execution_id"])
                        if existing["retry_of_execution_id"] is not None
                        else None
                    )
                    != execution.retry_of_execution_id
                ):
                    raise IdempotencyConflictError(
                        "DPC idempotency key was reused for different inputs or retry lineage."
                    )
                return self._dpc_execution_from_row(existing)

            organisation = connection.execute(
                "SELECT 1 FROM organisations WHERE org_id = ? AND status = 'ACTIVE'",
                (execution.org_id,),
            ).fetchone()
            request = connection.execute(
                """SELECT status FROM service_requests
                   WHERE org_id = ? AND request_id = ? AND service_code = 'DPC'""",
                (execution.org_id, execution.request_id),
            ).fetchone()
            if organisation is None or request is None:
                raise RecordNotFoundError("DPC request was not found in this organisation.")
            if str(request["status"]) != RequestStatus.READY.value:
                raise InvalidStateTransitionError("DPC execution requires a READY request.")
            if execution.retry_of_execution_id is not None:
                parent_row = connection.execute(
                    """SELECT * FROM dpc_executions
                       WHERE org_id = ? AND execution_id = ?""",
                    (execution.org_id, execution.retry_of_execution_id),
                ).fetchone()
                if parent_row is None:
                    raise RecordNotFoundError("Retry source was not found in this organisation.")
                parent = self._dpc_execution_from_row(parent_row)
                if (
                    parent.state is not DpcExecutionState.FAILED
                    or parent.request_id != execution.request_id
                    or parent.offer_version != execution.offer_version
                    or parent.configuration_fingerprint != execution.configuration_fingerprint
                    or parent.input_manifest_sha256 != execution.input_manifest_sha256
                    or parent.request_sha256 != execution.request_sha256
                    or parent.engine_job_id != execution.engine_job_id
                    or parent.engine_execution_id == execution.engine_execution_id
                ):
                    raise InvalidStateTransitionError(
                        "A retry must retain the failed execution's tenant, request, "
                        "input and configuration."
                    )
            connection.execute(
                """INSERT INTO dpc_executions (
                    execution_id, org_id, request_id, actor_ref, offer_version,
                    configuration_fingerprint, input_manifest_sha256, idempotency_key_hash,
                    request_sha256, engine_job_id, engine_execution_id, output_manifest_key,
                    retry_of_execution_id, state, input_file_count, input_bytes, input_record_count,
                    output_record_count, exception_count, qa_status, failure_code, delivery_id,
                    created_at, updated_at, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, NULL,
                          NULL, NULL, NULL, NULL, NULL, ?, ?, 0)""",
                (
                    execution.execution_id,
                    execution.org_id,
                    execution.request_id,
                    execution.actor_ref,
                    execution.offer_version,
                    execution.configuration_fingerprint,
                    execution.input_manifest_sha256,
                    execution.idempotency_key_hash,
                    execution.request_sha256,
                    execution.engine_job_id,
                    execution.engine_execution_id,
                    execution.retry_of_execution_id,
                    execution.state.value,
                    _utc_text(execution.created_at),
                    _utc_text(execution.updated_at),
                ),
            )
            self._append_event(
                connection,
                org_id=execution.org_id,
                actor_ref=actor_ref,
                event_type="DPC_EXECUTION_CREATED",
                entity_type="dpc_execution",
                entity_ref=execution.execution_id,
                correlation_id=correlation_id,
                to_state=execution.state.value,
            )
            return execution

    def get_dpc_execution(self, org_id: str, execution_id: str) -> DpcExecution:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT * FROM dpc_executions
                   WHERE org_id = ? AND execution_id = ?""",
                (org_id, execution_id),
            ).fetchone()
        if row is None:
            raise RecordNotFoundError("DPC execution was not found in this organisation.")
        return self._dpc_execution_from_row(row)

    def transition_dpc_execution(
        self,
        org_id: str,
        execution_id: str,
        target: DpcExecutionState,
        *,
        expected_version: int,
        actor_ref: str,
        correlation_id: str,
        qa_status: DpcQaStatus | None = None,
        input_file_count: int | None = None,
        input_bytes: int | None = None,
        input_record_count: int | None = None,
        output_record_count: int | None = None,
        exception_count: int | None = None,
        failure_code: str | None = None,
        delivery_id: str | None = None,
        output_manifest_key: str | None = None,
        findings: tuple[DpcReviewFinding, ...] = (),
    ) -> DpcExecution:
        _check_actor(actor_ref, correlation_id)
        if not isinstance(target, DpcExecutionState):
            raise ValueError("target must be a DpcExecutionState.")
        if target is DpcExecutionState.FAILED and failure_code is None:
            raise ValueError("Failed DPC executions require a safe failure code.")
        if target is not DpcExecutionState.FAILED and failure_code is not None:
            raise ValueError("failure_code is only valid for a FAILED execution.")
        if target is DpcExecutionState.DELIVERED and delivery_id is None:
            raise ValueError("Delivered DPC executions require a delivery reference.")
        if target is not DpcExecutionState.DELIVERED and delivery_id is not None:
            raise ValueError("delivery_id is only valid for a DELIVERED execution.")
        qa_values = (
            input_file_count,
            input_bytes,
            input_record_count,
            output_record_count,
            exception_count,
        )
        if qa_status is None and any(value is not None for value in qa_values):
            raise ValueError("QA counts require a QA status.")
        if qa_status is not None and any(value is None for value in qa_values):
            raise ValueError("A QA status requires every QA count.")
        if target is DpcExecutionState.HUMAN_REVIEW_REQUIRED and not findings:
            raise ValueError("Human review requires at least one sanitized finding.")
        with self.transaction() as connection:
            current = self._dpc_execution_from_row(
                self._load_dpc_execution_row(connection, org_id, execution_id)
            )
            if current.version != expected_version:
                raise OptimisticConcurrencyError(
                    "DPC execution version changed; reload before retrying."
                )
            if target not in _DPC_EXECUTION_TRANSITIONS[current.state]:
                raise InvalidStateTransitionError(
                    f"DPC execution transition {current.state.value} -> {target.value} "
                    "is not allowed."
                )
            for finding in findings:
                if finding.org_id != org_id or finding.execution_id != execution_id:
                    raise ValueError("Review findings must match the execution tenant and ID.")
            if len({finding.exception_ref for finding in findings}) != len(findings):
                raise ValueError("Review finding references must be unique.")
            now = max(utc_now(), current.updated_at)
            resolved_manifest_key = (
                output_manifest_key
                if output_manifest_key is not None
                else current.output_manifest_key
            )
            if target is DpcExecutionState.COMPLETED and resolved_manifest_key is None:
                raise ValueError("A completed DPC execution requires its output manifest key.")
            if (
                target
                in {
                    DpcExecutionState.DELIVERY_PENDING,
                    DpcExecutionState.DELIVERED,
                }
                and resolved_manifest_key is None
            ):
                raise ValueError("Delivery requires the execution output manifest.")
            updated = replace(
                current,
                state=target,
                output_manifest_key=resolved_manifest_key,
                input_file_count=(
                    input_file_count if qa_status is not None else current.input_file_count
                ),
                input_bytes=input_bytes if qa_status is not None else current.input_bytes,
                input_record_count=(
                    input_record_count if qa_status is not None else current.input_record_count
                ),
                output_record_count=(
                    output_record_count if qa_status is not None else current.output_record_count
                ),
                exception_count=(
                    exception_count if qa_status is not None else current.exception_count
                ),
                qa_status=qa_status if qa_status is not None else current.qa_status,
                failure_code=failure_code,
                delivery_id=delivery_id,
                updated_at=now,
                version=current.version + 1,
            )
            result = connection.execute(
                """UPDATE dpc_executions SET state = ?, output_manifest_key = ?,
                          input_file_count = ?, input_bytes = ?,
                          input_record_count = ?, output_record_count = ?, exception_count = ?,
                          qa_status = ?, failure_code = ?, delivery_id = ?, updated_at = ?,
                          version = ?
                   WHERE org_id = ? AND execution_id = ? AND version = ?""",
                (
                    updated.state.value,
                    updated.output_manifest_key,
                    updated.input_file_count,
                    updated.input_bytes,
                    updated.input_record_count,
                    updated.output_record_count,
                    updated.exception_count,
                    updated.qa_status.value if updated.qa_status is not None else None,
                    updated.failure_code,
                    updated.delivery_id,
                    _utc_text(updated.updated_at),
                    updated.version,
                    org_id,
                    execution_id,
                    expected_version,
                ),
            )
            if result.rowcount != 1:
                raise OptimisticConcurrencyError("DPC execution version changed during transition.")
            for finding in findings:
                connection.execute(
                    """INSERT INTO dpc_review_findings (
                        finding_id, org_id, execution_id, reason, exception_ref, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        finding.finding_id,
                        finding.org_id,
                        finding.execution_id,
                        finding.reason.value,
                        finding.exception_ref,
                        _utc_text(finding.created_at),
                    ),
                )
            self._append_event(
                connection,
                org_id=org_id,
                actor_ref=actor_ref,
                event_type="DPC_EXECUTION_TRANSITIONED",
                entity_type="dpc_execution",
                entity_ref=execution_id,
                correlation_id=correlation_id,
                from_state=current.state.value,
                to_state=target.value,
                outcome=(
                    "REJECTED"
                    if target in {DpcExecutionState.FAILED, DpcExecutionState.QA_REJECTED}
                    else "SUCCEEDED"
                ),
            )
            return updated

    def list_dpc_review_findings(
        self, org_id: str, execution_id: str
    ) -> tuple[DpcReviewFinding, ...]:
        with self.connection() as connection:
            self._load_dpc_execution_row(connection, org_id, execution_id)
            rows = connection.execute(
                """SELECT finding_id, org_id, execution_id, reason, exception_ref, created_at
                   FROM dpc_review_findings
                   WHERE org_id = ? AND execution_id = ?
                   ORDER BY created_at, finding_id""",
                (org_id, execution_id),
            ).fetchall()
        return tuple(
            DpcReviewFinding(
                finding_id=str(row["finding_id"]),
                org_id=str(row["org_id"]),
                execution_id=str(row["execution_id"]),
                reason=DpcReviewReason(str(row["reason"])),
                exception_ref=str(row["exception_ref"]),
                created_at=_read_datetime(str(row["created_at"])),
            )
            for row in rows
        )

    def decide_dpc_review(
        self,
        decision: DpcReviewDecision,
        *,
        expected_version: int,
        correlation_id: str,
    ) -> DpcExecution:
        _check_actor(decision.actor_ref, correlation_id)
        expected_state = (
            DpcExecutionState.DELIVERY_PENDING
            if decision.decision is DpcReviewDecisionType.APPROVE_FOR_DELIVERY
            else DpcExecutionState.QA_REJECTED
        )
        expected_reason = (
            DpcReviewDecisionReason.ACCEPTED_AFTER_REVIEW
            if decision.decision is DpcReviewDecisionType.APPROVE_FOR_DELIVERY
            else DpcReviewDecisionReason.REJECTED_UNRESOLVED
        )
        if decision.reason is not expected_reason:
            raise ValueError("Review decision reason does not match the selected decision.")
        with self.transaction() as connection:
            current = self._dpc_execution_from_row(
                self._load_dpc_execution_row(connection, decision.org_id, decision.execution_id)
            )
            if current.version != expected_version:
                raise OptimisticConcurrencyError(
                    "DPC execution version changed; reload before recording review."
                )
            if current.state is not DpcExecutionState.HUMAN_REVIEW_REQUIRED:
                raise InvalidStateTransitionError(
                    "Only an execution requiring human review can receive a review decision."
                )
            if decision.decision is DpcReviewDecisionType.APPROVE_FOR_DELIVERY and (
                current.qa_status is not DpcQaStatus.REVIEW_REQUIRED
                or current.output_manifest_key is None
                or current.output_record_count is None
                or current.output_record_count < 1
            ):
                raise InvalidStateTransitionError(
                    "Only a processed execution with output may be approved for delivery."
                )
            findings = connection.execute(
                """SELECT exception_ref, reason FROM dpc_review_findings
                   WHERE org_id = ? AND execution_id = ? ORDER BY exception_ref""",
                (decision.org_id, decision.execution_id),
            ).fetchall()
            if tuple(sorted(str(row["exception_ref"]) for row in findings)) != tuple(
                sorted(decision.exception_refs)
            ):
                raise ValueError("Review decision must reference every finding exactly.")
            if decision.decision is DpcReviewDecisionType.APPROVE_FOR_DELIVERY and any(
                str(row["reason"])
                in {
                    DpcReviewReason.AMBIGUOUS_MAPPING.value,
                    DpcReviewReason.DUPLICATE_BUSINESS_KEY.value,
                    DpcReviewReason.UNSUPPORTED_CURRENCY.value,
                    DpcReviewReason.INVALID_INPUT.value,
                    DpcReviewReason.ROW_COUNT_MISMATCH.value,
                    DpcReviewReason.OUTPUT_INTEGRITY.value,
                }
                for row in findings
            ):
                raise InvalidStateTransitionError(
                    "This execution has unresolved blocking findings and cannot be released."
                )
            now = max(utc_now(), current.updated_at)
            updated = replace(
                current,
                state=expected_state,
                updated_at=now,
                version=current.version + 1,
            )
            result = connection.execute(
                """UPDATE dpc_executions SET state = ?, updated_at = ?, version = ?
                   WHERE org_id = ? AND execution_id = ? AND version = ?""",
                (
                    updated.state.value,
                    _utc_text(updated.updated_at),
                    updated.version,
                    decision.org_id,
                    decision.execution_id,
                    expected_version,
                ),
            )
            if result.rowcount != 1:
                raise OptimisticConcurrencyError("DPC execution version changed during review.")
            connection.execute(
                """INSERT INTO dpc_review_decisions (
                    decision_id, org_id, execution_id, actor_ref, decision, reason,
                    exception_refs_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    decision.decision_id,
                    decision.org_id,
                    decision.execution_id,
                    decision.actor_ref,
                    decision.decision.value,
                    decision.reason.value,
                    json.dumps(sorted(decision.exception_refs), separators=(",", ":")),
                    _utc_text(decision.created_at),
                ),
            )
            self._append_event(
                connection,
                org_id=decision.org_id,
                actor_ref=decision.actor_ref,
                event_type="DPC_REVIEW_DECIDED",
                entity_type="dpc_execution",
                entity_ref=decision.execution_id,
                correlation_id=correlation_id,
                from_state=current.state.value,
                to_state=expected_state.value,
                outcome=(
                    "SUCCEEDED"
                    if decision.decision is DpcReviewDecisionType.APPROVE_FOR_DELIVERY
                    else "REJECTED"
                ),
            )
            return updated

    def record_dpc_delivery_failure(
        self,
        org_id: str,
        execution_id: str,
        *,
        actor_ref: str,
        correlation_id: str,
    ) -> bool:
        _check_actor(actor_ref, correlation_id)
        with self.transaction() as connection:
            current = self._dpc_execution_from_row(
                self._load_dpc_execution_row(connection, org_id, execution_id)
            )
            if current.state is not DpcExecutionState.DELIVERY_PENDING:
                return False
            self._append_event(
                connection,
                org_id=org_id,
                actor_ref=actor_ref,
                event_type="DPC_DELIVERY_ATTEMPT_FAILED",
                entity_type="dpc_execution",
                entity_ref=execution_id,
                correlation_id=correlation_id,
                from_state=current.state.value,
                to_state=current.state.value,
                outcome="REJECTED",
            )
            return True

    def recover_interrupted_dpc_executions(
        self,
        org_id: str,
        *,
        actor_ref: str,
        correlation_id: str,
    ) -> tuple[DpcExecution, ...]:
        """Fail PROCESSING rows after the owning execution process has stopped."""
        _check_actor(actor_ref, correlation_id)
        recovered: list[DpcExecution] = []
        with self.transaction() as connection:
            rows = connection.execute(
                """SELECT * FROM dpc_executions
                   WHERE org_id = ? AND state = 'PROCESSING'
                   ORDER BY created_at, execution_id""",
                (org_id,),
            ).fetchall()
            for row in rows:
                current = self._dpc_execution_from_row(row)
                updated_at = max(utc_now(), current.updated_at)
                updated = replace(
                    current,
                    state=DpcExecutionState.FAILED,
                    failure_code="INTERRUPTED_OPERATION",
                    updated_at=updated_at,
                    version=current.version + 1,
                )
                result = connection.execute(
                    """UPDATE dpc_executions
                       SET state = ?, failure_code = ?, updated_at = ?, version = ?
                       WHERE org_id = ? AND execution_id = ? AND version = ?
                         AND state = 'PROCESSING'""",
                    (
                        updated.state.value,
                        updated.failure_code,
                        _utc_text(updated.updated_at),
                        updated.version,
                        org_id,
                        updated.execution_id,
                        current.version,
                    ),
                )
                if result.rowcount != 1:
                    raise OptimisticConcurrencyError(
                        "DPC execution changed during interrupted-run recovery."
                    )
                self._append_event(
                    connection,
                    org_id=org_id,
                    actor_ref=actor_ref,
                    event_type="DPC_EXECUTION_RECOVERED",
                    entity_type="dpc_execution",
                    entity_ref=updated.execution_id,
                    correlation_id=correlation_id,
                    from_state=current.state.value,
                    to_state=updated.state.value,
                    outcome="REJECTED",
                )
                recovered.append(updated)
        return tuple(recovered)

    def record_approval(
        self, approval: CustomerApproval, *, correlation_id: str
    ) -> CustomerApproval:
        _check_actor(approval.actor_ref, correlation_id)
        with self.transaction() as connection:
            scope = connection.execute(
                """SELECT scope_sha256 FROM request_scope_versions
                   WHERE org_id = ? AND request_id = ? AND scope_version = ?""",
                (approval.org_id, approval.request_id, approval.scope_version),
            ).fetchone()
            if scope is None or scope["scope_sha256"] != approval.scope_sha256:
                raise RecordNotFoundError("Approved request scope is missing or has changed.")
            connection.execute(
                """INSERT INTO customer_approvals (
                    approval_id, org_id, request_id, scope_version, scope_sha256,
                    terms_version, terms_sha256, actor_ref, accepted, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    approval.approval_id,
                    approval.org_id,
                    approval.request_id,
                    approval.scope_version,
                    approval.scope_sha256,
                    approval.terms_version,
                    approval.terms_sha256,
                    approval.actor_ref,
                    int(approval.accepted),
                    _utc_text(approval.created_at),
                ),
            )
            self._append_event(
                connection,
                org_id=approval.org_id,
                actor_ref=approval.actor_ref,
                event_type="CUSTOMER_APPROVAL_RECORDED",
                entity_type="request",
                entity_ref=approval.request_id,
                correlation_id=correlation_id,
            )
        return approval

    def record_input_file(
        self, file_ref: InputFileReference, *, actor_ref: str, correlation_id: str
    ) -> InputFileReference:
        _check_actor(actor_ref, correlation_id)
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO input_file_references (
                    file_id, org_id, request_id, storage_ref, display_name, detected_format,
                    size_bytes, sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    file_ref.file_id,
                    file_ref.org_id,
                    file_ref.request_id,
                    file_ref.storage_ref,
                    file_ref.display_name,
                    file_ref.detected_format,
                    file_ref.size_bytes,
                    file_ref.sha256,
                    _utc_text(file_ref.created_at),
                ),
            )
            self._append_event(
                connection,
                org_id=file_ref.org_id,
                actor_ref=actor_ref,
                event_type="INPUT_REFERENCE_RECORDED",
                entity_type="request",
                entity_ref=file_ref.request_id,
                correlation_id=correlation_id,
            )
        return file_ref

    def list_input_file_references(
        self, org_id: str, request_id: str
    ) -> tuple[InputFileReference, ...]:
        with self.connection() as connection:
            self._load_request(connection, org_id, request_id)
            rows = connection.execute(
                """SELECT file_id, org_id, request_id, storage_ref, display_name,
                          detected_format, size_bytes, sha256, created_at
                   FROM input_file_references
                   WHERE org_id = ? AND request_id = ?
                   ORDER BY file_id""",
                (org_id, request_id),
            ).fetchall()
        return tuple(
            InputFileReference(
                file_id=str(row["file_id"]),
                org_id=str(row["org_id"]),
                request_id=str(row["request_id"]),
                storage_ref=str(row["storage_ref"]),
                display_name=str(row["display_name"]),
                detected_format=str(row["detected_format"]),
                size_bytes=int(row["size_bytes"]),
                sha256=str(row["sha256"]),
                created_at=_read_datetime(str(row["created_at"])),
            )
            for row in rows
        )

    def create_quarantine_upload(
        self,
        upload: QuarantineUpload,
        *,
        actor_ref: str,
        correlation_id: str,
    ) -> QuarantineUpload:
        _check_actor(actor_ref, correlation_id)
        if (
            upload.status is not QuarantineUploadStatus.RECEIVING
            or upload.version != 0
            or upload.size_bytes != 0
            or upload.sha256 is not None
        ):
            raise ValueError("New quarantine uploads must begin RECEIVING at version zero.")
        with self.transaction() as connection:
            request = connection.execute(
                """SELECT 1 FROM organisations AS o
                   JOIN service_requests AS r ON r.org_id = o.org_id
                   WHERE o.org_id = ? AND r.request_id = ? AND o.status = 'ACTIVE'
                     AND r.status IN (
                         'SUBMITTED', 'TRIAGE', 'NEEDS_INFORMATION', 'QUOTED',
                         'ACCEPTED', 'INTAKE_PENDING'
                     )""",
                (upload.org_id, upload.request_id),
            ).fetchone()
            if request is None:
                raise RecordNotFoundError("Request was not found in this organisation.")
            connection.execute(
                """INSERT INTO quarantine_uploads (
                    upload_id, org_id, request_id, storage_ref, declared_extension,
                    detected_format, status, size_bytes, sha256, failure_code, scanner_name,
                    scanner_version, signature_version, scanned_sha256, scanned_size_bytes,
                    created_at, updated_at, expires_at, retention_policy_version, version
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, 0, NULL, NULL, NULL, NULL, NULL,
                          NULL, NULL, ?, ?, ?, ?, 0)""",
                (
                    upload.upload_id,
                    upload.org_id,
                    upload.request_id,
                    upload.storage_ref,
                    upload.declared_extension,
                    upload.status.value,
                    _utc_text(upload.created_at),
                    _utc_text(upload.updated_at),
                    _utc_text(upload.expires_at),
                    upload.retention_policy_version,
                ),
            )
            self._append_event(
                connection,
                org_id=upload.org_id,
                actor_ref=actor_ref,
                event_type="QUARANTINE_UPLOAD_TRANSITIONED",
                entity_type="quarantine_upload",
                entity_ref=upload.upload_id,
                correlation_id=correlation_id,
                to_state=upload.status.value,
            )
        return upload

    def get_quarantine_upload(self, org_id: str, upload_id: str) -> QuarantineUpload:
        with self.connection() as connection:
            return self._load_quarantine_upload(connection, org_id, upload_id)

    def complete_quarantine_upload(
        self,
        org_id: str,
        upload_id: str,
        *,
        expected_version: int,
        size_bytes: int,
        sha256: str,
        detected_format: str,
        actor_ref: str,
        correlation_id: str,
    ) -> QuarantineUpload:
        _check_actor(actor_ref, correlation_id)
        if (
            not isinstance(expected_version, int)
            or isinstance(expected_version, bool)
            or expected_version < 0
        ):
            raise ValueError("expected_version must be a non-negative integer.")
        if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 1:
            raise ValueError("Completed quarantine uploads must contain bytes.")
        with self.transaction() as connection:
            current = self._load_quarantine_upload(connection, org_id, upload_id)
            if current.version != expected_version:
                raise OptimisticConcurrencyError(
                    "Quarantine upload version changed; reload before retrying."
                )
            if current.status is not QuarantineUploadStatus.RECEIVING:
                raise InvalidStateTransitionError(
                    "Only a RECEIVING upload can complete quarantine validation."
                )
            duplicate = connection.execute(
                """SELECT upload_id FROM quarantine_uploads
                   WHERE org_id = ? AND request_id = ? AND sha256 = ? AND upload_id != ?""",
                (org_id, current.request_id, sha256, upload_id),
            ).fetchone()
            duplicate_found = duplicate is not None
            target = (
                QuarantineUploadStatus.REJECTED
                if duplicate_found
                else QuarantineUploadStatus.SCAN_PENDING
            )
            now = utc_now()
            updated = replace(
                current,
                status=target,
                updated_at=now,
                version=current.version + 1,
                size_bytes=size_bytes,
                sha256=None if duplicate_found else sha256,
                detected_format=detected_format,
                failure_code="DUPLICATE_CONTENT" if duplicate_found else None,
            )
            self._save_quarantine_transition(
                connection,
                current,
                updated,
                actor_ref=actor_ref,
                correlation_id=correlation_id,
            )
            return updated

    def fail_quarantine_validation(
        self,
        org_id: str,
        upload_id: str,
        *,
        expected_version: int,
        failure_code: str,
        size_bytes: int = 0,
        sha256: str | None = None,
        actor_ref: str,
        correlation_id: str,
    ) -> QuarantineUpload:
        _check_actor(actor_ref, correlation_id)
        if (
            not isinstance(expected_version, int)
            or isinstance(expected_version, bool)
            or expected_version < 0
        ):
            raise ValueError("expected_version must be a non-negative integer.")
        with self.transaction() as connection:
            current = self._load_quarantine_upload(connection, org_id, upload_id)
            if current.version != expected_version:
                raise OptimisticConcurrencyError(
                    "Quarantine upload version changed; reload before retrying."
                )
            if sha256 is not None:
                duplicate = connection.execute(
                    """SELECT 1 FROM quarantine_uploads
                       WHERE org_id = ? AND request_id = ? AND sha256 = ? AND upload_id != ?""",
                    (org_id, current.request_id, sha256, upload_id),
                ).fetchone()
                if duplicate is not None:
                    sha256 = None
                    failure_code = "DUPLICATE_CONTENT"
            now = utc_now()
            updated = replace(
                current,
                status=QuarantineUploadStatus.VALIDATION_FAILED,
                updated_at=now,
                version=current.version + 1,
                size_bytes=size_bytes,
                sha256=sha256,
                failure_code=failure_code,
            )
            self._save_quarantine_transition(
                connection,
                current,
                updated,
                actor_ref=actor_ref,
                correlation_id=correlation_id,
            )
            return updated

    def mark_quarantine_recovery_required(
        self,
        org_id: str,
        upload_id: str,
        *,
        expected_version: int,
        failure_code: str,
        actor_ref: str,
        correlation_id: str,
    ) -> QuarantineUpload:
        _check_actor(actor_ref, correlation_id)
        if (
            not isinstance(expected_version, int)
            or isinstance(expected_version, bool)
            or expected_version < 0
        ):
            raise ValueError("expected_version must be a non-negative integer.")
        with self.transaction() as connection:
            current = self._load_quarantine_upload(connection, org_id, upload_id)
            if current.version != expected_version:
                raise OptimisticConcurrencyError(
                    "Quarantine upload version changed; reload before retrying."
                )
            updated = replace(
                current,
                status=QuarantineUploadStatus.RECOVERY_REQUIRED,
                updated_at=utc_now(),
                version=current.version + 1,
                failure_code=failure_code,
            )
            self._save_quarantine_transition(
                connection,
                current,
                updated,
                actor_ref=actor_ref,
                correlation_id=correlation_id,
            )
            return updated

    def start_quarantine_scan(
        self,
        org_id: str,
        upload_id: str,
        *,
        expected_version: int,
        actor_ref: str,
        correlation_id: str,
    ) -> QuarantineUpload:
        _check_actor(actor_ref, correlation_id)
        if (
            not isinstance(expected_version, int)
            or isinstance(expected_version, bool)
            or expected_version < 0
        ):
            raise ValueError("expected_version must be a non-negative integer.")
        with self.transaction() as connection:
            current = self._load_quarantine_upload(connection, org_id, upload_id)
            if current.version != expected_version:
                raise OptimisticConcurrencyError(
                    "Quarantine upload version changed; reload before retrying."
                )
            if current.status not in {
                QuarantineUploadStatus.SCAN_PENDING,
                QuarantineUploadStatus.SCAN_FAILED,
            }:
                raise InvalidStateTransitionError("Quarantine upload is not eligible for scanning.")
            updated = replace(
                current,
                status=QuarantineUploadStatus.SCANNING,
                updated_at=utc_now(),
                version=current.version + 1,
                failure_code=None,
                scanner_name=None,
                scanner_version=None,
                signature_version=None,
                scanned_sha256=None,
                scanned_size_bytes=None,
            )
            self._save_quarantine_transition(
                connection,
                current,
                updated,
                actor_ref=actor_ref,
                correlation_id=correlation_id,
            )
            return updated

    def finish_quarantine_scan(
        self,
        org_id: str,
        upload_id: str,
        *,
        expected_version: int,
        target: QuarantineUploadStatus,
        failure_code: str | None = None,
        scanner_name: str | None = None,
        scanner_version: str | None = None,
        signature_version: str | None = None,
        scanned_sha256: str | None = None,
        scanned_size_bytes: int | None = None,
        actor_ref: str,
        correlation_id: str,
    ) -> QuarantineUpload:
        _check_actor(actor_ref, correlation_id)
        if target not in {
            QuarantineUploadStatus.SCAN_CLEAN,
            QuarantineUploadStatus.SCAN_FAILED,
            QuarantineUploadStatus.REJECTED,
            QuarantineUploadStatus.RECOVERY_REQUIRED,
        }:
            raise ValueError("target is not a valid scanner result state.")
        if (
            not isinstance(expected_version, int)
            or isinstance(expected_version, bool)
            or expected_version < 0
        ):
            raise ValueError("expected_version must be a non-negative integer.")
        with self.transaction() as connection:
            current = self._load_quarantine_upload(connection, org_id, upload_id)
            if current.version != expected_version:
                raise OptimisticConcurrencyError(
                    "Quarantine upload version changed; reload before retrying."
                )
            updated = replace(
                current,
                status=target,
                updated_at=utc_now(),
                version=current.version + 1,
                failure_code=failure_code,
                scanner_name=scanner_name,
                scanner_version=scanner_version,
                signature_version=signature_version,
                scanned_sha256=scanned_sha256,
                scanned_size_bytes=scanned_size_bytes,
            )
            self._save_quarantine_transition(
                connection,
                current,
                updated,
                actor_ref=actor_ref,
                correlation_id=correlation_id,
            )
            return updated

    def recover_interrupted_quarantine_uploads(
        self,
        org_id: str,
        *,
        actor_ref: str,
        correlation_id: str,
    ) -> tuple[QuarantineUpload, ...]:
        _check_actor(actor_ref, correlation_id)
        recovered: list[QuarantineUpload] = []
        with self.transaction() as connection:
            rows = connection.execute(
                """SELECT * FROM quarantine_uploads
                   WHERE org_id = ? AND status IN ('RECEIVING', 'SCANNING')
                   ORDER BY created_at, upload_id""",
                (org_id,),
            ).fetchall()
            for row in rows:
                current = self._quarantine_upload_from_row(row)
                updated = replace(
                    current,
                    status=QuarantineUploadStatus.RECOVERY_REQUIRED,
                    updated_at=utc_now(),
                    version=current.version + 1,
                    failure_code="INTERRUPTED_OPERATION",
                )
                recovered.append(
                    self._save_quarantine_transition(
                        connection,
                        current,
                        updated,
                        actor_ref=actor_ref,
                        correlation_id=correlation_id,
                    )
                )
        return tuple(recovered)

    def record_processing_job_reference(
        self, job: ProcessingJobReference, *, actor_ref: str, correlation_id: str
    ) -> ProcessingJobReference:
        _check_actor(actor_ref, correlation_id)
        with self.transaction() as connection:
            binding = connection.execute(
                """SELECT o.tenant_id, s.configuration_version
                   FROM organisations AS o
                   JOIN request_scope_versions AS s ON s.org_id = o.org_id
                   WHERE o.org_id = ? AND s.request_id = ? AND s.scope_version = ?""",
                (job.org_id, job.request_id, job.scope_version),
            ).fetchone()
            if (
                binding is None
                or binding["tenant_id"] != job.engine_tenant_id
                or binding["configuration_version"] != job.configuration_version
            ):
                raise RecordNotFoundError(
                    "Engine job reference does not match this organisation and scope."
                )
            connection.execute(
                """INSERT INTO processing_job_references (
                    job_ref, org_id, request_id, scope_version, configuration_version,
                    engine_tenant_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    job.job_ref,
                    job.org_id,
                    job.request_id,
                    job.scope_version,
                    job.configuration_version,
                    job.engine_tenant_id,
                    _utc_text(job.created_at),
                ),
            )
            self._append_event(
                connection,
                org_id=job.org_id,
                actor_ref=actor_ref,
                event_type="ENGINE_JOB_REFERENCE_RECORDED",
                entity_type="request",
                entity_ref=job.request_id,
                correlation_id=correlation_id,
            )
        return job

    def create_recovery_intent(
        self, intent: RecoveryIntent, *, actor_ref: str, correlation_id: str
    ) -> RecoveryIntent:
        _check_actor(actor_ref, correlation_id)
        if intent.operation not in _RECOVERY_OPERATIONS:
            raise ValueError("Unsupported recovery-intent operation.")
        if intent.state is not RecoveryIntentState.PREPARED or intent.version != 0:
            raise ValueError("New recovery intents must start in PREPARED at version zero.")
        with self.transaction() as connection:
            prior = connection.execute(
                """SELECT * FROM recovery_intents
                   WHERE org_id = ? AND operation = ? AND idempotency_key_hash = ?""",
                (intent.org_id, intent.operation, intent.idempotency_key_hash),
            ).fetchone()
            if prior is not None:
                existing = self._recovery_from_row(prior)
                if (
                    existing.aggregate_ref != intent.aggregate_ref
                    or existing.expected_sha256 != intent.expected_sha256
                    or existing.source_ref != intent.source_ref
                    or existing.destination_ref != intent.destination_ref
                ):
                    raise IdempotencyConflictError(
                        "Recovery intent key was reused for different work."
                    )
                return existing
            connection.execute(
                """INSERT INTO recovery_intents (
                    intent_id, org_id, operation, aggregate_ref, idempotency_key_hash,
                    expected_sha256, source_ref, destination_ref, state, created_at,
                    updated_at, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    intent.intent_id,
                    intent.org_id,
                    intent.operation,
                    intent.aggregate_ref,
                    intent.idempotency_key_hash,
                    intent.expected_sha256,
                    intent.source_ref,
                    intent.destination_ref,
                    intent.state.value,
                    _utc_text(intent.created_at),
                    _utc_text(intent.updated_at),
                    intent.version,
                ),
            )
            self._append_event(
                connection,
                org_id=intent.org_id,
                actor_ref=actor_ref,
                event_type="RECOVERY_INTENT_CREATED",
                entity_type="recovery_intent",
                entity_ref=intent.intent_id,
                correlation_id=correlation_id,
            )
        return intent

    def get_recovery_intent(self, org_id: str, intent_id: str) -> RecoveryIntent:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM recovery_intents WHERE org_id = ? AND intent_id = ?",
                (org_id, intent_id),
            ).fetchone()
        if row is None:
            raise RecordNotFoundError("Recovery intent was not found in this organisation.")
        return self._recovery_from_row(row)

    def pending_recovery_intents(self, org_id: str) -> tuple[RecoveryIntent, ...]:
        with self.connection() as connection:
            rows = connection.execute(
                """SELECT * FROM recovery_intents WHERE org_id = ?
                   AND state != 'COMPLETED' ORDER BY created_at, intent_id""",
                (org_id,),
            ).fetchall()
        return tuple(self._recovery_from_row(row) for row in rows)

    def transition_recovery_intent(
        self,
        org_id: str,
        intent_id: str,
        target: RecoveryIntentState,
        *,
        expected_version: int,
        observed_sha256: str | None,
        actor_ref: str,
        correlation_id: str,
    ) -> RecoveryIntent:
        _check_actor(actor_ref, correlation_id)
        if not isinstance(target, RecoveryIntentState):
            raise ValueError("target must be a RecoveryIntentState.")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM recovery_intents WHERE org_id = ? AND intent_id = ?",
                (org_id, intent_id),
            ).fetchone()
            if row is None:
                raise RecordNotFoundError("Recovery intent was not found in this organisation.")
            current = self._recovery_from_row(row)
            if current.version != expected_version:
                raise OptimisticConcurrencyError(
                    "Recovery intent version changed; reload before retrying."
                )
            if target not in _RECOVERY_TRANSITIONS[current.state]:
                raise InvalidStateTransitionError(
                    f"Recovery transition {current.state.value} -> {target.value} is not allowed."
                )
            if target in {
                RecoveryIntentState.FILESYSTEM_APPLIED,
                RecoveryIntentState.COMPLETED,
            } and (not current.expected_sha256 or observed_sha256 != current.expected_sha256):
                raise PersistenceError("Recovery cannot advance without matching content evidence.")
            updated_at = utc_now()
            version = current.version + 1
            result = connection.execute(
                """UPDATE recovery_intents SET state = ?, updated_at = ?, version = ?
                   WHERE org_id = ? AND intent_id = ? AND version = ?""",
                (target.value, _utc_text(updated_at), version, org_id, intent_id, expected_version),
            )
            if result.rowcount != 1:
                raise OptimisticConcurrencyError(
                    "Recovery intent version changed during transition."
                )
            self._append_event(
                connection,
                org_id=org_id,
                actor_ref=actor_ref,
                event_type="RECOVERY_INTENT_TRANSITIONED",
                entity_type="recovery_intent",
                entity_ref=intent_id,
                correlation_id=correlation_id,
                from_state=current.state.value,
                to_state=target.value,
            )
            return RecoveryIntent(
                intent_id=current.intent_id,
                org_id=current.org_id,
                operation=current.operation,
                aggregate_ref=current.aggregate_ref,
                idempotency_key_hash=current.idempotency_key_hash,
                expected_sha256=current.expected_sha256,
                source_ref=current.source_ref,
                destination_ref=current.destination_ref,
                state=target,
                created_at=current.created_at,
                updated_at=updated_at,
                version=version,
            )

    def list_audit_events(self, org_id: str, *, limit: int = 100) -> tuple[sqlite3.Row, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000.")
        with self.connection() as connection:
            return tuple(
                connection.execute(
                    """SELECT audit_id, org_id, actor_ref, event_type, entity_type, entity_ref,
                              correlation_id, from_state, to_state, outcome, created_at
                       FROM audit_events WHERE org_id = ? ORDER BY created_at, audit_id LIMIT ?""",
                    (org_id, limit),
                ).fetchall()
            )

    def outbox_pending(self, *, limit: int = 100) -> tuple[sqlite3.Row, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000.")
        with self.connection() as connection:
            return tuple(
                connection.execute(
                    """SELECT e.event_id, e.org_id, e.aggregate_type, e.aggregate_ref,
                              e.event_type, e.correlation_id, e.from_state, e.to_state, e.created_at
                       FROM outbox_events AS e JOIN outbox_delivery AS d USING (event_id)
                       WHERE d.state = 'PENDING' ORDER BY e.created_at, e.event_id LIMIT ?""",
                    (limit,),
                ).fetchall()
            )

    def _append_event(
        self,
        connection: sqlite3.Connection,
        *,
        org_id: str,
        actor_ref: str,
        event_type: str,
        entity_type: str,
        entity_ref: str,
        correlation_id: str,
        from_state: str | None = None,
        to_state: str | None = None,
        outcome: str = "SUCCEEDED",
    ) -> None:
        created_at = _utc_text(utc_now())
        self._append_audit_only(
            connection,
            org_id=org_id,
            actor_ref=actor_ref,
            event_type=event_type,
            entity_type=entity_type,
            entity_ref=entity_ref,
            correlation_id=correlation_id,
            from_state=from_state,
            to_state=to_state,
            outcome=outcome,
        )
        event_id = new_id("evt")
        connection.execute(
            """INSERT INTO outbox_events (
                event_id, org_id, aggregate_type, aggregate_ref, event_type,
                correlation_id, from_state, to_state, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event_id,
                org_id,
                entity_type,
                entity_ref,
                event_type,
                correlation_id,
                from_state,
                to_state,
                created_at,
            ),
        )
        connection.execute(
            "INSERT INTO outbox_delivery "
            "(event_id, state, attempts, updated_at) VALUES (?, 'PENDING', 0, ?)",
            (event_id, created_at),
        )

    @staticmethod
    def _append_audit_only(
        connection: sqlite3.Connection,
        *,
        org_id: str | None,
        actor_ref: str,
        event_type: str,
        entity_type: str,
        entity_ref: str,
        correlation_id: str,
        from_state: str | None = None,
        to_state: str | None = None,
        outcome: str = "SUCCEEDED",
    ) -> None:
        connection.execute(
            """INSERT INTO audit_events (
                audit_id, org_id, actor_ref, event_type, entity_type, entity_ref,
                correlation_id, from_state, to_state, outcome, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                new_id("aud"),
                org_id,
                actor_ref,
                event_type,
                entity_type,
                entity_ref,
                correlation_id,
                from_state,
                to_state,
                outcome,
                _utc_text(utc_now()),
            ),
        )

    @staticmethod
    def _load_dpc_execution_row(
        connection: sqlite3.Connection, org_id: str, execution_id: str
    ) -> sqlite3.Row:
        row = connection.execute(
            """SELECT * FROM dpc_executions
               WHERE org_id = ? AND execution_id = ?""",
            (org_id, execution_id),
        ).fetchone()
        if row is None:
            raise RecordNotFoundError("DPC execution was not found in this organisation.")
        if not isinstance(row, sqlite3.Row):
            raise PersistenceError("DPC execution query returned an invalid database row.")
        return row

    @staticmethod
    def _dpc_execution_from_row(row: sqlite3.Row) -> DpcExecution:
        return DpcExecution(
            execution_id=str(row["execution_id"]),
            org_id=str(row["org_id"]),
            request_id=str(row["request_id"]),
            actor_ref=str(row["actor_ref"]),
            offer_version=str(row["offer_version"]),
            configuration_fingerprint=str(row["configuration_fingerprint"]),
            input_manifest_sha256=str(row["input_manifest_sha256"]),
            idempotency_key_hash=str(row["idempotency_key_hash"]),
            request_sha256=str(row["request_sha256"]),
            engine_job_id=str(row["engine_job_id"]),
            engine_execution_id=str(row["engine_execution_id"]),
            output_manifest_key=(
                str(row["output_manifest_key"]) if row["output_manifest_key"] is not None else None
            ),
            retry_of_execution_id=(
                str(row["retry_of_execution_id"])
                if row["retry_of_execution_id"] is not None
                else None
            ),
            state=DpcExecutionState(str(row["state"])),
            input_file_count=(
                int(row["input_file_count"]) if row["input_file_count"] is not None else None
            ),
            input_bytes=int(row["input_bytes"]) if row["input_bytes"] is not None else None,
            input_record_count=(
                int(row["input_record_count"]) if row["input_record_count"] is not None else None
            ),
            output_record_count=(
                int(row["output_record_count"]) if row["output_record_count"] is not None else None
            ),
            exception_count=(
                int(row["exception_count"]) if row["exception_count"] is not None else None
            ),
            qa_status=DpcQaStatus(str(row["qa_status"])) if row["qa_status"] is not None else None,
            failure_code=str(row["failure_code"]) if row["failure_code"] is not None else None,
            delivery_id=str(row["delivery_id"]) if row["delivery_id"] is not None else None,
            created_at=_read_datetime(str(row["created_at"])),
            updated_at=_read_datetime(str(row["updated_at"])),
            version=int(row["version"]),
        )

    def create_retention_policy(
        self,
        policy: RetentionPolicy,
        *,
        actor_ref: str,
        correlation_id: str,
        idempotency_key: str,
    ) -> RetentionPolicy:
        _check_actor(actor_ref, correlation_id)
        if len(idempotency_key) < 16 or len(idempotency_key) > 255 or "\x00" in idempotency_key:
            raise ValueError("Retention policy idempotency keys must contain 16 to 255 characters.")
        key_hash = _sha256_text(idempotency_key)
        if policy.idempotency_key_hash != key_hash:
            raise ValueError("Retention policy idempotency hash does not match its key.")
        body = {
            "policy_id": policy.policy_id,
            "org_id": policy.org_id,
            "policy_version": policy.policy_version,
            "data_category": policy.data_category.value,
            "retention_days": policy.retention_days,
            "start_event": policy.start_event.value if policy.start_event else None,
            "status": policy.status.value,
            "effective_at": policy.effective_at.isoformat() if policy.effective_at else None,
            "supersedes_policy_id": policy.supersedes_policy_id,
        }
        body_hash = _sha256_text(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        )
        del body_hash
        with self.transaction() as connection:
            organisation = connection.execute(
                "SELECT 1 FROM organisations WHERE org_id = ? AND status = 'ACTIVE'",
                (policy.org_id,),
            ).fetchone()
            if organisation is None:
                raise RecordNotFoundError("Retention policy organisation was not found.")
            existing = connection.execute(
                """SELECT * FROM retention_policies
                   WHERE org_id = ? AND idempotency_key_hash = ?""",
                (policy.org_id, key_hash),
            ).fetchone()
            if existing is not None:
                loaded = self._retention_policy_from_row(existing)
                if (
                    loaded.data_category != policy.data_category
                    or loaded.retention_days != policy.retention_days
                    or loaded.start_event != policy.start_event
                    or loaded.status != policy.status
                    or loaded.supersedes_policy_id != policy.supersedes_policy_id
                ):
                    raise IdempotencyConflictError(
                        "Retention policy idempotency key was reused with different content."
                    )
                return loaded
            connection.execute(
                """INSERT INTO retention_policies (
                    policy_id, org_id, policy_version, data_category, retention_days,
                    start_event, status, effective_at, idempotency_key_hash,
                    supersedes_policy_id, audit_ref, created_at, updated_at, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (
                    policy.policy_id,
                    policy.org_id,
                    policy.policy_version,
                    policy.data_category.value,
                    policy.retention_days,
                    policy.start_event.value if policy.start_event else None,
                    policy.status.value,
                    _utc_text(policy.effective_at) if policy.effective_at else None,
                    key_hash,
                    policy.supersedes_policy_id,
                    policy.audit_ref,
                    _utc_text(policy.created_at),
                    _utc_text(policy.updated_at),
                ),
            )
            self._append_event(
                connection,
                org_id=policy.org_id,
                actor_ref=actor_ref,
                event_type="RETENTION_POLICY_CREATED",
                entity_type="retention_policy",
                entity_ref=policy.policy_id,
                correlation_id=correlation_id,
                from_state=None,
                to_state=policy.status.value,
            )
        return policy

    def get_retention_policy(self, org_id: str, policy_id: str) -> RetentionPolicy:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM retention_policies WHERE org_id = ? AND policy_id = ?",
                (org_id, policy_id),
            ).fetchone()
        if row is None:
            raise RecordNotFoundError("Retention policy was not found in this organisation.")
        return self._retention_policy_from_row(row)

    def activate_retention_policy(
        self,
        org_id: str,
        policy_id: str,
        *,
        effective_at: datetime,
        expected_version: int,
        actor_ref: str,
        correlation_id: str,
    ) -> RetentionPolicy:
        _check_actor(actor_ref, correlation_id)
        _validate = RetentionPolicyStatus
        del _validate
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM retention_policies WHERE org_id = ? AND policy_id = ?",
                (org_id, policy_id),
            ).fetchone()
            if row is None:
                raise RecordNotFoundError("Retention policy was not found in this organisation.")
            current = self._retention_policy_from_row(row)
            if current.version != expected_version:
                raise OptimisticConcurrencyError(
                    "Retention policy version changed; reload before activation."
                )
            if current.status is not RetentionPolicyStatus.DRAFT:
                raise InvalidStateTransitionError("Only DRAFT retention policies can be activated.")
            active = connection.execute(
                """SELECT policy_id FROM retention_policies
                   WHERE org_id = ? AND data_category = ? AND status = 'ACTIVE'""",
                (org_id, current.data_category.value),
            ).fetchone()
            effective_text = _utc_text(effective_at)
            now = utc_now()
            supersedes = (
                str(active["policy_id"]) if active is not None else current.supersedes_policy_id
            )
            if active is not None:
                active_row = connection.execute(
                    "SELECT * FROM retention_policies WHERE org_id = ? AND policy_id = ?",
                    (org_id, str(active["policy_id"])),
                ).fetchone()
                if active_row is None:
                    raise RecordNotFoundError("Active retention policy was not found.")
                active_policy = self._retention_policy_from_row(active_row)
                connection.execute(
                    """UPDATE retention_policies
                       SET status = 'SUPERSEDED', updated_at = ?, version = ?
                       WHERE org_id = ? AND policy_id = ? AND version = ?""",
                    (
                        _utc_text(now),
                        active_policy.version + 1,
                        org_id,
                        active_policy.policy_id,
                        active_policy.version,
                    ),
                )
                self._append_event(
                    connection,
                    org_id=org_id,
                    actor_ref=actor_ref,
                    event_type="RETENTION_POLICY_SUPERSEDED",
                    entity_type="retention_policy",
                    entity_ref=active_policy.policy_id,
                    correlation_id=correlation_id,
                    from_state="ACTIVE",
                    to_state="SUPERSEDED",
                )
            result = connection.execute(
                """UPDATE retention_policies
                   SET status = 'ACTIVE', effective_at = ?, supersedes_policy_id = ?,
                       updated_at = ?, version = ?
                   WHERE org_id = ? AND policy_id = ? AND version = ?""",
                (
                    effective_text,
                    supersedes,
                    _utc_text(now),
                    current.version + 1,
                    org_id,
                    policy_id,
                    current.version,
                ),
            )
            if result.rowcount != 1:
                raise OptimisticConcurrencyError("Retention policy changed during activation.")
            self._append_event(
                connection,
                org_id=org_id,
                actor_ref=actor_ref,
                event_type="RETENTION_POLICY_ACTIVATED",
                entity_type="retention_policy",
                entity_ref=policy_id,
                correlation_id=correlation_id,
                from_state="DRAFT",
                to_state="ACTIVE",
            )
            updated = replace(
                current,
                status=RetentionPolicyStatus.ACTIVE,
                effective_at=effective_at,
                supersedes_policy_id=supersedes,
                audit_ref=correlation_id,
                updated_at=now,
                version=current.version + 1,
            )
        return updated

    def retire_retention_policy(
        self,
        org_id: str,
        policy_id: str,
        *,
        expected_version: int,
        actor_ref: str,
        correlation_id: str,
    ) -> RetentionPolicy:
        _check_actor(actor_ref, correlation_id)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM retention_policies WHERE org_id = ? AND policy_id = ?",
                (org_id, policy_id),
            ).fetchone()
            if row is None:
                raise RecordNotFoundError("Retention policy was not found in this organisation.")
            current = self._retention_policy_from_row(row)
            if current.version != expected_version:
                raise OptimisticConcurrencyError("Retention policy version changed.")
            if RetentionPolicyStatus.RETIRED not in _RETENTION_POLICY_TRANSITIONS[current.status]:
                raise InvalidStateTransitionError(
                    f"Retention policy cannot move {current.status.value} -> RETIRED."
                )
            now = utc_now()
            connection.execute(
                """UPDATE retention_policies SET status = 'RETIRED', updated_at = ?, version = ?
                   WHERE org_id = ? AND policy_id = ? AND version = ?""",
                (_utc_text(now), current.version + 1, org_id, policy_id, current.version),
            )
            self._append_event(
                connection,
                org_id=org_id,
                actor_ref=actor_ref,
                event_type="RETENTION_POLICY_RETIRED",
                entity_type="retention_policy",
                entity_ref=policy_id,
                correlation_id=correlation_id,
                from_state=current.status.value,
                to_state="RETIRED",
            )
            return replace(
                current,
                status=RetentionPolicyStatus.RETIRED,
                updated_at=now,
                version=current.version + 1,
            )

    def create_deletion_tombstone(
        self,
        tombstone: DeletionTombstone,
        *,
        actor_ref: str,
        correlation_id: str,
        idempotency_key: str,
    ) -> DeletionTombstone:
        _check_actor(actor_ref, correlation_id)
        if len(idempotency_key) < 16 or len(idempotency_key) > 255 or "\x00" in idempotency_key:
            raise ValueError("Tombstone idempotency keys must contain 16 to 255 characters.")
        key_hash = _sha256_text(idempotency_key)
        if tombstone.idempotency_key_hash != key_hash:
            raise ValueError("Tombstone idempotency hash does not match its key.")
        with self.transaction() as connection:
            organisation = connection.execute(
                "SELECT 1 FROM organisations WHERE org_id = ? AND status = 'ACTIVE'",
                (tombstone.org_id,),
            ).fetchone()
            if organisation is None:
                raise RecordNotFoundError("Tombstone organisation was not found.")
            if not self._target_ref_exists(
                connection,
                tombstone.org_id,
                tombstone.target_ref,
                tombstone.data_category,
            ):
                raise RecordNotFoundError(
                    "Deletion tombstone target was not found in this organisation."
                )
            existing = connection.execute(
                """SELECT * FROM deletion_tombstones
                   WHERE org_id = ? AND idempotency_key_hash = ?""",
                (tombstone.org_id, key_hash),
            ).fetchone()
            if existing is not None:
                loaded = self._deletion_tombstone_from_row(existing)
                if (
                    loaded.target_ref != tombstone.target_ref
                    or loaded.data_category != tombstone.data_category
                    or loaded.deletion_reason != tombstone.deletion_reason
                ):
                    raise IdempotencyConflictError(
                        "Tombstone idempotency key was reused for a different target."
                    )
                return loaded
            connection.execute(
                """INSERT INTO deletion_tombstones (
                    tombstone_id, org_id, target_ref, data_category, deletion_reason,
                    status, authorizing_actor_ref, correlation_id, idempotency_key_hash,
                    outstanding_backup_copies, backup_expiry_at, audit_ref,
                    created_at, updated_at, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (
                    tombstone.tombstone_id,
                    tombstone.org_id,
                    tombstone.target_ref,
                    tombstone.data_category.value,
                    tombstone.deletion_reason.value,
                    tombstone.status.value,
                    tombstone.authorizing_actor_ref,
                    tombstone.correlation_id,
                    key_hash,
                    tombstone.outstanding_backup_copies,
                    _utc_text(tombstone.backup_expiry_at) if tombstone.backup_expiry_at else None,
                    tombstone.audit_ref,
                    _utc_text(tombstone.created_at),
                    _utc_text(tombstone.updated_at),
                ),
            )
            self._append_event(
                connection,
                org_id=tombstone.org_id,
                actor_ref=actor_ref,
                event_type="DELETION_TOMBSTONE_CREATED",
                entity_type="deletion_tombstone",
                entity_ref=tombstone.tombstone_id,
                correlation_id=correlation_id,
                to_state=tombstone.status.value,
            )
        return tombstone

    def get_deletion_tombstone(self, org_id: str, tombstone_id: str) -> DeletionTombstone:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM deletion_tombstones WHERE org_id = ? AND tombstone_id = ?",
                (org_id, tombstone_id),
            ).fetchone()
        if row is None:
            raise RecordNotFoundError("Deletion tombstone was not found in this organisation.")
        return self._deletion_tombstone_from_row(row)

    def transition_deletion_tombstone(
        self,
        org_id: str,
        tombstone_id: str,
        target: DeletionTombstoneStatus,
        *,
        expected_version: int,
        actor_ref: str,
        correlation_id: str,
        outstanding_backup_copies: int | None = None,
        backup_expiry_at: datetime | None = None,
    ) -> DeletionTombstone:
        _check_actor(actor_ref, correlation_id)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM deletion_tombstones WHERE org_id = ? AND tombstone_id = ?",
                (org_id, tombstone_id),
            ).fetchone()
            if row is None:
                raise RecordNotFoundError("Deletion tombstone was not found in this organisation.")
            current = self._deletion_tombstone_from_row(row)
            if current.version != expected_version:
                raise OptimisticConcurrencyError("Deletion tombstone version changed.")
            if target not in _DELETION_TOMBSTONE_TRANSITIONS[current.status]:
                raise InvalidStateTransitionError(
                    f"Deletion tombstone transition {current.status.value} -> {target.value} "
                    "is not allowed."
                )
            if target is DeletionTombstoneStatus.DELETING:
                hold = connection.execute(
                    """SELECT target_refs_json FROM data_holds
                       WHERE org_id = ? AND status = 'ACTIVE' AND data_category = ?""",
                    (org_id, current.data_category.value),
                ).fetchall()
                for hold_row in hold:
                    try:
                        refs = json.loads(str(hold_row["target_refs_json"]))
                    except json.JSONDecodeError as exc:
                        raise PersistenceError("Hold target scope is corrupt.") from exc
                    if isinstance(refs, list) and current.target_ref in refs:
                        raise InvalidStateTransitionError(
                            "Deletion eligibility is blocked by an active hold."
                        )
            outstanding = (
                current.outstanding_backup_copies
                if outstanding_backup_copies is None
                else outstanding_backup_copies
            )
            expiry = backup_expiry_at if backup_expiry_at is not None else current.backup_expiry_at
            if target is DeletionTombstoneStatus.BACKUP_EXPIRY_PENDING and outstanding < 1:
                raise ValueError("Outstanding backup copies must be positive.")
            now = utc_now()
            updated = replace(
                current,
                status=target,
                outstanding_backup_copies=outstanding,
                backup_expiry_at=expiry,
                audit_ref=correlation_id,
                updated_at=now,
                version=current.version + 1,
            )
            result = connection.execute(
                """UPDATE deletion_tombstones
                   SET status = ?, outstanding_backup_copies = ?, backup_expiry_at = ?,
                       audit_ref = ?, updated_at = ?, version = ?
                   WHERE org_id = ? AND tombstone_id = ? AND version = ?""",
                (
                    target.value,
                    outstanding,
                    _utc_text(expiry) if expiry else None,
                    correlation_id,
                    _utc_text(now),
                    updated.version,
                    org_id,
                    tombstone_id,
                    current.version,
                ),
            )
            if result.rowcount != 1:
                raise OptimisticConcurrencyError("Deletion tombstone changed during transition.")
            self._append_event(
                connection,
                org_id=org_id,
                actor_ref=actor_ref,
                event_type="DELETION_TOMBSTONE_TRANSITIONED",
                entity_type="deletion_tombstone",
                entity_ref=tombstone_id,
                correlation_id=correlation_id,
                from_state=current.status.value,
                to_state=target.value,
            )
            return updated

    def create_data_hold(
        self,
        hold: DataHold,
        *,
        actor_ref: str,
        correlation_id: str,
        idempotency_key: str,
    ) -> DataHold:
        _check_actor(actor_ref, correlation_id)
        if len(idempotency_key) < 16 or len(idempotency_key) > 255 or "\x00" in idempotency_key:
            raise ValueError("Hold idempotency keys must contain 16 to 255 characters.")
        key_hash = _sha256_text(idempotency_key)
        if hold.idempotency_key_hash != key_hash:
            raise ValueError("Hold idempotency hash does not match its key.")
        target_refs_json = json.dumps(
            list(hold.target_refs), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        with self.transaction() as connection:
            organisation = connection.execute(
                "SELECT 1 FROM organisations WHERE org_id = ? AND status = 'ACTIVE'",
                (hold.org_id,),
            ).fetchone()
            if organisation is None:
                raise RecordNotFoundError("Hold organisation was not found.")
            for target_ref in hold.target_refs:
                if not self._target_ref_exists(
                    connection, hold.org_id, target_ref, hold.data_category
                ):
                    raise RecordNotFoundError("A hold target was not found in this organisation.")
            existing = connection.execute(
                """SELECT * FROM data_holds
                   WHERE org_id = ? AND idempotency_key_hash = ?""",
                (hold.org_id, key_hash),
            ).fetchone()
            if existing is not None:
                loaded = self._data_hold_from_row(existing)
                if (
                    loaded.target_refs != hold.target_refs
                    or loaded.data_category != hold.data_category
                    or loaded.reason_category != hold.reason_category
                ):
                    raise IdempotencyConflictError(
                        "Hold idempotency key was reused for a different scope."
                    )
                return loaded
            connection.execute(
                """INSERT INTO data_holds (
                    hold_id, org_id, target_refs_json, data_category, reason_category,
                    status, authorizing_actor_ref, correlation_id, idempotency_key_hash,
                    created_at, updated_at, released_at, released_actor_ref, audit_ref, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, 0)""",
                (
                    hold.hold_id,
                    hold.org_id,
                    target_refs_json,
                    hold.data_category.value,
                    hold.reason_category.value,
                    hold.status.value,
                    hold.authorizing_actor_ref,
                    hold.correlation_id,
                    key_hash,
                    _utc_text(hold.created_at),
                    _utc_text(hold.updated_at),
                    hold.audit_ref,
                ),
            )
            self._append_event(
                connection,
                org_id=hold.org_id,
                actor_ref=actor_ref,
                event_type="DATA_HOLD_CREATED",
                entity_type="data_hold",
                entity_ref=hold.hold_id,
                correlation_id=correlation_id,
                to_state=hold.status.value,
            )
        return hold

    def get_data_hold(self, org_id: str, hold_id: str) -> DataHold:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM data_holds WHERE org_id = ? AND hold_id = ?",
                (org_id, hold_id),
            ).fetchone()
        if row is None:
            raise RecordNotFoundError("Data hold was not found in this organisation.")
        return self._data_hold_from_row(row)

    def release_data_hold(
        self,
        org_id: str,
        hold_id: str,
        *,
        expected_version: int,
        actor_ref: str,
        correlation_id: str,
    ) -> DataHold:
        _check_actor(actor_ref, correlation_id)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM data_holds WHERE org_id = ? AND hold_id = ?",
                (org_id, hold_id),
            ).fetchone()
            if row is None:
                raise RecordNotFoundError("Data hold was not found in this organisation.")
            current = self._data_hold_from_row(row)
            if current.version != expected_version:
                raise OptimisticConcurrencyError("Data hold version changed.")
            if HoldStatus.RELEASED not in _DATA_HOLD_TRANSITIONS[current.status]:
                raise InvalidStateTransitionError(
                    f"Data hold cannot move {current.status.value} -> RELEASED."
                )
            now = utc_now()
            result = connection.execute(
                """UPDATE data_holds
                   SET status = 'RELEASED', updated_at = ?, released_at = ?,
                       released_actor_ref = ?, audit_ref = ?, version = ?
                   WHERE org_id = ? AND hold_id = ? AND version = ?""",
                (
                    _utc_text(now),
                    _utc_text(now),
                    actor_ref,
                    correlation_id,
                    current.version + 1,
                    org_id,
                    hold_id,
                    current.version,
                ),
            )
            if result.rowcount != 1:
                raise OptimisticConcurrencyError("Data hold changed during release.")
            self._append_event(
                connection,
                org_id=org_id,
                actor_ref=actor_ref,
                event_type="DATA_HOLD_RELEASED",
                entity_type="data_hold",
                entity_ref=hold_id,
                correlation_id=correlation_id,
                from_state=current.status.value,
                to_state="RELEASED",
            )
            return replace(
                current,
                status=HoldStatus.RELEASED,
                released_at=now,
                released_actor_ref=actor_ref,
                audit_ref=correlation_id,
                updated_at=now,
                version=current.version + 1,
            )

    @staticmethod
    def _target_ref_exists(
        connection: sqlite3.Connection,
        org_id: str,
        target_ref: str,
        data_category: RetentionDataCategory,
    ) -> bool:
        del data_category
        if target_ref.startswith("req_"):
            return (
                connection.execute(
                    "SELECT 1 FROM service_requests WHERE org_id = ? AND request_id = ?",
                    (org_id, target_ref),
                ).fetchone()
                is not None
            )
        if target_ref.startswith("upl_"):
            return (
                connection.execute(
                    "SELECT 1 FROM quarantine_uploads WHERE org_id = ? AND upload_id = ?",
                    (org_id, target_ref),
                ).fetchone()
                is not None
            )
        if target_ref.startswith("dpc_"):
            return (
                connection.execute(
                    "SELECT 1 FROM dpc_executions WHERE org_id = ? AND execution_id = ?",
                    (org_id, target_ref),
                ).fetchone()
                is not None
            )
        if target_ref.startswith("file_"):
            return (
                connection.execute(
                    "SELECT 1 FROM input_file_references WHERE org_id = ? AND file_id = ?",
                    (org_id, target_ref),
                ).fetchone()
                is not None
            )
        if target_ref.startswith("job_") or target_ref.startswith("exec_"):
            return (
                connection.execute(
                    """SELECT 1 FROM dpc_executions
                   WHERE org_id = ? AND (engine_job_id = ? OR engine_execution_id = ?)""",
                    (org_id, target_ref, target_ref),
                ).fetchone()
                is not None
            )
        return False

    @staticmethod
    def _retention_policy_from_row(row: sqlite3.Row) -> RetentionPolicy:
        return RetentionPolicy(
            policy_id=str(row["policy_id"]),
            org_id=str(row["org_id"]),
            policy_version=int(row["policy_version"]),
            data_category=RetentionDataCategory(str(row["data_category"])),
            retention_days=(
                int(row["retention_days"]) if row["retention_days"] is not None else None
            ),
            start_event=(
                RetentionStartEvent(str(row["start_event"]))
                if row["start_event"] is not None
                else None
            ),
            status=RetentionPolicyStatus(str(row["status"])),
            effective_at=(
                _read_datetime(str(row["effective_at"]))
                if row["effective_at"] is not None
                else None
            ),
            idempotency_key_hash=str(row["idempotency_key_hash"]),
            supersedes_policy_id=(
                str(row["supersedes_policy_id"])
                if row["supersedes_policy_id"] is not None
                else None
            ),
            audit_ref=str(row["audit_ref"]) if row["audit_ref"] is not None else None,
            created_at=_read_datetime(str(row["created_at"])),
            updated_at=_read_datetime(str(row["updated_at"])),
            version=int(row["version"]),
        )

    @staticmethod
    def _deletion_tombstone_from_row(row: sqlite3.Row) -> DeletionTombstone:
        return DeletionTombstone(
            tombstone_id=str(row["tombstone_id"]),
            org_id=str(row["org_id"]),
            target_ref=str(row["target_ref"]),
            data_category=RetentionDataCategory(str(row["data_category"])),
            deletion_reason=DeletionReason(str(row["deletion_reason"])),
            status=DeletionTombstoneStatus(str(row["status"])),
            authorizing_actor_ref=(
                str(row["authorizing_actor_ref"])
                if row["authorizing_actor_ref"] is not None
                else None
            ),
            correlation_id=str(row["correlation_id"]),
            idempotency_key_hash=str(row["idempotency_key_hash"]),
            outstanding_backup_copies=int(row["outstanding_backup_copies"]),
            backup_expiry_at=(
                _read_datetime(str(row["backup_expiry_at"]))
                if row["backup_expiry_at"] is not None
                else None
            ),
            audit_ref=str(row["audit_ref"]) if row["audit_ref"] is not None else None,
            created_at=_read_datetime(str(row["created_at"])),
            updated_at=_read_datetime(str(row["updated_at"])),
            version=int(row["version"]),
        )

    @staticmethod
    def _data_hold_from_row(row: sqlite3.Row) -> DataHold:
        try:
            target_refs = tuple(json.loads(str(row["target_refs_json"])))
        except (json.JSONDecodeError, TypeError) as exc:
            raise PersistenceError("Data hold target scope is corrupt.") from exc
        return DataHold(
            hold_id=str(row["hold_id"]),
            org_id=str(row["org_id"]),
            target_refs=target_refs,
            data_category=RetentionDataCategory(str(row["data_category"])),
            reason_category=HoldReasonCategory(str(row["reason_category"])),
            status=HoldStatus(str(row["status"])),
            authorizing_actor_ref=str(row["authorizing_actor_ref"]),
            correlation_id=str(row["correlation_id"]),
            idempotency_key_hash=str(row["idempotency_key_hash"]),
            created_at=_read_datetime(str(row["created_at"])),
            updated_at=_read_datetime(str(row["updated_at"])),
            released_at=(
                _read_datetime(str(row["released_at"])) if row["released_at"] is not None else None
            ),
            released_actor_ref=(
                str(row["released_actor_ref"]) if row["released_actor_ref"] is not None else None
            ),
            audit_ref=str(row["audit_ref"]) if row["audit_ref"] is not None else None,
            version=int(row["version"]),
        )

    def create_coordinated_snapshot(
        self,
        snapshot: CoordinatedSnapshot,
        *,
        actor_ref: str,
        correlation_id: str,
    ) -> CoordinatedSnapshot:
        _check_actor(actor_ref, correlation_id)
        if snapshot.actor_ref != actor_ref:
            raise ValueError("Snapshot actor must match the authorized actor.")
        if snapshot.status is not SnapshotStatus.STAGING:
            raise ValueError("New snapshots must begin STAGING.")
        with self.transaction() as connection:
            organisation = connection.execute(
                "SELECT tenant_id, status FROM organisations WHERE org_id = ?",
                (snapshot.org_id,),
            ).fetchone()
            if organisation is None or str(organisation["status"]) != "ACTIVE":
                raise RecordNotFoundError("Snapshot organisation was not found.")
            if str(organisation["tenant_id"]) != snapshot.tenant_id:
                raise InvalidStateTransitionError(
                    "Snapshot tenant does not match the organisation binding."
                )
            connection.execute(
                """INSERT INTO coordinated_snapshots (
                    snapshot_id, org_id, tenant_id, actor_ref, epoch, status,
                    manifest_sha256, database_sha256, object_count, total_size_bytes,
                    audit_ref, created_at, updated_at, completed_at, version
                ) VALUES (?, ?, ?, ?, ?, 'STAGING', NULL, NULL, 0, 0, NULL, ?, ?, NULL, 0)""",
                (
                    snapshot.snapshot_id,
                    snapshot.org_id,
                    snapshot.tenant_id,
                    actor_ref,
                    snapshot.epoch,
                    _utc_text(snapshot.created_at),
                    _utc_text(snapshot.updated_at),
                ),
            )
            self._append_event(
                connection,
                org_id=snapshot.org_id,
                actor_ref=actor_ref,
                event_type="COORDINATED_SNAPSHOT_CREATED",
                entity_type="coordinated_snapshot",
                entity_ref=snapshot.snapshot_id,
                correlation_id=correlation_id,
                to_state="STAGING",
            )
        return snapshot

    def get_coordinated_snapshot(
        self,
        org_id: str,
        snapshot_id: str,
    ) -> CoordinatedSnapshot:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT * FROM coordinated_snapshots
                   WHERE org_id = ? AND snapshot_id = ?""",
                (org_id, snapshot_id),
            ).fetchone()
        if row is None:
            raise RecordNotFoundError("Coordinated snapshot was not found in this organisation.")
        return self._coordinated_snapshot_from_row(row)

    def transition_coordinated_snapshot(
        self,
        org_id: str,
        snapshot_id: str,
        target: SnapshotStatus,
        *,
        expected_version: int,
        actor_ref: str,
        correlation_id: str,
        manifest_sha256: str | None = None,
        database_sha256: str | None = None,
        object_count: int | None = None,
        total_size_bytes: int | None = None,
    ) -> CoordinatedSnapshot:
        _check_actor(actor_ref, correlation_id)
        allowed: dict[SnapshotStatus, frozenset[SnapshotStatus]] = {
            SnapshotStatus.STAGING: frozenset({SnapshotStatus.VERIFIED, SnapshotStatus.FAILED}),
            SnapshotStatus.VERIFIED: frozenset({SnapshotStatus.COMPLETED, SnapshotStatus.FAILED}),
            SnapshotStatus.COMPLETED: frozenset({SnapshotStatus.COMPLETED}),
            SnapshotStatus.FAILED: frozenset({SnapshotStatus.FAILED}),
        }
        with self.transaction() as connection:
            row = connection.execute(
                """SELECT * FROM coordinated_snapshots
                   WHERE org_id = ? AND snapshot_id = ?""",
                (org_id, snapshot_id),
            ).fetchone()
            if row is None:
                raise RecordNotFoundError("Coordinated snapshot was not found.")
            current = self._coordinated_snapshot_from_row(row)
            if current.version != expected_version:
                raise OptimisticConcurrencyError("Coordinated snapshot version changed.")
            if target not in allowed[current.status]:
                raise InvalidStateTransitionError(
                    f"Coordinated snapshot transition {current.status.value} -> {target.value} "
                    "is not allowed."
                )
            if target is SnapshotStatus.COMPLETED and (
                manifest_sha256 is None or database_sha256 is None
            ):
                raise ValueError("Completed snapshots require manifest and database hashes.")
            now = utc_now()
            completed_at = now if target is SnapshotStatus.COMPLETED else current.completed_at
            manifest = manifest_sha256 if manifest_sha256 is not None else current.manifest_sha256
            database = database_sha256 if database_sha256 is not None else current.database_sha256
            objects = object_count if object_count is not None else current.object_count
            total = total_size_bytes if total_size_bytes is not None else current.total_size_bytes
            result = connection.execute(
                """UPDATE coordinated_snapshots
                   SET status = ?, manifest_sha256 = ?, database_sha256 = ?,
                       object_count = ?, total_size_bytes = ?, audit_ref = ?,
                       updated_at = ?, completed_at = ?, version = ?
                   WHERE org_id = ? AND snapshot_id = ? AND version = ?""",
                (
                    target.value,
                    manifest,
                    database,
                    objects,
                    total,
                    correlation_id,
                    _utc_text(now),
                    _utc_text(completed_at) if completed_at else None,
                    current.version + 1,
                    org_id,
                    snapshot_id,
                    current.version,
                ),
            )
            if result.rowcount != 1:
                raise OptimisticConcurrencyError("Coordinated snapshot changed during transition.")
            event_type = (
                "COORDINATED_SNAPSHOT_COMPLETED"
                if target is SnapshotStatus.COMPLETED
                else "COORDINATED_SNAPSHOT_TRANSITIONED"
            )
            self._append_event(
                connection,
                org_id=org_id,
                actor_ref=actor_ref,
                event_type=event_type,
                entity_type="coordinated_snapshot",
                entity_ref=snapshot_id,
                correlation_id=correlation_id,
                from_state=current.status.value,
                to_state=target.value,
            )
            return replace(
                current,
                status=target,
                manifest_sha256=manifest,
                database_sha256=database,
                object_count=objects,
                total_size_bytes=total,
                audit_ref=correlation_id,
                updated_at=now,
                completed_at=completed_at,
                version=current.version + 1,
            )

    @staticmethod
    def _coordinated_snapshot_from_row(row: sqlite3.Row) -> CoordinatedSnapshot:
        return CoordinatedSnapshot(
            snapshot_id=str(row["snapshot_id"]),
            org_id=str(row["org_id"]),
            tenant_id=str(row["tenant_id"]),
            actor_ref=str(row["actor_ref"]),
            epoch=str(row["epoch"]),
            status=SnapshotStatus(str(row["status"])),
            manifest_sha256=(
                str(row["manifest_sha256"]) if row["manifest_sha256"] is not None else None
            ),
            database_sha256=(
                str(row["database_sha256"]) if row["database_sha256"] is not None else None
            ),
            object_count=int(row["object_count"]),
            total_size_bytes=int(row["total_size_bytes"]),
            audit_ref=str(row["audit_ref"]) if row["audit_ref"] is not None else None,
            created_at=_read_datetime(str(row["created_at"])),
            updated_at=_read_datetime(str(row["updated_at"])),
            completed_at=(
                _read_datetime(str(row["completed_at"]))
                if row["completed_at"] is not None
                else None
            ),
            version=int(row["version"]),
        )

    @staticmethod
    def _load_request(
        connection: sqlite3.Connection, org_id: str, request_id: str
    ) -> ServiceRequest:
        row = connection.execute(
            "SELECT * FROM service_requests WHERE org_id = ? AND request_id = ?",
            (org_id, request_id),
        ).fetchone()
        if row is None:
            raise RecordNotFoundError("Request was not found in this organisation.")
        return ServiceRequest(
            request_id=str(row["request_id"]),
            org_id=str(row["org_id"]),
            requester_ref=str(row["requester_ref"]),
            service_code=str(row["service_code"]),
            status=RequestStatus(str(row["status"])),
            scope_version=int(row["scope_version"]),
            configuration_version=str(row["configuration_version"]),
            processing_preference=ProcessingPreference(str(row["processing_preference"])),
            processing_policy_version=str(row["processing_policy_version"]),
            created_at=_read_datetime(str(row["created_at"])),
            updated_at=_read_datetime(str(row["updated_at"])),
            version=int(row["version"]),
        )

    @staticmethod
    def _load_quarantine_upload(
        connection: sqlite3.Connection, org_id: str, upload_id: str
    ) -> QuarantineUpload:
        row = connection.execute(
            """SELECT * FROM quarantine_uploads
               WHERE org_id = ? AND upload_id = ?""",
            (org_id, upload_id),
        ).fetchone()
        if row is None:
            raise RecordNotFoundError("Quarantine upload was not found in this organisation.")
        return BusinessStore._quarantine_upload_from_row(row)

    @staticmethod
    def _quarantine_upload_from_row(row: sqlite3.Row) -> QuarantineUpload:
        return QuarantineUpload(
            upload_id=str(row["upload_id"]),
            org_id=str(row["org_id"]),
            request_id=str(row["request_id"]),
            storage_ref=str(row["storage_ref"]),
            declared_extension=str(row["declared_extension"]),
            detected_format=(
                str(row["detected_format"]) if row["detected_format"] is not None else None
            ),
            status=QuarantineUploadStatus(str(row["status"])),
            size_bytes=int(row["size_bytes"]),
            sha256=str(row["sha256"]) if row["sha256"] is not None else None,
            failure_code=str(row["failure_code"]) if row["failure_code"] is not None else None,
            scanner_name=str(row["scanner_name"]) if row["scanner_name"] is not None else None,
            scanner_version=(
                str(row["scanner_version"]) if row["scanner_version"] is not None else None
            ),
            signature_version=(
                str(row["signature_version"]) if row["signature_version"] is not None else None
            ),
            scanned_sha256=(
                str(row["scanned_sha256"]) if row["scanned_sha256"] is not None else None
            ),
            scanned_size_bytes=(
                int(row["scanned_size_bytes"]) if row["scanned_size_bytes"] is not None else None
            ),
            created_at=_read_datetime(str(row["created_at"])),
            updated_at=_read_datetime(str(row["updated_at"])),
            expires_at=_read_datetime(str(row["expires_at"])),
            retention_policy_version=str(row["retention_policy_version"]),
            version=int(row["version"]),
        )

    def _save_quarantine_transition(
        self,
        connection: sqlite3.Connection,
        current: QuarantineUpload,
        updated: QuarantineUpload,
        *,
        actor_ref: str,
        correlation_id: str,
    ) -> QuarantineUpload:
        if (
            updated.version != current.version + 1
            or updated.status not in _QUARANTINE_TRANSITIONS[current.status]
        ):
            raise InvalidStateTransitionError(
                f"Quarantine transition {current.status.value} -> {updated.status.value} "
                "is not allowed."
            )
        result = connection.execute(
            """UPDATE quarantine_uploads SET
                   detected_format = ?, status = ?, size_bytes = ?, sha256 = ?,
                   failure_code = ?, scanner_name = ?, scanner_version = ?,
                   signature_version = ?, scanned_sha256 = ?, scanned_size_bytes = ?,
                   updated_at = ?, version = ?
               WHERE org_id = ? AND upload_id = ? AND version = ?""",
            (
                updated.detected_format,
                updated.status.value,
                updated.size_bytes,
                updated.sha256,
                updated.failure_code,
                updated.scanner_name,
                updated.scanner_version,
                updated.signature_version,
                updated.scanned_sha256,
                updated.scanned_size_bytes,
                _utc_text(updated.updated_at),
                updated.version,
                current.org_id,
                current.upload_id,
                current.version,
            ),
        )
        if result.rowcount != 1:
            raise OptimisticConcurrencyError("Quarantine upload version changed during transition.")
        self._append_event(
            connection,
            org_id=current.org_id,
            actor_ref=actor_ref,
            event_type="QUARANTINE_UPLOAD_TRANSITIONED",
            entity_type="quarantine_upload",
            entity_ref=current.upload_id,
            correlation_id=correlation_id,
            from_state=current.status.value,
            to_state=updated.status.value,
        )
        return updated

    @staticmethod
    def _recovery_from_row(row: sqlite3.Row) -> RecoveryIntent:
        return RecoveryIntent(
            intent_id=str(row["intent_id"]),
            org_id=str(row["org_id"]),
            operation=str(row["operation"]),
            aggregate_ref=str(row["aggregate_ref"]),
            idempotency_key_hash=str(row["idempotency_key_hash"]),
            expected_sha256=str(row["expected_sha256"]),
            source_ref=str(row["source_ref"]) if row["source_ref"] else None,
            destination_ref=str(row["destination_ref"]) if row["destination_ref"] else None,
            state=RecoveryIntentState(str(row["state"])),
            created_at=_read_datetime(str(row["created_at"])),
            updated_at=_read_datetime(str(row["updated_at"])),
            version=int(row["version"]),
        )
