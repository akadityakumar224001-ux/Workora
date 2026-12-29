"""Single-process application bootstrap and readiness checks."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from workora_engine.application.persistence import BusinessStore, DatabaseHealth, PersistenceError
from workora_engine.storage.process_guard import acquire_storage_root


@dataclass(frozen=True, slots=True)
class ApplicationRuntime:
    store: BusinessStore
    engine_root: Path
    database_root: Path
    health: DatabaseHealth


def open_application(engine_root: Path, database_path: Path) -> ApplicationRuntime:
    """Acquire both local process leases and open an already-migrated business database.

    This function deliberately does not create or migrate a database during normal startup.
    """
    if os.name != "posix":
        raise PersistenceError("P1.9.2 application startup is supported only on Linux/POSIX hosts.")
    if engine_root.is_symlink() or database_path.is_symlink():
        raise PersistenceError("Application roots and database path must not be symlinks.")
    resolved_engine_root = engine_root.resolve(strict=True)
    resolved_database_path = database_path.resolve(strict=True)
    database_root = resolved_database_path.parent
    if (
        database_root == resolved_engine_root
        or database_root.is_relative_to(resolved_engine_root)
        or resolved_engine_root.is_relative_to(database_root)
    ):
        raise PersistenceError("Business database and engine data must use separate local roots.")
    acquire_storage_root(resolved_engine_root)
    acquire_storage_root(database_root)
    store = BusinessStore.open(resolved_database_path)
    health = store.health()
    if not health.ready:
        raise PersistenceError("Business database readiness checks failed; startup is blocked.")
    return ApplicationRuntime(
        store=store,
        engine_root=resolved_engine_root,
        database_root=database_root,
        health=health,
    )
