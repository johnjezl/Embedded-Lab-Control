"""Schema v20 (#72): a board's recovery USB port, upgraded from a v19
database with data in it."""

import sqlite3
from pathlib import Path

import pytest

from labctl.core.database import (
    RECOVERY_USB_COLUMNS,
    SCHEMA_VERSION,
    Database,
)
from labctl.core.manager import get_manager

SCHEMA_V19 = Path(__file__).resolve().parents[1] / "fixtures" / "schema_v19.sql"


def _dump(path, sql):
    conn = sqlite3.connect(path)
    try:
        return [tuple(r) for r in conn.execute(sql)]
    finally:
        conn.close()


def _at_v19(path: Path) -> Path:
    """A database as the v19 code created it (tests/fixtures/schema_v19.sql,
    dumped from commit 89f189b), with data the upgrade must keep."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V19.read_text())
    conn.executescript("""
        INSERT INTO sbcs (name, project, power_cycle_delay_seconds,
            custody_ack_required) VALUES ('jetson', 'P', 45, 1);
        INSERT INTO sbcs (name) VALUES ('pi');
        INSERT INTO actuators (name, driver) VALUES ('relay', 'lcus1_serial');
        INSERT INTO actuator_channels (actuator_id, channel_index)
            VALUES (1, 1);
        INSERT INTO bindings (sbc_id, purpose, actuator_channel_id,
            shape_mode, shape_active, desired_state)
            VALUES (1, 'recovery_mode', 1, 'latch', 'closed', 'asserted');
        INSERT INTO outlet_switches (plug_type, address, plug_index, off_at)
            VALUES ('kasa', '10.0.0.9', 3, '2026-12-01 00:00:10.000000');
        INSERT INTO audit_log (action, entity_type, entity_id, entity_name)
            VALUES ('power_off', 'sbc', 1, 'jetson');
        """)
    conn.commit()
    conn.close()
    return path


KEPT = (
    "SELECT id, name, project, power_cycle_delay_seconds, custody_ack_required,"
    " created_at, updated_at FROM sbcs",
    "SELECT * FROM bindings",
    "SELECT * FROM outlet_switches",
    "SELECT * FROM audit_log",
)


def test_fixture_is_schema_v19(tmp_path):
    path = _at_v19(tmp_path / "v19.db")
    assert _dump(path, "SELECT MAX(version) FROM schema_version") == [(19,)]
    columns = {r[1] for r in _dump(path, "PRAGMA table_info(sbcs)")}
    assert "recovery_usb_path" not in columns


def test_v19_with_data_upgraded(tmp_path):
    path = _at_v19(tmp_path / "labctl.db")
    keep = {sql: _dump(path, sql) for sql in KEPT}
    Database(path).initialize()
    for sql, rows in keep.items():
        assert _dump(path, sql) == rows, sql
    # Two boards without a port don't collide in the unique index.
    assert _dump(path, "SELECT recovery_usb_path, recovery_usb_vid_pid FROM sbcs") == [
        (None, None),
        (None, None),
    ]
    assert _dump(path, "SELECT MAX(version) FROM schema_version") == [(20,)]
    assert SCHEMA_VERSION == 20


def test_upgraded_board_takes_a_port(tmp_path):
    path = _at_v19(tmp_path / "labctl.db")
    manager = get_manager(path)
    board = manager.get_sbc_by_name("jetson")
    assert manager.update_sbc(board.id, recovery_usb_path="1-5")
    assert manager.get_sbc_by_name("jetson").recovery_usb_path == "1-5"


def test_upgraded_matches_a_fresh_database(tmp_path):
    upgraded = _at_v19(tmp_path / "upgraded.db")
    Database(upgraded).initialize()
    fresh = tmp_path / "fresh.db"
    Database(fresh).initialize()

    def shape(path):
        return (
            [r[1:] for r in _dump(path, "PRAGMA table_info(sbcs)")],
            sorted(r[1:] for r in _dump(path, "PRAGMA index_list(sbcs)")),
        )

    assert shape(upgraded) == shape(fresh)


@pytest.mark.parametrize("already", [1, 2])
def test_columns_already_there_are_tolerated(tmp_path, already):
    """Another process may have just added them."""
    path = _at_v19(tmp_path / "labctl.db")
    conn = sqlite3.connect(path)
    for column in RECOVERY_USB_COLUMNS[:already]:
        conn.execute(f"ALTER TABLE sbcs ADD COLUMN {column}")
    conn.commit()
    conn.close()
    Database(path).initialize()
    assert _dump(path, "SELECT MAX(version) FROM schema_version") == [(20,)]
    columns = [r[1] for r in _dump(path, "PRAGMA table_info(sbcs)")]
    assert columns.count("recovery_usb_path") == 1
    assert columns.count("recovery_usb_vid_pid") == 1


def test_one_board_per_port(tmp_path):
    path = tmp_path / "fresh.db"
    Database(path).initialize()
    conn = sqlite3.connect(path)
    try:
        conn.execute("INSERT INTO sbcs (name, recovery_usb_path) VALUES ('a', '1-5')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO sbcs (name, recovery_usb_path) VALUES ('b', '1-5')"
            )
    finally:
        conn.close()
