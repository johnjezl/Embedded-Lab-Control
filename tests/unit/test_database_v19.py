"""Schema v19 (#141): when each plug outlet was last switched off and on,
upgraded from a v18 database with data in it."""

import sqlite3
from pathlib import Path

from labctl.core.database import SCHEMA_VERSION, Database

SCHEMA_V18 = Path(__file__).resolve().parents[1] / "fixtures" / "schema_v18.sql"


def _dump(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        return [tuple(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _at_v18(path: Path) -> Path:
    """A database as the v18 code created it (tests/fixtures/schema_v18.sql,
    dumped from commit 2672d16), with a board on a plug, a claim with a
    declared change and an activity row: data the upgrade must keep."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V18.read_text())
    conn.execute(
        "INSERT INTO sbcs (name, power_cycle_delay_seconds, custody_ack_required)"
        " VALUES ('pi', 45, 1)"
    )
    conn.execute(
        "INSERT INTO power_plugs (sbc_id, plug_type, address, plug_index)"
        " VALUES (1, 'kasa', '10.0.0.9', 3)"
    )
    conn.execute(
        "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
        " reason, duration_seconds, expires_at, custody_id)"
        " VALUES (1, 'a', 'cli-john@lab', 'cli', 'r', 60,"
        " '2999-01-01 00:00:00', 'cli:john')"
    )
    conn.execute(
        "INSERT INTO custody_changes (claim_id, category, description,"
        " recorded_at) VALUES (1, 'boot', 'x', '2026-12-01 00:00:10.000000')"
    )
    conn.execute(
        "INSERT INTO audit_log (action, entity_type, entity_id, entity_name,"
        " actor) VALUES ('power_off', 'sbc', 1, 'pi', 'cli:john')"
    )
    conn.commit()
    conn.close()
    return path


class TestMigrationV19:
    def test_fixture_is_schema_v18(self, tmp_path):
        path = _at_v18(tmp_path / "v18.db")
        assert _dump(path, "SELECT MAX(version) FROM schema_version") == [(18,)]
        tables = {r[0] for r in _dump(path, "SELECT name FROM sqlite_master")}
        assert "outlet_switches" not in tables

    def test_v18_with_data_upgraded(self, tmp_path):
        path = _at_v18(tmp_path / "labctl.db")
        keep = {
            sql: _dump(path, sql)
            for sql in (
                "SELECT id, name, power_cycle_delay_seconds, custody_ack_required,"
                " created_at, updated_at FROM sbcs",
                "SELECT * FROM power_plugs",
                "SELECT * FROM claims",
                "SELECT * FROM custody_changes",
                "SELECT action, entity_name, actor FROM audit_log",
            )
        }
        Database(path).initialize()
        for sql, rows in keep.items():
            assert _dump(path, sql) == rows, sql
        assert _dump(path, "SELECT COUNT(*) FROM outlet_switches") == [(0,)]
        assert _dump(path, "SELECT MAX(version) FROM schema_version") == [
            (SCHEMA_VERSION,)
        ]
        assert SCHEMA_VERSION == 20

    def test_upgraded_matches_a_fresh_database(self, tmp_path):
        upgraded = _at_v18(tmp_path / "upgraded.db")
        Database(upgraded).initialize()
        fresh = tmp_path / "fresh.db"
        Database(fresh).initialize()

        def shape(path):
            return (
                _dump(path, "PRAGMA table_info(outlet_switches)"),
                _dump(path, "PRAGMA index_list(outlet_switches)"),
            )

        assert shape(upgraded) == shape(fresh)

    def test_the_outlet_is_the_key(self, tmp_path):
        path = tmp_path / "fresh.db"
        Database(path).initialize()
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "INSERT INTO outlet_switches (plug_type, address, plug_index,"
                " off_at) VALUES ('kasa', 'a', 1, 'x')"
            )
            try:
                conn.execute(
                    "INSERT INTO outlet_switches (plug_type, address,"
                    " plug_index, on_at) VALUES ('kasa', 'a', 1, 'y')"
                )
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError("a second row for one outlet")
        finally:
            conn.close()

    def test_an_already_migrated_table_is_tolerated(self, tmp_path):
        """Another process may have just created it."""
        path = _at_v18(tmp_path / "labctl.db")
        conn = sqlite3.connect(path)
        from labctl.core.database import OUTLET_SWITCHES_DDL

        for statement in OUTLET_SWITCHES_DDL:
            conn.execute(statement)
        conn.commit()
        conn.close()
        Database(path).initialize()
        assert _dump(path, "SELECT MAX(version) FROM schema_version") == [(20,)]
