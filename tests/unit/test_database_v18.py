"""Schema v18 (#86): declared changes and the per-board acknowledgement
setting, upgraded from a v17 database with data in it."""

import re
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from labctl.core.database import SCHEMA_VERSION, Database

SCHEMA_V17 = Path(__file__).resolve().parents[1] / "fixtures" / "schema_v17.sql"


def _v17_database(path: Path) -> Path:
    """A database at ``path`` as the v17 code created it
    (tests/fixtures/schema_v17.sql, dumped from commit 87c8be7), not yet
    upgraded."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V17.read_text())
    conn.close()
    return path


def _dump(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        return [tuple(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _at_v17(path):
    """A v17 database with boards, claims (one released with a statement,
    one open), an activity row and a power sample: data the upgrade must
    keep."""
    _v17_database(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO sbcs (name, project, power_cycle_delay_seconds)"
        " VALUES ('pi', 'p', 2.5)"
    )
    conn.execute("INSERT INTO sbcs (name) VALUES ('jetson')")
    conn.execute(
        "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
        " reason, duration_seconds, expires_at, released_at, release_reason,"
        " custody_id, release_summary, release_functional_state,"
        " release_functional, release_fingerprint)"
        " VALUES (1, 'a', 'mcp-stdio:1-1', 'mcp-stdio', 'r', 60,"
        " '2026-12-01 00:01:00', '2026-12-01 00:00:30', 'released',"
        " 'task-1', 'did things', 'boots', 'no', '{\"k\":\"v\"}')"
    )
    conn.execute(
        "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
        " reason, duration_seconds, expires_at, custody_id)"
        " VALUES (2, 'b', 'cli-john@lab', 'cli', 'r', 60,"
        " '2999-01-01 00:00:00', 'cli:john')"
    )
    conn.execute(
        "INSERT INTO audit_log (action, entity_type, entity_id, entity_name,"
        " actor) VALUES ('power_on', 'sbc', 1, 'pi', 'cli:john')"
    )
    conn.execute(
        "INSERT INTO power_samples (sbc_id, measured_at, watts)"
        " VALUES (1, '2026-12-01 00:00:00', 4.5)"
    )
    conn.commit()
    conn.close()


def _insert_change(db, claim_id, category="software"):
    return db.execute_insert(
        "INSERT INTO custody_changes (claim_id, category, description,"
        " recorded_at) VALUES (?, ?, 'x', '2026-12-01 00:00:10.000000')",
        (claim_id, category),
    )


class TestMigrationV18:
    def test_fixture_is_schema_v17(self, tmp_path):
        path = _v17_database(tmp_path / "v17.db")
        assert _dump(path, "SELECT MAX(version) FROM schema_version") == [(17,)]
        sbc_columns = {r[1] for r in _dump(path, "PRAGMA table_info(sbcs)")}
        assert "custody_ack_required" not in sbc_columns
        tables = {r[0] for r in _dump(path, "SELECT name FROM sqlite_master")}
        assert "custody_changes" not in tables

    def test_v17_with_data_upgraded(self, tmp_path):
        path = tmp_path / "labctl.db"
        _at_v17(path)
        claims_sql = "SELECT * FROM claims ORDER BY id"
        audit_sql = (
            "SELECT action, entity_type, entity_id, entity_name, actor"
            " FROM audit_log ORDER BY id"
        )
        samples_sql = "SELECT sbc_id, measured_at, watts FROM power_samples"
        claims_before = _dump(path, claims_sql)
        audit_before = _dump(path, audit_sql)
        samples_before = _dump(path, samples_sql)

        db = Database(path)
        db.initialize()

        assert _dump(path, claims_sql) == claims_before
        assert _dump(path, audit_sql) == audit_before
        assert _dump(path, samples_sql) == samples_before
        assert _dump(
            path,
            "SELECT name, project, power_cycle_delay_seconds,"
            " custody_ack_required FROM sbcs ORDER BY id",
        ) == [("pi", "p", 2.5, 0), ("jetson", None, None, 0)]
        assert _dump(path, "SELECT COUNT(*) FROM custody_changes") == [(0,)]
        indexes = {
            r[0]
            for r in _dump(
                path,
                "SELECT name FROM sqlite_master WHERE type = 'index'"
                " AND tbl_name = 'custody_changes'",
            )
        }
        assert "idx_custody_changes_claim" in indexes
        with db.connect() as conn:
            version = conn.execute("SELECT MAX(version) FROM schema_version")
            assert version.fetchone()[0] == SCHEMA_VERSION == 18

    def test_upgraded_matches_a_fresh_database(self, tmp_path):
        """The upgrade gives the same sbcs columns and custody_changes table
        as a fresh v18 database (column order aside)."""
        upgraded = tmp_path / "upgraded.db"
        _at_v17(upgraded)
        Database(upgraded).initialize()
        fresh = tmp_path / "fresh.db"
        Database(fresh).initialize()

        def shape(path, table):
            return sorted(
                (r[1], r[2], r[3], r[4])  # name, type, notnull, default
                for r in _dump(path, f"PRAGMA table_info({table})")
            )

        def fks(path):
            return sorted(
                (r[2], r[3], r[4], r[6])  # table, from, to, on_delete
                for r in _dump(path, "PRAGMA foreign_key_list(custody_changes)")
            )

        for table in ("sbcs", "custody_changes"):
            assert shape(upgraded, table) == shape(fresh, table)
        assert fks(upgraded) == fks(fresh)
        assert fks(fresh) == [("claims", "claim_id", "id", "CASCADE")]

    def test_migration_runs_twice(self, tmp_path):
        """Another process may have just migrated: re-running is harmless."""
        from labctl.core.database import _migrate_v18_custody

        path = tmp_path / "labctl.db"
        _at_v17(path)
        Database(path).initialize()
        conn = sqlite3.connect(path)
        try:
            _migrate_v18_custody(conn)
            conn.commit()
        finally:
            conn.close()
        columns = [r[1] for r in _dump(path, "PRAGMA table_info(sbcs)")]
        assert columns.count("custody_ack_required") == 1

    def test_without_an_sbcs_table(self, tmp_path):
        """A hand-made database without sbcs still migrates."""
        from labctl.core.database import _migrate_v18_custody

        conn = sqlite3.connect(tmp_path / "bare.db")
        try:
            _migrate_v18_custody(conn)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        finally:
            conn.close()
        assert "custody_changes" in tables

    def test_changes_are_deleted_with_their_claim(self, tmp_path):
        """Pruning a claim (prune_released_claims deletes its row) deletes
        the changes declared under it, and no others."""
        path = tmp_path / "labctl.db"
        _at_v17(path)
        db = Database(path)
        db.initialize()
        _insert_change(db, 1)
        _insert_change(db, 2, "boot")
        db.execute_modify("DELETE FROM claims WHERE id = 1")
        rows = db.execute("SELECT claim_id FROM custody_changes")
        assert [r["claim_id"] for r in rows] == [2]

    def test_constraints(self, tmp_path):
        path = tmp_path / "labctl.db"
        _at_v17(path)
        db = Database(path)
        db.initialize()
        with pytest.raises(sqlite3.IntegrityError):
            _insert_change(db, 1, "bogus")
        with pytest.raises(sqlite3.IntegrityError):  # no such claim
            _insert_change(db, 99, "other")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute_modify("UPDATE sbcs SET custody_ack_required = 2")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute_modify("UPDATE sbcs SET custody_ack_required = NULL")

    def test_category_check_matches_the_enum(self, tmp_path):
        from labctl.core.models import ChangeCategory

        path = tmp_path / "labctl.db"
        Database(path).initialize()
        db = Database(path)
        db.initialize()
        sql = _dump(
            path, "SELECT sql FROM sqlite_master WHERE name = 'custody_changes'"
        )[0][0]
        listed = sql.split("category IN (", 1)[1].split(")", 1)[0]
        values = {v.strip().strip("'") for v in listed.replace("\n", " ").split(",")}
        assert values == {c.value for c in ChangeCategory}

    def test_older_code_refuses_v18(self, tmp_path):
        from labctl.core import database
        from labctl.core.database import SchemaTooNewError

        path = tmp_path / "v18.db"
        Database(path).initialize()
        with patch.object(database, "SCHEMA_VERSION", 17):
            with pytest.raises(SchemaTooNewError):
                Database(path).initialize()


def _normalized_schema(path):
    """Every table, index, trigger and view (sqlite_master type, name,
    table and SQL), comments dropped and whitespace normalized; SQLite's
    own internal objects left out."""

    def norm(sql):
        if sql is None:  # an automatic index has no SQL
            return None
        sql = re.sub(r"--[^\n]*", "", sql)
        # ALTER TABLE ADD COLUMN leaves "REAL , x" where a fresh CREATE
        # has "REAL, x", and a fresh CREATE ends "x )" where it ends "x)".
        sql = re.sub(r"\s*([,()])\s*", r"\1", sql)
        return re.sub(r"\s+", " ", sql).strip()

    return sorted(
        (type_, name, table, norm(sql))
        for type_, name, table, sql in _dump(
            path,
            "SELECT type, name, tbl_name, sql FROM sqlite_master"
            " WHERE name NOT LIKE 'sqlite_%'",
        )
    )


class TestUpgradedIsV18:
    """#86 review 4: an upgraded v17 database is a v18 database."""

    def test_every_table_and_index_matches_a_fresh_database(self, tmp_path):
        upgraded = tmp_path / "upgraded.db"
        _at_v17(upgraded)
        Database(upgraded).initialize()
        fresh = tmp_path / "fresh.db"
        Database(fresh).initialize()
        got, want = _normalized_schema(upgraded), _normalized_schema(fresh)
        assert [r[:3] for r in got] == [r[:3] for r in want]
        assert got == want
        names = {r[1] for r in want}
        assert {"custody_changes", "idx_custody_changes_claim"} <= names

    def test_record_change_on_a_claim_open_before_the_upgrade(self, tmp_path):
        from labctl.core.manager import ResourceManager

        path = tmp_path / "labctl.db"
        _at_v17(path)  # claim 2: jetson, open, session cli-john@lab
        db = Database(path)
        db.initialize()
        manager = ResourceManager(db)
        change = manager.record_change(
            "jetson", "cli-john@lab", "boot", "BootOrder 0001", "efibootmgr -o 0"
        )
        assert (change.claim_id, change.category) == (2, "boot")
        assert _dump(
            path,
            "SELECT claim_id, category, description, revert_hint"
            " FROM custody_changes",
        ) == [(2, "boot", "BootOrder 0001", "efibootmgr -o 0")]
        claim = manager.get_active_claim("jetson")
        assert claim is not None and claim.id == 2
        assert claim.custody_id == "cli:john"
