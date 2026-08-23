"""DB-04..09: migrations and schema foundation."""

from __future__ import annotations

from pathlib import Path

import pytest

from ytdlp_bot.adapters.persistence.sqlite.connection import DatabaseError, open_connection
from ytdlp_bot.adapters.persistence.sqlite.migrate import (
    apply_migrations,
    discover_migrations,
)


@pytest.mark.integration
def test_discover_migrations_ordered() -> None:
    migrations = discover_migrations()
    assert migrations
    assert migrations[0].version == 1
    assert migrations[0].checksum


@pytest.mark.integration
@pytest.mark.asyncio
async def test_apply_fresh_and_idempotent(tmp_path: Path) -> None:
    conn = await open_connection(tmp_path / "service.sqlite3")
    try:
        applied = await apply_migrations(conn, now_ms=1_700_000_000_000)
        assert applied == [1, 2, 3]
        again = await apply_migrations(conn, now_ms=1_700_000_000_001)
        assert again == []

        # Migration 0003 toggles foreign_keys around the table rebuild; the
        # connection must return to enforcement for CASCADE/SET NULL to work.
        cur = await conn.execute("PRAGMA foreign_keys")
        row = await cur.fetchone()
        assert row is not None and row[0] == 1

        cur = await conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        tables = {row[0] for row in await cur.fetchall()}
        for required in {
            "jobs",
            "job_payloads",
            "artifacts",
            "command_requests",
            "service_state",
            "runtime_settings",
            "whitelist",
            "access_denials",
            "admin_confirmations",
            "delivery_attempts",
            "platform_notifications",
            "capacity_reservations",
            "playlist_entries",
            "job_events",
            "schema_migrations",
        }:
            assert required in tables

        cur = await conn.execute("SELECT settings_revision FROM service_state WHERE singleton=1")
        row = await cur.fetchone()
        assert row is not None and row[0] == 0
    finally:
        await conn.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_checksum_mismatch_detected(tmp_path: Path) -> None:
    conn = await open_connection(tmp_path / "service.sqlite3")
    try:
        await apply_migrations(conn, now_ms=1)
        await conn.execute("UPDATE schema_migrations SET checksum='deadbeef' WHERE version=1")
        await conn.commit()
        with pytest.raises(DatabaseError, match="checksum"):
            await apply_migrations(conn, now_ms=2)
    finally:
        await conn.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_failed_migration_rolls_back_schema_and_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Schema changes and the version record commit atomically.

    A migration that fails after a DDL statement must leave neither the schema
    change nor the schema_migrations row behind, restore foreign_keys=ON, and
    fail identically on retry (no duplicate-column-style permanent corruption).
    """
    from ytdlp_bot.adapters.persistence.sqlite.migrate import Migration, discover_migrations

    real = discover_migrations()
    failing = Migration(
        version=real[-1].version + 1,
        name="inject_fail",
        sql=("CREATE TABLE inject_test (x INTEGER);\nINSERT INTO missing_table VALUES (1);"),
        checksum="injected",
    )
    monkeypatch.setattr(
        "ytdlp_bot.adapters.persistence.sqlite.migrate.discover_migrations",
        lambda: [*real, failing],
    )

    conn = await open_connection(tmp_path / "service.sqlite3")
    try:
        with pytest.raises(DatabaseError, match="migration 4 failed"):
            await apply_migrations(conn, now_ms=1)

        # Schema change rolled back: injected table must not exist.
        cur = await conn.execute("SELECT name FROM sqlite_master WHERE name = 'inject_test'")
        assert await cur.fetchone() is None
        # Version record rolled back: not in schema_migrations.
        cur = await conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ?", (failing.version,)
        )
        assert await cur.fetchone() is None
        # Foreign key enforcement restored after the failure path.
        cur = await conn.execute("PRAGMA foreign_keys")
        row = await cur.fetchone()
        assert row is not None and row[0] == 1

        # Retry fails identically and still leaves no partial schema behind.
        with pytest.raises(DatabaseError, match="migration 4 failed"):
            await apply_migrations(conn, now_ms=2)
        cur = await conn.execute("SELECT name FROM sqlite_master WHERE name = 'inject_test'")
        assert await cur.fetchone() is None
        cur = await conn.execute("PRAGMA foreign_keys")
        row = await cur.fetchone()
        assert row is not None and row[0] == 1
    finally:
        await conn.close()
