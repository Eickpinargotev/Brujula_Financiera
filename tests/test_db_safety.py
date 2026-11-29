"""Guardas de persistencia sobre archivos temporales, nunca sobre los datos reales."""

import sqlite3
from pathlib import Path

import pytest

from brujula.db.safety import backup_database, check_database, database_path


def test_refuses_missing_or_empty_database(tmp_path: Path) -> None:
    path = tmp_path / "missing.db"
    with pytest.raises(RuntimeError, match="Falta la base"):
        check_database(path)
    assert not path.exists()
    path.touch()
    with pytest.raises(RuntimeError, match="Falta la base"):
        check_database(path)


@pytest.mark.parametrize("url", [
    "sqlite+aiosqlite:///relative.db", "sqlite+aiosqlite:///:memory:",
    "sqlite+aiosqlite://", "sqlite+aiosqlite:////tmp/a.db?mode=ro",
])
def test_refuses_ambiguous_database_locations(url: str) -> None:
    with pytest.raises(RuntimeError):
        database_path(url)


def test_backups_include_committed_wal_and_preserve_previous_version(tmp_path: Path) -> None:
    path = tmp_path / "active.db"
    with sqlite3.connect(path) as source:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("CREATE TABLE movimientos(id INTEGER PRIMARY KEY, monto REAL)")
        source.execute("INSERT INTO movimientos VALUES(1, 200)")
        source.commit()
        first = backup_database(path)
        source.execute("UPDATE movimientos SET monto=250")
        source.commit()
        second = backup_database(path)
        assert first != second
        with sqlite3.connect(first) as old, sqlite3.connect(second) as new:
            assert old.execute("SELECT monto FROM movimientos").fetchone() == (200,)
            assert new.execute("SELECT monto FROM movimientos").fetchone() == (250,)


def test_refuses_corrupt_or_unrelated_database(tmp_path: Path) -> None:
    path = tmp_path / "unrelated.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE other(id INTEGER)")
    with pytest.raises(RuntimeError, match="no es una base"):
        check_database(path)


async def test_charge_migration_preserves_every_legacy_value_and_is_idempotent(
    tmp_path: Path,
) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from brujula.db.bootstrap import _migrate_charges

    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE movimientos (id INTEGER PRIMARY KEY, monto FLOAT, "
                   "descripcion TEXT, comercio TEXT, account_id INTEGER)")
        db.execute("INSERT INTO movimientos VALUES (17, 15.25, 'Compra histórica', 'Tienda', 3)")
        db.execute("CREATE TABLE transfers (id INTEGER PRIMARY KEY, monto FLOAT, descripcion TEXT)")
        db.execute("INSERT INTO transfers VALUES (9, 10.75, 'Depósito histórico')")
        db.commit()
        old_movements = db.execute("SELECT * FROM movimientos").fetchall()
        old_transfers = db.execute("SELECT * FROM transfers").fetchall()
    backup = backup_database(path, "before-charges")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        await _migrate_charges(engine)
        await _migrate_charges(engine)
    finally:
        await engine.dispose()
    with sqlite3.connect(path) as db, sqlite3.connect(backup) as saved:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT id, monto, descripcion, comercio, account_id "
                          "FROM movimientos").fetchall() == old_movements
        transfers = db.execute("SELECT id, monto, descripcion FROM transfers").fetchall()
        assert transfers == old_transfers
        assert db.execute("SELECT comision, impuesto, comision_prestamo, proveedor_comision "
                          "FROM movimientos").fetchall() == [(0, 0, 0, None)]
        assert db.execute("SELECT comision, impuesto FROM transfers").fetchall() == [(0, 0)]
        for table in ("movimientos", "transfers"):
            assert db.execute(f"SELECT comision_tipo, impuesto_tipo FROM {table}").fetchall() == [
                (None, None)
            ]
        assert saved.execute("SELECT * FROM movimientos").fetchall() == old_movements
