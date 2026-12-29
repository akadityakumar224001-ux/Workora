from __future__ import annotations

import multiprocessing
import sqlite3
from pathlib import Path

import pytest

from workora_engine.application import (
    BusinessStore,
    Organisation,
    PersistenceError,
    SchemaVersionError,
    open_application,
    persistence,
)
from workora_engine.application.migrations import Migration


def _competing_application(engine_root: str, database_path: str, result: object) -> None:
    try:
        open_application(Path(engine_root), Path(database_path))
    except Exception as exc:
        result.put(type(exc).__name__)  # type: ignore[attr-defined]
    else:
        result.put("opened")  # type: ignore[attr-defined]


def _roots(tmp_path: Path) -> tuple[Path, Path, Path]:
    engine_root = tmp_path / "engine-root"
    database_root = tmp_path / "business-control"
    engine_root.mkdir(mode=0o700)
    database_root.mkdir(mode=0o700)
    database_path = database_root / "business.sqlite"
    return engine_root, database_root, database_path


def test_bootstrap_requires_existing_schema_and_separate_private_roots(tmp_path: Path) -> None:
    engine_root, _database_root, database_path = _roots(tmp_path)
    store = BusinessStore.create(database_path)

    runtime = open_application(engine_root, database_path)

    assert runtime.store.path == store.path
    assert runtime.health.ready
    assert runtime.engine_root == engine_root.resolve()
    assert runtime.database_root == database_path.parent.resolve()

    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA user_version = 999")
    with pytest.raises(SchemaVersionError, match="not current"):
        open_application(engine_root, database_path)


def test_second_process_cannot_open_same_engine_or_business_root(tmp_path: Path) -> None:
    engine_root, _database_root, database_path = _roots(tmp_path)
    BusinessStore.create(database_path)
    open_application(engine_root, database_path)

    context = multiprocessing.get_context("spawn")
    result = context.Queue()
    process = context.Process(
        target=_competing_application,
        args=(str(engine_root), str(database_path), result),
    )
    process.start()
    process.join(10)

    assert not process.is_alive()
    assert process.exitcode == 0
    assert result.get(timeout=2) == "InfrastructureError"


def test_bootstrap_rejects_database_inside_engine_root(tmp_path: Path) -> None:
    engine_root = tmp_path / "engine-root"
    engine_root.mkdir(mode=0o700)
    database_root = engine_root / "control"
    database_root.mkdir(mode=0o700)
    database_path = database_root / "business.sqlite"
    BusinessStore.create(database_path)

    with pytest.raises(PersistenceError, match="separate local roots"):
        open_application(engine_root, database_path)


def test_explicit_schema_upgrade_takes_and_verifies_pre_migration_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_root = tmp_path / "business-control"
    database_root.mkdir(mode=0o700)
    database_path = database_root / "business.sqlite"
    store = BusinessStore.create(database_path)
    org_id = "org_00000000000000000000000000000001"
    store.create_organisation(
        Organisation(
            org_id=org_id,
            tenant_id="tenant_migration",
            display_name="Migration test",
        ),
        actor_ref="operator_opaque_01",
        correlation_id="corr-migration",
    )
    previous_migrations = persistence.MIGRATIONS
    previous_version = max(item.version for item in previous_migrations)
    migration = Migration(
        version=previous_version + 1,
        name="migration-test",
        sql="CREATE TABLE migration_test (id INTEGER PRIMARY KEY) STRICT;",
    )
    monkeypatch.setattr(persistence, "MIGRATIONS", (*previous_migrations, migration))

    initialized_path = persistence.initialize_database(database_path)

    assert initialized_path == database_path
    backup_paths = tuple(database_root.glob("business.sqlite.pre-migration-*.sqlite"))
    assert len(backup_paths) == 1
    backup = persistence.verify_database_backup(backup_paths[0])
    assert backup.schema_version == previous_version
    with sqlite3.connect(backup.path) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM organisations WHERE org_id = ?", (org_id,)
            ).fetchone()[0]
            == 1
        )
    with pytest.raises(SchemaVersionError, match="schema changed"):
        store.health()
    upgraded = BusinessStore.open(database_path)
    assert upgraded.health().schema_version == previous_version + 1
