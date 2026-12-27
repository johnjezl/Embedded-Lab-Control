"""Unit tests for database module."""

import sqlite3
import threading
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from labctl.core import timeutil
from labctl.core.database import (
    DEFAULT_TIMEOUT_SECONDS,
    SCHEMA_VERSION,
    Database,
    get_database,
)
from labctl.core.manager import ResourceManager
from tests.unit.test_custody import MCP_A, _act, _claim, _custody, _release

SCHEMA_V15 = Path(__file__).resolve().parents[1] / "fixtures" / "schema_v15.sql"


def _v15_database(path: Path) -> Path:
    """A database at ``path`` as the v15 code created it
    (tests/fixtures/schema_v15.sql, dumped from commit 033ecfc), not yet
    upgraded."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V15.read_text())
    conn.close()
    return path


class TestDatabase:
    """Tests for Database class."""

    def test_initialize_creates_tables(self, tmp_path):
        """Test that initialize creates all required tables."""
        db_path = tmp_path / "test.db"
        db = Database(db_path)
        db.initialize()

        # Check tables exist
        tables = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        table_names = [row["name"] for row in tables]

        assert "sbcs" in table_names
        assert "serial_ports" in table_names
        assert "network_addresses" in table_names
        assert "power_plugs" in table_names
        assert "status_log" in table_names
        assert "audit_log" in table_names
        assert "schema_version" in table_names
        assert "claims" in table_names
        assert "claim_requests" in table_names

    def test_schema_version_recorded(self, tmp_path):
        """Test that schema version is recorded."""
        db_path = tmp_path / "test.db"
        db = Database(db_path)
        db.initialize()

        row = db.execute_one("SELECT MAX(version) as v FROM schema_version")
        assert row["v"] == SCHEMA_VERSION

    def test_execute_insert_returns_id(self, tmp_path):
        """Test execute_insert returns last row ID."""
        db_path = tmp_path / "test.db"
        db = get_database(db_path)

        sbc_id = db.execute_insert("INSERT INTO sbcs (name) VALUES (?)", ("test-sbc",))
        assert sbc_id == 1

        sbc_id2 = db.execute_insert(
            "INSERT INTO sbcs (name) VALUES (?)", ("test-sbc-2",)
        )
        assert sbc_id2 == 2

    def test_execute_one_returns_row(self, tmp_path):
        """Test execute_one returns single row."""
        db_path = tmp_path / "test.db"
        db = get_database(db_path)

        db.execute_insert(
            "INSERT INTO sbcs (name, project) VALUES (?, ?)", ("sbc1", "proj1")
        )

        row = db.execute_one("SELECT * FROM sbcs WHERE name = ?", ("sbc1",))
        assert row is not None
        assert row["name"] == "sbc1"
        assert row["project"] == "proj1"

    def test_execute_one_returns_none_for_missing(self, tmp_path):
        """Test execute_one returns None for missing row."""
        db_path = tmp_path / "test.db"
        db = get_database(db_path)

        row = db.execute_one("SELECT * FROM sbcs WHERE name = ?", ("nonexistent",))
        assert row is None

    def test_execute_modify_returns_count(self, tmp_path):
        """Test execute_modify returns affected row count."""
        db_path = tmp_path / "test.db"
        db = get_database(db_path)

        db.execute_insert("INSERT INTO sbcs (name) VALUES (?)", ("sbc1",))
        db.execute_insert("INSERT INTO sbcs (name) VALUES (?)", ("sbc2",))

        count = db.execute_modify("DELETE FROM sbcs WHERE name = ?", ("sbc1",))
        assert count == 1

        count = db.execute_modify("DELETE FROM sbcs")
        assert count == 1  # Only sbc2 left

    def test_foreign_keys_enabled(self, tmp_path):
        """Test foreign keys are enforced."""
        db_path = tmp_path / "test.db"
        db = get_database(db_path)

        # Try to insert serial port with non-existent SBC ID
        with pytest.raises(Exception):
            sql = (
                "INSERT INTO serial_ports (sbc_id, port_type, device_path) "
                "VALUES (?, ?, ?)"
            )
            db.execute_insert(sql, (999, "console", "/dev/test"))

    def test_creates_parent_directory(self, tmp_path):
        """Test database creates parent directory if needed."""
        db_path = tmp_path / "subdir" / "nested" / "test.db"
        db = Database(db_path)
        db.initialize()

        assert db_path.exists()

    def test_schema_v2_creates_serial_devices_table(self, tmp_path):
        """Test that schema v2 creates the serial_devices table with correct columns."""
        db_path = tmp_path / "test.db"
        db = get_database(db_path)

        # Verify serial_devices table exists
        tables = db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='serial_devices'"
        )
        assert len(tables) == 1

        # Verify columns on serial_devices
        cols = db.execute("PRAGMA table_info(serial_devices)")
        col_names = [row["name"] for row in cols]
        assert "id" in col_names
        assert "name" in col_names
        assert "usb_path" in col_names
        assert "vendor" in col_names
        assert "model" in col_names
        assert "serial_number" in col_names
        assert "created_at" in col_names

    def test_schema_v2_serial_ports_has_alias_and_device_id(self, tmp_path):
        """Test that serial_ports table has alias and serial_device_id columns."""
        db_path = tmp_path / "test.db"
        db = get_database(db_path)

        cols = db.execute("PRAGMA table_info(serial_ports)")
        col_names = [row["name"] for row in cols]
        assert "alias" in col_names
        assert "serial_device_id" in col_names

    def test_migration_v1_to_v2(self, tmp_path):
        """Test migration from schema v1 to v2 adds serial_devices and new columns."""
        import sqlite3

        db_path = tmp_path / "test_migrate.db"

        # Manually create a v1-like database
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE schema_version (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE sbcs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                project TEXT,
                description TEXT,
                ssh_user TEXT DEFAULT 'root',
                status TEXT DEFAULT 'unknown',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE serial_ports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER NOT NULL,
                port_type TEXT NOT NULL,
                device_path TEXT NOT NULL,
                tcp_port INTEGER,
                baud_rate INTEGER DEFAULT 115200,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
                UNIQUE (sbc_id, port_type)
            );

            CREATE TABLE network_addresses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER NOT NULL,
                address_type TEXT NOT NULL,
                ip_address TEXT NOT NULL,
                mac_address TEXT,
                hostname TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
                UNIQUE (sbc_id, address_type)
            );

            CREATE TABLE power_plugs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER UNIQUE NOT NULL,
                plug_type TEXT NOT NULL,
                address TEXT NOT NULL,
                plug_index INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
            );

            CREATE TABLE status_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                details TEXT,
                logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
            );

            CREATE TABLE audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id INTEGER,
                entity_name TEXT,
                details TEXT,
                logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            INSERT INTO schema_version (version) VALUES (1);
        """)
        conn.commit()
        conn.close()

        # Now open with Database which should trigger migration
        db = Database(db_path)
        db.initialize()

        # Verify serial_devices table was created
        tables = db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='serial_devices'"
        )
        assert len(tables) == 1

        # Verify alias and serial_device_id columns were added to serial_ports
        cols = db.execute("PRAGMA table_info(serial_ports)")
        col_names = [row["name"] for row in cols]
        assert "alias" in col_names
        assert "serial_device_id" in col_names

        # Verify schema version was bumped to latest
        from labctl.core.database import SCHEMA_VERSION

        row = db.execute_one("SELECT MAX(version) as v FROM schema_version")
        assert row["v"] == SCHEMA_VERSION

    def test_migration_v1_to_v2_preserves_existing_data(self, tmp_path):
        """Test that v1->v2 migration does not lose existing serial_ports data."""
        import sqlite3

        db_path = tmp_path / "test_preserve.db"

        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE schema_version (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE sbcs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                project TEXT,
                description TEXT,
                ssh_user TEXT DEFAULT 'root',
                status TEXT DEFAULT 'unknown',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE serial_ports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER NOT NULL,
                port_type TEXT NOT NULL,
                device_path TEXT NOT NULL,
                tcp_port INTEGER,
                baud_rate INTEGER DEFAULT 115200,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
                UNIQUE (sbc_id, port_type)
            );

            CREATE TABLE network_addresses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER NOT NULL,
                address_type TEXT NOT NULL,
                ip_address TEXT NOT NULL,
                mac_address TEXT,
                hostname TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
                UNIQUE (sbc_id, address_type)
            );

            CREATE TABLE power_plugs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER UNIQUE NOT NULL,
                plug_type TEXT NOT NULL,
                address TEXT NOT NULL,
                plug_index INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
            );

            CREATE TABLE status_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                details TEXT,
                logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
            );

            CREATE TABLE audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id INTEGER,
                entity_name TEXT,
                details TEXT,
                logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            INSERT INTO schema_version (version) VALUES (1);
            INSERT INTO sbcs (name) VALUES ('existing-sbc');
            INSERT INTO serial_ports (sbc_id, port_type, device_path, tcp_port, baud_rate)
                VALUES (1, 'console', '/dev/ttyUSB0', 4000, 115200);
        """)  # noqa: E501
        conn.commit()
        conn.close()

        # Run migration
        db = Database(db_path)
        db.initialize()

        # Existing data should still be present
        row = db.execute_one("SELECT * FROM serial_ports WHERE sbc_id = 1")
        assert row is not None
        assert row["device_path"] == "/dev/ttyUSB0"
        assert row["tcp_port"] == 4000
        # New columns should be NULL for existing rows
        assert row["alias"] is None
        assert row["serial_device_id"] is None

    def test_schema_v3_creates_sdwire_tables(self, tmp_path):
        """Test that schema v3 creates sdwire_devices and sdwire_assignments tables."""
        db_path = tmp_path / "test.db"
        db = get_database(db_path)

        # Check sdwire_devices table
        rows = db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='sdwire_devices'"
        )
        assert len(rows) == 1

        # Check columns
        cols = db.execute("PRAGMA table_info(sdwire_devices)")
        col_names = [c["name"] for c in cols]
        assert "name" in col_names
        assert "serial_number" in col_names
        assert "device_type" in col_names

        # Check sdwire_assignments table
        rows = db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='sdwire_assignments'"
        )
        assert len(rows) == 1

        cols = db.execute("PRAGMA table_info(sdwire_assignments)")
        col_names = [c["name"] for c in cols]
        assert "sbc_id" in col_names
        assert "sdwire_device_id" in col_names

    def test_migration_v2_to_v3(self, tmp_path):
        """Test migration from v2 to v3 creates SDWire tables."""
        import sqlite3

        db_path = tmp_path / "test_v2_to_v3.db"

        # Create a v2 database (has serial_devices but no sdwire tables)
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE schema_version (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE sbcs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                project TEXT, description TEXT,
                ssh_user TEXT DEFAULT 'root',
                status TEXT DEFAULT 'unknown',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE serial_devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                usb_path TEXT UNIQUE NOT NULL,
                vendor TEXT, model TEXT, serial_number TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE serial_ports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER NOT NULL,
                port_type TEXT NOT NULL,
                device_path TEXT NOT NULL,
                tcp_port INTEGER,
                baud_rate INTEGER DEFAULT 115200,
                alias TEXT,
                serial_device_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
                UNIQUE (sbc_id, port_type)
            );
            CREATE TABLE network_addresses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER NOT NULL,
                address_type TEXT NOT NULL,
                ip_address TEXT NOT NULL,
                mac_address TEXT, hostname TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
                UNIQUE (sbc_id, address_type)
            );
            CREATE TABLE power_plugs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER UNIQUE NOT NULL,
                plug_type TEXT NOT NULL,
                address TEXT NOT NULL,
                plug_index INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
            );
            CREATE TABLE status_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sbc_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                details TEXT,
                logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
            );
            CREATE TABLE audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id INTEGER, entity_name TEXT, details TEXT,
                logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            INSERT INTO schema_version (version) VALUES (2);
        """)
        conn.commit()
        conn.close()

        # Run migration
        db = Database(db_path)
        db.initialize()

        # SDWire tables should now exist
        rows = db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='sdwire_devices'"
        )
        assert len(rows) == 1

        rows = db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='sdwire_assignments'"
        )
        assert len(rows) == 1

        # Schema version should be current
        from labctl.core.database import SCHEMA_VERSION

        row = db.execute_one("SELECT MAX(version) as v FROM schema_version")
        assert row["v"] == SCHEMA_VERSION

    def test_schema_v4_creates_claim_tables(self, tmp_path):
        """Fresh init creates claims and claim_requests tables with expected columns."""
        db_path = tmp_path / "test.db"
        db = get_database(db_path)

        cols = db.execute("PRAGMA table_info(claims)")
        col_names = {c["name"] for c in cols}
        required = {
            "sbc_id",
            "agent_name",
            "session_id",
            "session_kind",
            "reason",
            "context_json",
            "acquired_at",
            "duration_seconds",
            "last_activity",
            "expires_at",
            "renewal_count",
            "released_at",
            "release_reason",
            "released_by",
        }
        assert required.issubset(col_names)

        cols = db.execute("PRAGMA table_info(claim_requests)")
        col_names = {c["name"] for c in cols}
        assert {
            "claim_id",
            "requested_by",
            "reason",
            "requested_at",
            "acknowledged",
        }.issubset(col_names)

    def test_schema_v4_partial_unique_index_allows_multiple_released(self, tmp_path):
        """Released claims can repeat per SBC; only active ones are constrained."""
        db_path = tmp_path / "test.db"
        db = get_database(db_path)

        db.execute_insert("INSERT INTO sbcs (name) VALUES (?)", ("sbc1",))
        # Three released claims on the same SBC — all allowed
        for _ in range(3):
            db.execute_insert(
                """
                INSERT INTO claims
                  (sbc_id, agent_name, session_id, session_kind, reason,
                   duration_seconds, expires_at, released_at, release_reason)
                VALUES (1, 'a', 's', 'cli', 'r', 60, CURRENT_TIMESTAMP,
                        CURRENT_TIMESTAMP, 'released')
                """,
            )

        # One active claim is fine
        db.execute_insert(
            """
            INSERT INTO claims
              (sbc_id, agent_name, session_id, session_kind, reason,
               duration_seconds, expires_at)
            VALUES (1, 'a', 's', 'cli', 'r', 60, CURRENT_TIMESTAMP)
            """,
        )

        # A second active claim on the same SBC must fail
        with pytest.raises(Exception):
            db.execute_insert(
                """
                INSERT INTO claims
                  (sbc_id, agent_name, session_id, session_kind, reason,
                   duration_seconds, expires_at)
                VALUES (1, 'b', 't', 'cli', 'r', 60, CURRENT_TIMESTAMP)
                """,
            )

    def test_migration_v3_to_v4(self, tmp_path):
        """v3 -> v4 adds claim tables without disturbing existing data."""
        import sqlite3

        db_path = tmp_path / "test_v3_to_v4.db"

        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE schema_version (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE sbcs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                project TEXT, description TEXT,
                ssh_user TEXT DEFAULT 'root',
                status TEXT DEFAULT 'unknown',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO schema_version (version) VALUES (3);
            INSERT INTO sbcs (name) VALUES ('pre-existing');
        """)
        conn.commit()
        conn.close()

        db = Database(db_path)
        db.initialize()

        # Claims tables now exist
        rows = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='claims'"
        )
        assert len(rows) == 1
        rows = db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='claim_requests'"
        )
        assert len(rows) == 1

        # Partial unique index is in place
        rows = db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='index' AND name='idx_claims_active_sbc'"
        )
        assert len(rows) == 1

        # Existing data preserved
        row = db.execute_one("SELECT name FROM sbcs WHERE name = 'pre-existing'")
        assert row is not None

        row = db.execute_one("SELECT MAX(version) as v FROM schema_version")
        assert row["v"] == SCHEMA_VERSION


class TestMigrationV11:
    """A pre-release v10 (from test runs that reached a lab host's real
    database) had an images table without file_id; v11 adds it."""

    def _at_v10(self, path, *, pre_release):
        Database(path).initialize()
        conn = sqlite3.connect(path)
        if pre_release:
            conn.executescript("""
                DROP TABLE images;
                CREATE TABLE images (
                    name TEXT PRIMARY KEY,
                    uploaded_by TEXT,
                    size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    uploaded_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """)
        conn.executescript("""
            INSERT INTO images (name, uploaded_by, size, sha256)
                VALUES ('old.img', 'bot', 3, 'abc');
            DELETE FROM schema_version;
            INSERT INTO schema_version (version) VALUES (10);
            """)
        conn.commit()
        conn.close()

    def _upgrade(self, path):
        db = Database(path)
        db.initialize()
        with db.connect() as conn:
            columns = [r[1] for r in conn.execute("PRAGMA table_info(images)")]
            rows = [
                tuple(r)
                for r in conn.execute("SELECT name, uploaded_by, file_id FROM images")
            ]
            version = conn.execute("SELECT MAX(version) FROM schema_version")
            return columns, rows, version.fetchone()[0]

    def test_pre_release_v10_gets_file_id(self, tmp_path):
        path = tmp_path / "labctl.db"
        self._at_v10(path, pre_release=True)
        columns, rows, version = self._upgrade(path)
        assert "file_id" in columns
        assert rows == [("old.img", "bot", None)]
        assert version == SCHEMA_VERSION

    def test_v10_without_images_table_gets_one(self, tmp_path):
        path = tmp_path / "labctl.db"
        self._at_v10(path, pre_release=False)
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE images")
        conn.commit()
        conn.close()
        columns, rows, version = self._upgrade(path)
        assert "file_id" in columns
        assert rows == []
        assert version == SCHEMA_VERSION

    def test_released_v10_unchanged(self, tmp_path):
        # Also the path a second process starting at the same time takes:
        # the column is already there.
        path = tmp_path / "labctl.db"
        self._at_v10(path, pre_release=False)
        with closing(sqlite3.connect(path)) as conn:
            before = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'images'"
            ).fetchone()
        columns, rows, version = self._upgrade(path)
        with closing(sqlite3.connect(path)) as conn:
            after = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'images'"
            ).fetchone()
        assert before == after
        assert columns.count("file_id") == 1
        assert rows == [("old.img", "bot", None)]
        assert version == SCHEMA_VERSION


class TestMigrationV12:
    """v12 indexes status_log(logged_at), which the monitor's age-based
    pruning (health.status_retention_days) filters on."""

    def _index_names(self, path):
        conn = sqlite3.connect(path)
        try:
            return {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master"
                    " WHERE type = 'index' AND tbl_name = 'status_log'"
                )
            }
        finally:
            conn.close()

    def test_fresh_database_has_index(self, tmp_path):
        path = tmp_path / "labctl.db"
        Database(path).initialize()
        assert "idx_status_log_logged_at" in self._index_names(path)

    def test_v11_upgraded(self, tmp_path):
        path = tmp_path / "labctl.db"
        Database(path).initialize()
        conn = sqlite3.connect(path)
        conn.executescript("""
            DROP INDEX idx_status_log_logged_at;
            INSERT INTO sbcs (name) VALUES ('pi');
            INSERT INTO status_log (sbc_id, status) VALUES (1, 'online');
            DELETE FROM schema_version;
            INSERT INTO schema_version (version) VALUES (11);
            """)
        conn.commit()
        conn.close()
        assert "idx_status_log_logged_at" not in self._index_names(path)

        db = Database(path)
        db.initialize()
        assert "idx_status_log_logged_at" in self._index_names(path)
        with db.connect() as conn:
            version = conn.execute("SELECT MAX(version) FROM schema_version")
            assert version.fetchone()[0] == SCHEMA_VERSION
            assert conn.execute("SELECT COUNT(*) FROM status_log").fetchone()[0] == 1

    def test_pruning_query_uses_index(self, tmp_path):
        path = tmp_path / "labctl.db"
        Database(path).initialize()
        conn = sqlite3.connect(path)
        plan = " ".join(
            str(r[-1])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM status_log"
                " WHERE logged_at < datetime('now', '-30 days')"
            )
        )
        conn.close()
        assert "idx_status_log_logged_at" in plan


class TestConcurrency:
    """Concurrency settings — WAL mode, busy_timeout, initialize caching.

    These are the fix for the transient ``database is locked`` errors
    seen under multi-process load. See database.py module docstring.
    """

    def test_wal_mode_applied_on_init(self, tmp_path):
        """initialize() switches the journal mode to WAL."""
        db_path = tmp_path / "wal.db"
        db = Database(db_path)
        db.initialize()
        mode = db.execute_one("PRAGMA journal_mode")
        assert mode[0].lower() == "wal"

    def test_synchronous_normal_applied_on_init(self, tmp_path):
        """initialize() sets synchronous=NORMAL (the WAL-safe pairing)."""
        db_path = tmp_path / "sync.db"
        db = Database(db_path)
        db.initialize()
        # PRAGMA synchronous returns 0=OFF, 1=NORMAL, 2=FULL, 3=EXTRA
        result = db.execute_one("PRAGMA synchronous")
        assert result[0] == 1, f"expected synchronous=NORMAL (1), got {result[0]}"

    def test_busy_timeout_applied_per_connection(self, tmp_path):
        """Every connect() sets busy_timeout to match timeout_seconds."""
        db_path = tmp_path / "bt.db"
        db = Database(db_path, timeout_seconds=7.5)
        db.initialize()
        with db.connect() as conn:
            row = conn.execute("PRAGMA busy_timeout").fetchone()
            assert row[0] == 7500  # milliseconds

    def test_default_timeout_is_ten_seconds(self):
        """Sanity-check the module-level default the config inherits."""
        assert DEFAULT_TIMEOUT_SECONDS == 10.0

    def test_initialize_is_cached_per_instance(self, tmp_path):
        """Repeated initialize() calls on one instance do no further DB work.

        The second call must not re-run the sqlite_master probe, since
        that's the lock-acquisition surface we're trying to shrink.
        """
        db_path = tmp_path / "cache.db"
        db = Database(db_path)
        db.initialize()
        assert db._initialized is True

        # Patch connect to detect any further DB access during a second
        # initialize(). If the cache is honored, connect() is not called.
        called = []
        original_connect = db.connect

        def watch():
            called.append(1)
            return original_connect()

        db.connect = watch  # type: ignore[assignment]
        db.initialize()
        assert (
            called == []
        ), "second initialize() opened a connection — cache not honored"

    def test_reset_initialized_re_runs(self, tmp_path):
        """_reset_initialized lets tests force a fresh initialize."""
        db_path = tmp_path / "reset.db"
        db = Database(db_path)
        db.initialize()
        db._reset_initialized()
        assert db._initialized is False
        db.initialize()  # must not raise
        assert db._initialized is True

    def test_writer_can_commit_during_concurrent_read(self, tmp_path):
        """WAL-specific property: a writer can COMMIT while another
        connection holds an open read transaction.

        In rollback-journal mode the writer's COMMIT must upgrade from
        RESERVED to EXCLUSIVE, which blocks until every SHARED lock
        drops — so a concurrent reader holding a transaction would
        force the writer to wait for the reader's busy_timeout. With
        the timeouts set to 100ms here, a regression to rollback mode
        would surface as ``OperationalError: database is locked`` on
        the writer's commit; with WAL it just succeeds.
        """
        db_path = tmp_path / "wal_commit.db"
        db = get_database(db_path)
        db.execute_insert("INSERT INTO sbcs (name) VALUES (?)", ("baseline",))

        reader_holding = threading.Event()
        reader_release = threading.Event()
        writer_done = threading.Event()
        writer_error: list = []

        def reader():
            # Open a deferred transaction and hold a read lock on the file.
            conn = sqlite3.connect(str(db_path), timeout=0.1)
            try:
                conn.execute("BEGIN")
                conn.execute(
                    "SELECT name FROM sbcs WHERE name=?",
                    ("baseline",),
                ).fetchone()
                reader_holding.set()
                reader_release.wait(timeout=10.0)
                conn.rollback()
            finally:
                conn.close()

        def writer():
            reader_holding.wait(timeout=5.0)
            conn = sqlite3.connect(str(db_path), timeout=0.1)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO sbcs (name) VALUES (?)", ("writer-2",))
                # The COMMIT is the WAL-discriminating step: in
                # rollback mode this raises within 100ms (busy_timeout
                # set on the connect). With WAL it returns immediately.
                conn.commit()
            except sqlite3.OperationalError as e:
                writer_error.append(str(e))
            finally:
                conn.close()
            writer_done.set()

        rt = threading.Thread(target=reader)
        wt = threading.Thread(target=writer)
        rt.start()
        wt.start()
        try:
            assert writer_done.wait(
                timeout=5.0
            ), "writer never finished — coordination event missed"
            assert writer_error == [], (
                f"writer.commit() raised {writer_error!r} — WAL probably "
                "not in effect; rollback-mode commit blocked on the "
                "reader's SHARED lock"
            )
        finally:
            reader_release.set()
            rt.join(timeout=5.0)
            wt.join(timeout=5.0)

        # Sanity: the writer's insert actually committed.
        assert (
            db.execute_one("SELECT name FROM sbcs WHERE name=?", ("writer-2",))
            is not None
        )

    def test_get_database_threads_timeout(self, tmp_path):
        """get_database forwards timeout_seconds to the Database it builds."""
        db_path = tmp_path / "thread.db"
        db = get_database(db_path, timeout_seconds=3.0)
        assert db.timeout_seconds == 3.0

    def test_schema_version_insert_is_idempotent(self, tmp_path):
        """A second fresh-DB bootstrap against the same path must not
        raise a UNIQUE-constraint error.

        This simulates the cross-process race where two fresh
        ``initialize()`` calls interleave between the sqlite_master
        probe and the schema_version INSERT. ``INSERT OR IGNORE`` is
        what keeps this clean.
        """
        db_path = tmp_path / "race.db"
        db1 = Database(db_path)
        db1.initialize()

        # A second Database instance with the same path, forced to
        # re-run its fresh-DB code path even though the file now exists.
        db2 = Database(db_path)
        # Drop the schema_version row but leave the table, simulating
        # a half-finished bootstrap by a sibling process.
        with db2.connect() as conn:
            conn.execute("DELETE FROM schema_version")
        # Manually invoke initialize's bootstrap-INSERT path. Without
        # OR IGNORE this would still pass (table was dropped to empty),
        # so also re-run with the row present to assert no constraint
        # violation.
        db2._reset_initialized()
        db2.initialize()
        with db2.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO schema_version (version) VALUES (?)",
                (SCHEMA_VERSION,),
            )
            row = conn.execute(
                "SELECT COUNT(*) FROM schema_version WHERE version=?",
                (SCHEMA_VERSION,),
            ).fetchone()
        assert row[0] == 1, "schema_version row should be present exactly once"

    def test_connect_tolerates_readonly_connection(self, tmp_path, monkeypatch):
        """Regression: after the WAL switch, a connection against a
        read-only DB used to fail at ``PRAGMA synchronous=NORMAL``
        with ``attempt to write a readonly database`` — breaking any
        unprivileged caller (e.g. a user outside the ``labctl`` group
        running ``labctl serial send``). Pragmas are now best-effort
        so reads still work.

        We simulate the production scenario by monkey-patching
        ``sqlite3.connect`` to open the file via the ``mode=ro`` URI.
        SQLite's auto-downgrade-on-EACCES path produces the same
        connection-marked-readonly state; URI is just a deterministic
        way to reach it from a test.
        """
        # Create + populate the DB while the file is writable.
        db_path = tmp_path / "ro.db"
        db = get_database(db_path)
        db.execute_insert("INSERT INTO sbcs (name) VALUES (?)", ("ro-test",))

        real_connect = sqlite3.connect

        def ro_connect(target, *args, **kwargs):
            # Force read-only via URI regardless of the path argument.
            return real_connect(f"file:{target}?mode=ro", *args, uri=True, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", ro_connect)

        ro = Database(db_path)
        # connect() must not raise; SELECT must succeed despite the
        # pragmas failing to apply.
        row = ro.execute_one("SELECT name FROM sbcs WHERE name=?", ("ro-test",))
        assert row is not None
        assert row["name"] == "ro-test"

    def test_init_lock_is_reentrant(self):
        """_init_lock is an RLock so a callback into initialize() while
        the lock is held wouldn't self-deadlock. Verified by acquiring
        the lock twice from the same thread without timing out."""
        db = Database(__file__)  # path irrelevant; we only touch the lock
        # If this were a plain Lock, the second acquire would block.
        assert db._init_lock.acquire(timeout=0.1)
        try:
            assert db._init_lock.acquire(timeout=0.1)
            db._init_lock.release()
        finally:
            db._init_lock.release()


class TestMigrationV16:
    """v16 (#84): custody identity and release statements on claims,
    backfilled so existing history keeps continuity under the default
    rule."""

    COLUMNS = (
        "custody_id",
        "release_summary",
        "release_functional_state",
        "release_functional",
        "release_fingerprint",
        "release_observed",
    )

    # session_id, kind, owner, released_at, release_reason
    V15_CLAIMS = [
        ("mcp-stdio:10-1", "mcp-stdio", None, "2026-11-01 00:00:00", "released"),
        ("mcp-http:11-1:alice", "mcp-http", "alice", "2026-11-02 00:00:00", "expired"),
        ("mcp-http:12-1", "mcp-http", None, "2026-11-03 00:00:00", "session-lost"),
        ("cli-john@lab", "cli", None, "2026-11-04 00:00:00", "released"),
        ("web:bob", "web", "bob", "2026-11-05 00:00:00", "force-released"),
        ("web:anonymous", "web", None, "2026-11-06 00:00:00", "released"),
        ("cli-weird", "cli", None, None, None),  # active, odd session ID
    ]

    def _claims_columns(self, path):
        conn = sqlite3.connect(path)
        try:
            return [r[1] for r in conn.execute("PRAGMA table_info(claims)")]
        finally:
            conn.close()

    def _indexes(self, path):
        conn = sqlite3.connect(path)
        try:
            return {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                    " AND tbl_name = 'claims'"
                )
            }
        finally:
            conn.close()

    def _at_v15(self, path):
        """A v15 database (_v15_database) with claims of every session
        kind."""
        _v15_database(path)
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO sbcs (name) VALUES ('pi')")
        for session, kind, owner, released_at, reason in self.V15_CLAIMS:
            conn.execute(
                "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
                " owner, reason, duration_seconds, expires_at, released_at,"
                " release_reason)"
                " VALUES (1, 'a', ?, ?, ?, 'r', 60, '2999-01-01 00:00:00', ?, ?)",
                (session, kind, owner, released_at, reason),
            )
        conn.commit()
        conn.close()

    def _rows(self, path):
        conn = sqlite3.connect(path)
        try:
            return [
                tuple(r)
                for r in conn.execute(
                    "SELECT session_id, custody_id, release_functional,"
                    " release_summary, release_fingerprint, release_observed"
                    " FROM claims ORDER BY id"
                )
            ]
        finally:
            conn.close()

    def test_fresh_database_has_the_columns_and_index(self, tmp_path):
        path = tmp_path / "labctl.db"
        Database(path).initialize()
        columns = self._claims_columns(path)
        for column in self.COLUMNS:
            assert column in columns
        assert "idx_claims_custody" in self._indexes(path)

    def test_v15_upgraded_with_backfill(self, tmp_path):
        path = tmp_path / "labctl.db"
        self._at_v15(path)
        db = Database(path)
        db.initialize()
        assert self._rows(path) == [
            ("mcp-stdio:10-1", "mcp-stdio:10-1", "unknown", None, None, None),
            ("mcp-http:11-1:alice", "mcp-http:11-1:alice", None, None, None, None),
            ("mcp-http:12-1", "mcp-http:12-1", None, None, None, None),
            ("cli-john@lab", "cli:john", "unknown", None, None, None),
            ("web:bob", "api:bob", None, None, None, None),
            ("web:anonymous", "api:anonymous", "unknown", None, None, None),
            ("cli-weird", "cli-weird", None, None, None, None),
        ]
        assert "idx_claims_custody" in self._indexes(path)
        with db.connect() as conn:
            version = conn.execute("SELECT MAX(version) FROM schema_version")
            assert version.fetchone()[0] == SCHEMA_VERSION

    def test_backfill_gives_the_default_rule_continuity(self, tmp_path):
        """A CLI user's pre-v16 claim is their custody under the default
        rule, so their first claim after the upgrade has a baseline."""
        from labctl.core import audit
        from labctl.core.manager import ResourceManager

        path = tmp_path / "labctl.db"
        self._at_v15(path)
        m = ResourceManager(get_database(path))
        m.db.execute_modify(
            "UPDATE claims SET released_at = datetime('now'),"
            " release_reason = 'released' WHERE session_id = 'cli-weird'"
        )
        with audit.activity_context("cli:john", "cli"):
            claim = m.claim_sbc("pi", "john", "cli-john@lab", "cli", 60, "r")
        assert claim.custody_id == "cli:john"
        block = m.get_custody("pi", "cli:john", full=True)
        assert block["baseline"] == "2026-11-04T00:00:00.000000Z"

    def test_rerun_is_a_no_op(self, tmp_path):
        from labctl.core.database import _migrate_v16_custody

        path = tmp_path / "labctl.db"
        self._at_v15(path)
        Database(path).initialize()
        conn = sqlite3.connect(path)
        conn.execute(
            "UPDATE claims SET custody_id = 'chosen' WHERE session_id = 'web:bob'"
        )
        conn.commit()
        before = self._rows(path)
        schema = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'claims'"
        ).fetchone()
        _migrate_v16_custody(conn)  # as a second process starting would
        conn.commit()
        assert (
            conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'claims'"
            ).fetchone()
            == schema
        )
        conn.close()
        assert self._rows(path) == before
        assert self._claims_columns(path).count("custody_id") == 1

    def test_database_without_a_claims_table(self, tmp_path):
        path = tmp_path / "labctl.db"
        Database(path).initialize()
        conn = sqlite3.connect(path)
        conn.executescript("""
            DROP TABLE claim_requests;
            DROP TABLE claims;
            DELETE FROM schema_version;
            INSERT INTO schema_version (version) VALUES (15);
            """)
        conn.commit()
        conn.close()
        db = Database(path)
        db.initialize()
        with db.connect() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'claims'"
                ).fetchone()
                is None
            )
            version = conn.execute("SELECT MAX(version) FROM schema_version")
            assert version.fetchone()[0] == SCHEMA_VERSION

    def test_hand_made_table_missing_columns(self, tmp_path):
        """A claims table without session_kind or sbc_id: the columns are
        added; the backfill and the index that need the missing ones are
        skipped."""
        path = tmp_path / "labctl.db"
        Database(path).initialize()
        conn = sqlite3.connect(path)
        conn.executescript("""
            DROP TABLE claim_requests;
            DROP TABLE claims;
            CREATE TABLE claims (id INTEGER PRIMARY KEY, session_id TEXT,
                                 release_reason TEXT);
            INSERT INTO claims (session_id, release_reason)
                VALUES ('s', 'released');
            DELETE FROM schema_version;
            INSERT INTO schema_version (version) VALUES (15);
            """)
        conn.commit()
        conn.close()
        Database(path).initialize()
        columns = self._claims_columns(path)
        for column in self.COLUMNS:
            assert column in columns
        assert "idx_claims_custody" not in self._indexes(path)
        conn = sqlite3.connect(path)
        row = conn.execute("SELECT custody_id, release_functional FROM claims")
        assert row.fetchone() == (None, "unknown")
        conn.close()

    def test_some_columns_already_there(self, tmp_path):
        """Some v16 columns present (another process, a pre-release build):
        the rest are added and only NULLs are backfilled."""
        path = tmp_path / "labctl.db"
        self._at_v15(path)
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE claims ADD COLUMN custody_id TEXT")
        conn.execute(
            "UPDATE claims SET custody_id = 'kept' WHERE session_id = 'web:bob'"
        )
        conn.commit()
        conn.close()
        Database(path).initialize()
        rows = {r[0]: r[1] for r in self._rows(path)}
        assert rows["web:bob"] == "kept"
        assert rows["cli-john@lab"] == "cli:john"
        for column in self.COLUMNS:
            assert column in self._claims_columns(path)

    def test_fixture_is_schema_v15(self, tmp_path):
        path = _v15_database(tmp_path / "v15.db")
        conn = sqlite3.connect(path)
        try:
            (version,) = conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()
            columns = {r[1] for r in conn.execute("PRAGMA table_info(claims)")}
        finally:
            conn.close()
        assert version == 15
        assert "custody_id" not in columns

    def test_check_constraint_after_the_upgrade(self, tmp_path, clock):
        from labctl.core.manager import ResourceManager

        m = ResourceManager(get_database(_v15_database(tmp_path / "v15.db")))
        m.create_sbc(name="pi")
        m.claim_sbc("pi", "a", "mcp-stdio:1-1", "mcp-stdio", 60, "r")
        with pytest.raises(sqlite3.IntegrityError):
            with m.db.connect() as conn:
                conn.execute("UPDATE claims SET release_functional = 'maybe'")
        with pytest.raises(sqlite3.IntegrityError):
            m.db.execute_insert(
                "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
                " reason, duration_seconds, expires_at, release_functional)"
                " VALUES (1,'a','s','cli','r',1,'2030-01-01','maybe')"
            )

    def test_real_v15_database_upgrades(self, tmp_path, clock):
        """A database with the v15 code's own schema (vendored), with a
        second-precision release, upgrades and reports custody."""
        from labctl.core.manager import ResourceManager

        path = _v15_database(tmp_path / "v15.db")
        now = timeutil.now()
        released = timeutil.to_db_s(now - timedelta(days=1))
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO sbcs (name) VALUES ('pi')")
        conn.execute(
            "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
            " reason, duration_seconds, acquired_at, expires_at, released_at,"
            " release_reason, released_by)"
            " VALUES (1, 'john', 'cli-john@lab', 'cli', 'r', 3600, ?, ?, ?,"
            " 'released', 'john')",
            (
                timeutil.to_db(now - timedelta(days=1, hours=1)),
                timeutil.to_db(now + timedelta(days=1)),
                released,
            ),
        )
        conn.execute(
            "INSERT INTO audit_log (action, entity_type, entity_id, entity_name,"
            " logged_at, actor, source)"
            " VALUES ('power_cycle', 'sbc', 1, 'pi', ?, 'web:bob', 'web')",
            (timeutil.to_db_ms(now - timedelta(hours=2)),),
        )
        conn.commit()
        conn.close()
        m = ResourceManager(get_database(path))
        block = m.get_custody("pi", "cli:john", full=True)
        assert block["baseline"] == timeutil.iso(timeutil.from_db(released))
        assert block["history_complete"] is True
        assert block["actions_since"] == [
            {"actor": "web:bob", "counts": {"power_cycle": 1}}
        ]

    def _populate_v15(self, path, now):
        c = sqlite3.connect(path)
        c.execute("INSERT INTO sbcs (name) VALUES ('pi')")
        rows = [
            ("john", "cli-john@lab", "cli", None, "released"),
            ("a", "mcp-http:1-1:alice", "mcp-http", "alice", "expired"),
            ("w", "web:bob", "web", "bob", "released"),
            ("w", "web:anonymous", "web", None, "force-released"),
            ("s", "mcp-stdio:5-5", "mcp-stdio", None, "session-lost"),
        ]
        for i, (agent, sess, kind, owner, why) in enumerate(rows):
            t = now - timedelta(hours=10 - i)
            c.execute(
                "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
                " owner, reason, duration_seconds, acquired_at, expires_at,"
                " released_at, release_reason, released_by) VALUES"
                " (1, ?, ?, ?, ?, 'r', 600, ?, ?, ?, ?, 'x')",
                (
                    agent,
                    sess,
                    kind,
                    owner,
                    timeutil.to_db(t),
                    timeutil.to_db(t + timedelta(minutes=10)),
                    timeutil.to_db_s(t + timedelta(minutes=5)),
                    why,
                ),
            )
        c.commit()
        c.close()

    def test_backfill_and_continuity(self, tmp_path, clock):
        from labctl.core import audit
        from labctl.core.manager import ResourceManager
        from labctl.core.models import cli_session_id

        path = _v15_database(tmp_path / "v15.db")
        self._populate_v15(path, timeutil.now())
        m = ResourceManager(get_database(path))
        rows = m.db.execute(
            "SELECT session_id, custody_id, release_functional FROM claims ORDER BY id"
        )
        assert [(r[0], r[1], r[2]) for r in rows] == [
            ("cli-john@lab", "cli:john", "unknown"),
            ("mcp-http:1-1:alice", "mcp-http:1-1:alice", None),
            ("web:bob", "api:bob", "unknown"),
            ("web:anonymous", "api:anonymous", None),
            ("mcp-stdio:5-5", "mcp-stdio:5-5", None),
        ]
        assert (
            m.db.execute_one("SELECT MAX(version) FROM schema_version")[0]
            == SCHEMA_VERSION
        )
        with audit.activity_context("cli:john", "cli"):
            c = m.claim_sbc("pi", "john", cli_session_id("john"), "cli", 60, "r")
        assert c.custody_id == "cli:john"
        blk = m.get_custody("pi", "cli:john", full=True)
        assert blk["baseline"] is not None
        assert [h["custody_id"] for h in blk["holders_since"]] == [
            "mcp-stdio:5-5",
            "api:anonymous",
            "api:bob",
            "mcp-http:1-1:alice",
        ]
        notes = {h["custody_id"]: h.get("note") for h in blk["holders_since"]}
        assert notes["mcp-http:1-1:alice"] == (
            "ended without a statement (expired); state unknown"
        )
        assert notes["api:bob"] is None
        with audit.activity_context("api:bob", "api"):
            m.release_claim("pi", cli_session_id("john"))
            c2 = m.claim_sbc("pi", "bob", "web:bob", "web", 60, "r", owner="bob")
        assert c2.custody_id == "api:bob"
        assert m.get_custody("pi", "api:bob")["baseline"] is not None

    def test_concurrent_upgrade_from_threads(self, tmp_path, clock):
        path = _v15_database(tmp_path / "v15.db")
        self._populate_v15(path, timeutil.now())
        errors = []
        barrier = threading.Barrier(6)

        def up():
            try:
                barrier.wait()
                get_database(path)
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))

        ts = [threading.Thread(target=up) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert errors == []
        db = get_database(path)
        assert (
            db.execute_one("SELECT MAX(version) FROM schema_version")[0]
            == SCHEMA_VERSION
        )
        assert (
            db.execute_one("SELECT COUNT(*) FROM claims WHERE custody_id IS NULL")[0]
            == 0
        )

    def test_backfill_of_an_odd_owner_round_trips(self, tmp_path, clock):
        """A username from config isn't validated. Its derived id is
        escaped (models.normalize_custody_key), never refused, and found
        when looked up as stored."""
        from labctl.core.manager import ResourceManager

        path = _v15_database(tmp_path / "v15.db")
        now = timeutil.now()
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO sbcs (name) VALUES ('pi')")
        for i, (session, kind, owner) in enumerate(
            [
                ("web:b\u00a0ob", "web", "b\u00a0ob"),
                ("web:carol ", "web", "carol "),
                ("cli-j\u200bo@lab", "cli", None),
            ]
        ):
            t = now - timedelta(hours=3 - i)
            conn.execute(
                "INSERT INTO claims (sbc_id, agent_name, session_id,"
                " session_kind, owner, reason, duration_seconds, acquired_at,"
                " expires_at, released_at, release_reason, released_by)"
                " VALUES (1, 'a', ?, ?, ?, 'r', 600, ?, ?, ?, 'released', 'a')",
                (
                    session,
                    kind,
                    owner,
                    timeutil.to_db(t),
                    timeutil.to_db(t + timedelta(minutes=10)),
                    timeutil.to_db_s(t + timedelta(minutes=5)),
                ),
            )
        conn.commit()
        conn.close()
        m = ResourceManager(get_database(path))
        stored = [r[0] for r in m.db.execute("SELECT custody_id FROM claims")]
        assert stored == ["api:b<U+00A0>ob", "api:carol", "cli:j<U+200B>o"]
        for custody_id in stored:
            assert m.get_custody("pi", custody_id)["baseline"] is not None

    def test_schema_has_the_custody_index(self, tmp_path):
        db = Database(tmp_path / "labctl.db")
        db.initialize()
        plan = " ".join(
            str(r[-1])
            for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM claims WHERE sbc_id = 1"
                " AND custody_id = 'x'"
            )
        )
        assert "idx_claims_custody" in plan

    def test_check_constraint_on_release_functional(self, tmp_path):
        db = Database(tmp_path / "labctl.db")
        db.initialize()
        db.execute_insert("INSERT INTO sbcs (name) VALUES ('pi')")
        claim_id = db.execute_insert(
            "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
            " reason, duration_seconds, expires_at)"
            " VALUES (1, 'a', 's', 'cli', 'r', 1, '2030-01-01')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute_modify(
                "UPDATE claims SET release_functional = 'maybe' WHERE id = ?",
                (claim_id,),
            )

    @pytest.mark.parametrize(
        "index, columns",
        [
            ("idx_audit_log_entity_time", ["entity_type", "entity_id", "logged_at"]),
            (
                "idx_audit_log_entity_name_time",
                ["entity_type", "entity_name", "logged_at"],
            ),
        ],
    )
    def test_audit_custody_indexes(self, tmp_path, index, columns):
        """A fresh database has the audit indexes custody reads through,
        and the v16 upgrade adds them to a v15 one, on the same columns."""
        indexes = "SELECT name FROM sqlite_master WHERE type = 'index'"
        fresh = Database(tmp_path / "fresh.db")
        fresh.initialize()
        assert index in {r[0] for r in fresh.execute(indexes)}
        path = _v15_database(tmp_path / "v15.db")
        conn = sqlite3.connect(path)
        before = {r[0] for r in conn.execute(indexes)}
        conn.close()
        assert index not in before
        upgraded = get_database(path)
        assert index in {r[0] for r in upgraded.execute(indexes)}
        for db in (fresh, upgraded):
            info = db.execute(f"PRAGMA index_info({index})")
            assert [r["name"] for r in info] == columns


class TestSnapshot:
    """Database.snapshot: one read-only transaction, pinned per context
    (thread or asyncio task), joined when nested."""

    @pytest.fixture
    def manager(self, tmp_path):
        from labctl.core.manager import ResourceManager

        m = ResourceManager(get_database(tmp_path / "lab.db"))
        m.create_sbc(name="pi-1")
        m.create_sbc(name="pi-2")
        return m

    def test_snapshot_is_read_only_and_nests(self, manager):
        with manager.db.snapshot() as outer:
            with manager.db.snapshot() as inner, manager.db.connect() as conn:
                assert inner is outer and conn is outer
            assert manager.get_sbc_by_name("pi-1") is not None
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                manager.db.execute_modify("UPDATE sbcs SET name = 'x'")
        # Outside, connections are their own again.
        assert manager.db.execute_modify("UPDATE sbcs SET status = status") == 2

    def test_other_thread_writes_while_snapshot_open(self, manager):
        db = manager.db
        opened, written = threading.Event(), threading.Event()
        seen = {}

        def reader():
            with db.snapshot():
                seen["before"] = db.execute_one("SELECT COUNT(*) FROM sbcs")[0]
                opened.set()
                written.wait(10)
                seen["after"] = db.execute_one("SELECT COUNT(*) FROM sbcs")[0]

        t = threading.Thread(target=reader)
        t.start()
        assert opened.wait(10)
        manager.create_sbc(name="pi-9")  # same Database, other thread
        written.set()
        t.join(10)
        assert seen == {"before": 2, "after": 2}
        assert db.execute_one("SELECT COUNT(*) FROM sbcs")[0] == 3

    def test_exception_inside_snapshot_unpins(self, manager):
        with pytest.raises(RuntimeError):
            with manager.db.snapshot():
                raise RuntimeError("boom")
        manager.create_sbc(name="pi-x")

    def test_snapshot_pin_is_not_shared_across_asyncio_tasks(self, manager):
        """A snapshot held across an await: another task on the same thread
        writes through the same Database. The write succeeds (it doesn't
        land on the read-only snapshot connection), and the snapshot
        doesn't see it."""
        import asyncio

        seen = {}

        async def main():
            gate, written = asyncio.Event(), asyncio.Event()

            async def snap():
                with manager.db.snapshot():
                    seen["before"] = manager.db.execute_one(
                        "SELECT COUNT(*) FROM sbcs"
                    )[0]
                    gate.set()
                    await written.wait()
                    seen["after"] = manager.db.execute_one("SELECT COUNT(*) FROM sbcs")[
                        0
                    ]

            async def write():
                await gate.wait()
                manager.create_sbc(name="pi-async")
                written.set()

            await asyncio.gather(snap(), write())

        asyncio.run(main())
        assert seen == {"before": 2, "after": 2}
        assert manager.get_sbc_by_name("pi-async") is not None


class TestCustodyReadsOneSnapshot:
    """get_custody reads claims, the board's hardware and the activity
    rows in one read transaction (Database.snapshot)."""

    @pytest.fixture
    def manager(self, tmp_path, clock):
        m = ResourceManager(get_database(tmp_path / "lab.db"))
        m.create_sbc(name="pi-1")
        m.create_sbc(name="pi-2")
        return m

    def test_a_write_between_its_queries_is_not_half_seen(
        self, manager, clock, monkeypatch
    ):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        board_claims = ResourceManager._board_claims

        def then_another_process_writes(self, sbc_id, *args, **kwargs):
            result = board_claims(self, sbc_id, *args, **kwargs)
            conn = sqlite3.connect(self.db.db_path)
            conn.execute(
                "INSERT INTO audit_log (action, entity_type, entity_id,"
                " entity_name, logged_at, actor, source)"
                " VALUES ('power_off', 'sbc', ?, 'pi-1', ?, 'cli:eve', 'cli')",
                (sbc_id, timeutil.to_db_ms(timeutil.now())),
            )
            conn.commit()
            conn.close()
            return result

        monkeypatch.setattr(
            ResourceManager, "_board_claims", then_another_process_writes
        )
        assert _custody(manager, "me", full=True)["actions_since"] == []
        # Put back only this patch (undo() would also lift conftest guards).
        monkeypatch.setattr(ResourceManager, "_board_claims", board_claims)
        assert _custody(manager, "me", full=True)["actions_since"] == [
            {"actor": "cli:eve", "counts": {"power_off": 1}}
        ]

    def test_snapshot_while_other_thread_holds_write_lock(self, manager):
        """A writer holding the write lock doesn't block custody's read
        snapshot. The reader waits at most 0.2 s for a lock, so a blocked
        snapshot raises instead of passing slowly."""
        from labctl.core.database import Database

        db = manager.db
        reader = ResourceManager(Database(db.db_path, timeout_seconds=0.2))
        locked, done = threading.Event(), threading.Event()

        def writer():
            with db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE sbcs SET status = 'x'")
                locked.set()
                done.wait(10)

        t = threading.Thread(target=writer)
        t.start()
        assert locked.wait(10)
        blk = reader.get_custody("pi-1", "me")
        assert blk["history_complete"] is False
        done.set()
        t.join(10)

    def test_many_threads_custody_and_writes(self, manager, clock):
        _claim(manager, custody="me")
        manager.release_claim("pi-1", MCP_A)
        errs = []

        def reader():
            try:
                for _ in range(20):
                    manager.get_custody("pi-1", "me", full=True)
            except Exception as e:  # noqa: BLE001
                errs.append(repr(e))

        def writer(i):
            try:
                for _ in range(20):
                    _act(manager, "pi-1", f"cli:w{i}", "power_on")
            except Exception as e:  # noqa: BLE001
                errs.append(repr(e))

        ts = [threading.Thread(target=reader) for _ in range(4)]
        ts += [threading.Thread(target=writer, args=(i,)) for i in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        assert errs == []


class TestSnapshotIsolation:
    def test_snapshot_does_not_see_another_threads_write(self, tmp_path):
        """A snapshot reads one state: a row another thread commits
        meanwhile appears only after it."""
        from labctl.core.database import Database
        from labctl.core.manager import ResourceManager

        db = Database(tmp_path / "s.db")
        db.initialize()
        manager = ResourceManager(db)
        manager.create_sbc(name="x")
        with db.snapshot():
            before = len(db.execute("SELECT * FROM sbcs"))
            writer = threading.Thread(target=lambda: manager.create_sbc(name="y"))
            writer.start()
            writer.join()
            inside = len(db.execute("SELECT * FROM sbcs"))
        assert inside == before
        assert len(db.execute("SELECT * FROM sbcs")) == before + 1

    def test_release_inside_snapshot_is_refused_cleanly(self, tmp_path):
        """A write inside a read-only snapshot raises RuntimeError and
        changes nothing: the claim stays open."""
        from labctl.core.manager import get_manager

        manager = get_manager(tmp_path / "w.db")
        manager.create_sbc(name="x")
        manager.claim_sbc(
            sbc_name="x",
            agent_name="a",
            session_id="s",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="r",
        )
        with manager.db.snapshot():
            with pytest.raises(RuntimeError):
                manager.release_claim("x", "s")
        assert manager.get_active_claim("x") is not None


class TestPreV16CodeAgainstV16:
    def test_older_code_refuses(self, tmp_path):
        from labctl.core import database
        from labctl.core.database import Database, SchemaTooNewError

        path = tmp_path / "v16.db"
        Database(path).initialize()
        with patch.object(database, "SCHEMA_VERSION", 15):
            with pytest.raises(SchemaTooNewError):
                Database(path).initialize()
