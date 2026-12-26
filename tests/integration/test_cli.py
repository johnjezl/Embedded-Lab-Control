"""Integration tests for labctl CLI."""

import errno
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from labctl.cli import main
from labctl.core import audit
from labctl.core.models import PortType, Status


@pytest.fixture
def runner():
    """Create a CLI test runner."""
    return CliRunner()


class TestMainCommand:
    """Tests for the main labctl command."""

    def test_version(self, runner):
        """Test --version flag."""
        result = runner.invoke(main, ["--version"])
        assert result.exit_code == 0
        from labctl import __version__

        assert "labctl" in result.output
        assert __version__ in result.output

    def test_help(self, runner):
        """Test --help flag."""
        result = runner.invoke(main, ["--help"])
        assert result.exit_code == 0
        assert "Lab Controller" in result.output
        assert "ports" in result.output
        assert "connect" in result.output


class TestDelayOption:
    """Tests for the global --delay option."""

    def test_help_shows_delay(self, runner):
        """Test that --delay appears in help output."""
        result = runner.invoke(main, ["--help"])
        assert "--delay" in result.output
        assert "-d" in result.output

    def test_delay_zero_no_message(self, runner):
        """Test that --delay 0 produces no waiting message."""
        result = runner.invoke(main, ["--delay", "0", "ports"])
        assert result.exit_code == 0
        assert "Waiting" not in result.output

    def test_delay_shows_message(self, runner):
        """Test that --delay shows waiting message."""
        result = runner.invoke(main, ["--delay", "0.01", "ports"])
        assert result.exit_code == 0
        assert "Waiting 0.01s" in result.output

    def test_delay_short_flag(self, runner):
        """Test -d short flag works."""
        result = runner.invoke(main, ["-d", "0.01", "ports"])
        assert result.exit_code == 0
        assert "Waiting 0.01s" in result.output

    def test_delay_quiet_suppresses_message(self, runner):
        """Test that --quiet suppresses the delay message."""
        result = runner.invoke(main, ["-q", "--delay", "0.01", "ports"])
        assert result.exit_code == 0
        assert "Waiting" not in result.output

    def test_delay_actually_delays(self, runner):
        """Test that delay actually waits before executing."""
        import time

        start = time.monotonic()
        result = runner.invoke(main, ["--delay", "0.2", "ports"])
        elapsed = time.monotonic() - start

        assert result.exit_code == 0
        assert elapsed >= 0.2

    def test_delay_with_version(self, runner):
        """Test that --delay works alongside --version."""
        result = runner.invoke(main, ["--delay", "0.01", "--version"])
        assert result.exit_code == 0
        assert "labctl" in result.output

    def test_delay_invalid_value(self, runner):
        """Test that invalid delay value shows error."""
        result = runner.invoke(main, ["--delay", "abc", "ports"])
        assert result.exit_code != 0


class TestStatusCommand:
    """Tests for the status command."""

    @pytest.fixture(autouse=True)
    def clear_status_power_cache(self):
        from labctl import cli

        cli._status_power_cache.clear()
        yield
        cli._status_power_cache.clear()

    def _make_sbc(self, name: str, plug=None):
        sbc = MagicMock()
        sbc.name = name
        sbc.project = "proj"
        sbc.status = Status.ONLINE
        sbc.primary_ip = "192.168.1.10"
        sbc.power_plug = plug
        return sbc

    def test_status_fetches_power_in_parallel(self, runner):
        from labctl.power.base import PowerState

        class SlowController:
            def __init__(self, state):
                self._state = state

            def get_state(self):
                time.sleep(0.2)
                return self._state

        plugs = [
            SimpleNamespace(plug_type="tasmota", address=f"plug-{i}", plug_index=1)
            for i in range(3)
        ]
        sbcs = [
            self._make_sbc(f"sbc-{i}", plug) for i, plug in enumerate(plugs, start=1)
        ]
        manager = MagicMock()
        manager.list_sbcs.return_value = sbcs
        manager.list_active_claims.return_value = []

        states = {
            "plug-0": PowerState.ON,
            "plug-1": PowerState.OFF,
            "plug-2": PowerState.UNKNOWN,
        }

        def make_controller(plug):
            return SlowController(states[plug.address])

        start = time.monotonic()
        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.cli.PowerController.from_plug",
                side_effect=make_controller,
            ):
                result = runner.invoke(main, ["status"])
        elapsed = time.monotonic() - start

        assert result.exit_code == 0, result.output
        assert elapsed < 0.5

    def test_status_appends_recent_activity(self, runner):
        """status renders the last 5 audit_log rows under the table."""
        plug = SimpleNamespace(plug_type="tasmota", address="plug-x", plug_index=1)
        sbc = self._make_sbc("sbc-1", plug)

        manager = MagicMock()
        manager.list_sbcs.return_value = [sbc]
        manager.list_active_claims.return_value = []

        # Activity rows are returned newest-first by the helper's ORDER BY id DESC,
        # so the seeded list reflects that order.
        rows = [
            {
                "id": 5,
                "logged_at": "2026-05-09 10:00:05",
                "actor": "cli:john",
                "source": "cli",
                "action": "power_off",
                "entity_name": "sbc-1",
                "result": "ok",
                "details": None,
            },
            {
                "id": 4,
                "logged_at": "2026-05-09 09:59:00",
                "actor": "daemon:monitor",
                "source": "daemon",
                "action": "status_change",
                "entity_name": "sbc-2",
                "result": "ok",
                "details": "online -> offline",
            },
        ]
        manager.db.execute.return_value = rows

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.cli.PowerController.from_plug",
                return_value=MagicMock(get_state=MagicMock(return_value=None)),
            ):
                result = runner.invoke(main, ["status"], color=False)

        assert result.exit_code == 0, result.output
        assert "Recent activity (last 2):" in result.output
        # Oldest first under the heading so the newest sits closest to the prompt.
        idx_old = result.output.index("status_change")
        idx_new = result.output.index("power_off")
        assert idx_old < idx_new
        # Compact actor: the colon-and-after suffix is dropped on the
        # status screen. (The full actor string is still available via
        # `labctl activity tail`.)
        assert "cli:john" not in result.output
        assert "daemon:monitor" not in result.output

    def test_status_compacts_actor_and_truncates_details(self, runner):
        """status shows only the actor source-kind and truncates details."""
        plug = SimpleNamespace(plug_type="tasmota", address="plug-x", plug_index=1)
        sbc = self._make_sbc("sbc-1", plug)

        manager = MagicMock()
        manager.list_sbcs.return_value = [sbc]
        manager.list_active_claims.return_value = []

        long_msg = "Updated SBC pi-5-1: project='very-long-project-name'"
        rows = [
            {
                "id": 7,
                "logged_at": "2026-05-09 10:00:00",
                "actor": "mcp-stdio:4008429-1778258826",
                "source": "mcp",
                "action": "claim",
                "entity_name": "sbc-1",
                "result": "ok",
                "details": '{"message":"' + long_msg + '"}',
            },
        ]
        manager.db.execute.return_value = rows

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.cli.PowerController.from_plug",
                return_value=MagicMock(get_state=MagicMock(return_value=None)),
            ):
                result = runner.invoke(main, ["status"], color=False)

        assert result.exit_code == 0, result.output
        # Actor compacted to the source-kind.
        assert "mcp-stdio" in result.output
        assert "4008429-1778258826" not in result.output
        # Details unwrapped from JSON envelope and truncated to 25 chars.
        assert "Updated SBC pi-5-1: proj…" in result.output
        # Full message must NOT be present (would imply no truncation).
        assert long_msg not in result.output

    def test_status_reuses_recent_power_cache(self, runner):
        from labctl.power.base import PowerState

        plug = SimpleNamespace(plug_type="tasmota", address="plug-1", plug_index=1)
        manager = MagicMock()
        manager.list_sbcs.return_value = [self._make_sbc("sbc-1", plug)]
        manager.list_active_claims.return_value = []
        mock_controller = MagicMock()
        mock_controller.get_state.return_value = PowerState.ON

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.cli.PowerController.from_plug",
                return_value=mock_controller,
            ) as mock_factory:
                with patch(
                    "labctl.cli.time.monotonic",
                    side_effect=[100.0, 100.1, 100.5],
                ):
                    first = runner.invoke(main, ["status"])
                    second = runner.invoke(main, ["status"])

        assert first.exit_code == 0, first.output
        assert second.exit_code == 0, second.output
        assert mock_factory.call_count == 1


class TestActivityCompactHelpers:
    """Unit tests for the compact actor / details helpers."""

    def test_compact_actor_strips_after_first_colon(self):
        from labctl.cli import _compact_actor

        assert _compact_actor("cli:labctl") == "cli"
        assert _compact_actor("mcp-stdio:4008429-1778258826") == "mcp-stdio"
        assert _compact_actor("daemon:monitor") == "daemon"

    def test_compact_actor_passes_through_when_no_colon(self):
        from labctl.cli import _compact_actor

        assert _compact_actor("internal") == "internal"

    def test_compact_details_extracts_message_from_json(self):
        from labctl.cli import _compact_details

        assert (
            _compact_details('{"message":"Updated SBC: pi-5-1"}')
            == "Updated SBC: pi-5-1"
        )

    def test_compact_details_truncates_with_ellipsis(self):
        from labctl.cli import _compact_details

        out = _compact_details('{"message":"a very long sentence indeed"}', limit=25)
        assert out is not None
        assert len(out) == 25
        assert out.endswith("…")

    def test_compact_details_handles_none_and_empty(self):
        from labctl.cli import _compact_details

        assert _compact_details(None) is None
        assert _compact_details("") is None

    def test_compact_details_preserves_non_json_strings(self):
        from labctl.cli import _compact_details

        assert _compact_details("plain text") == "plain text"

    def test_compact_details_falls_back_for_jsons_without_message(self):
        from labctl.cli import _compact_details

        out = _compact_details('{"delay_seconds":5,"target":"pi-5-1"}', limit=40)
        assert out is not None
        # Either k=v rendering — just sanity-check both keys appear.
        assert "delay_seconds=5" in out
        assert "target=pi-5-1" in out


class TestResolveCycleDelay:
    """Unit tests for the cycle-delay floor/default resolver."""

    def test_no_request_no_override_uses_default(self):
        from labctl.cli import DEFAULT_POWER_CYCLE_DELAY_SECONDS, _resolve_cycle_delay

        sbc = SimpleNamespace(name="sbc", power_cycle_delay_seconds=None)
        delay, warn = _resolve_cycle_delay(MagicMock(), sbc, None)
        assert delay.seconds == DEFAULT_POWER_CYCLE_DELAY_SECONDS
        assert warn is None

    def test_no_request_uses_sbc_value(self):
        from labctl.cli import _resolve_cycle_delay

        sbc = SimpleNamespace(name="sbc", power_cycle_delay_seconds=5.0)
        delay, warn = _resolve_cycle_delay(MagicMock(), sbc, None)
        assert delay.seconds == 5.0
        assert warn is None

    def test_request_below_default_floor_warns(self):
        from labctl.cli import DEFAULT_POWER_CYCLE_DELAY_SECONDS, _resolve_cycle_delay

        sbc = SimpleNamespace(name="sbc", power_cycle_delay_seconds=None)
        delay, warn = _resolve_cycle_delay(MagicMock(), sbc, 1.0)
        assert delay.seconds == DEFAULT_POWER_CYCLE_DELAY_SECONDS
        assert warn is not None
        assert "default minimum" in warn

    def test_request_below_sbc_floor_warns(self):
        from labctl.cli import _resolve_cycle_delay

        sbc = SimpleNamespace(name="sbc", power_cycle_delay_seconds=5.0)
        delay, warn = _resolve_cycle_delay(MagicMock(), sbc, 2.0)
        assert delay.seconds == 5.0
        assert warn is not None
        assert "SBC minimum" in warn

    def test_request_above_floor_passes_through(self):
        from labctl.cli import _resolve_cycle_delay

        sbc = SimpleNamespace(name="sbc", power_cycle_delay_seconds=3.0)
        delay, warn = _resolve_cycle_delay(MagicMock(), sbc, 10.0)
        assert delay.seconds == 10.0
        assert warn is None


class TestPowerCycleCommand:
    """Integration coverage for `labctl power cycle` delay resolution."""

    def _wire(self, sbc):
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        controller = MagicMock()
        controller.power_cycle.return_value = True
        return manager, controller

    def _make_sbc(self, *, cycle_delay):
        return SimpleNamespace(
            id=1,
            name="cycle-sbc",
            power_plug=SimpleNamespace(
                plug_type=MagicMock(value="tasmota"),
                address="10.0.0.1",
                plug_index=1,
            ),
            power_cycle_delay_seconds=cycle_delay,
        )

    def test_cycle_uses_default_when_unset(self, runner):
        from labctl.cli import DEFAULT_POWER_CYCLE_DELAY_SECONDS

        sbc = self._make_sbc(cycle_delay=None)
        manager, controller = self._wire(sbc)

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.cli._get_power_controller",
                return_value=(controller, sbc),
            ):
                with patch("labctl.cli.time.sleep") as mock_sleep:
                    result = runner.invoke(main, ["power", "cycle", "cycle-sbc"])

        assert result.exit_code == 0, result.output
        # power cycle now expands to off → sleep(delay) → pre_power → on
        # so we can observe the resolved delay via the sleep arg.
        controller.power_off.assert_called_once()
        controller.power_on.assert_called_once()
        mock_sleep.assert_called_with(DEFAULT_POWER_CYCLE_DELAY_SECONDS)
        assert "Warning" not in result.output

    def test_cycle_uses_sbc_value_when_set(self, runner):
        sbc = self._make_sbc(cycle_delay=7.0)
        manager, controller = self._wire(sbc)

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.cli._get_power_controller",
                return_value=(controller, sbc),
            ):
                with patch("labctl.cli.time.sleep") as mock_sleep:
                    result = runner.invoke(main, ["power", "cycle", "cycle-sbc"])

        assert result.exit_code == 0, result.output
        controller.power_off.assert_called_once()
        controller.power_on.assert_called_once()
        mock_sleep.assert_called_with(7.0)

    def test_edit_cycle_delay_clear_sentinel(self, runner, tmp_path, monkeypatch):
        """`labctl edit --cycle-delay -1` clears the per-SBC override."""
        from labctl.core.database import Database
        from labctl.core.manager import ResourceManager

        db_path = tmp_path / "edit.db"
        db = Database(db_path)
        db.initialize()
        m = ResourceManager(db)
        sbc = m.create_sbc(name="cycle-edit")
        m.update_sbc(sbc.id, power_cycle_delay_seconds=6.0)
        assert m.get_sbc(sbc.id).power_cycle_delay_seconds == 6.0

        config_path = tmp_path / "config.yaml"
        config_path.write_text(f"database_path: {db_path}\n")
        monkeypatch.setenv("LABCTL_CONFIG", str(config_path))

        result = runner.invoke(
            main, ["-c", str(config_path), "edit", "cycle-edit", "--cycle-delay", "-1"]
        )

        assert result.exit_code == 0, result.output
        assert m.get_sbc(sbc.id).power_cycle_delay_seconds is None

    def test_edit_cycle_delay_out_of_range_refused(self, runner, tmp_path):
        """A stored delay over 86400 s would block every later power cycle."""
        from labctl.core.database import Database
        from labctl.core.manager import ResourceManager

        db_path = tmp_path / "edit.db"
        db = Database(db_path)
        db.initialize()
        m = ResourceManager(db)
        sbc = m.create_sbc(name="cycle-edit")

        config_path = tmp_path / "config.yaml"
        config_path.write_text(f"database_path: {db_path}\n")

        result = runner.invoke(
            main,
            ["-c", str(config_path), "edit", "cycle-edit", "--cycle-delay", "90000"],
        )

        assert result.exit_code == 1
        assert "Error: delay must be a number of seconds from 0" in result.output
        assert "Nothing changed." in result.output
        assert m.get_sbc(sbc.id).power_cycle_delay_seconds is None

    def test_info_renders_cycle_delay(self, runner, tmp_path):
        """`labctl info` shows the resolved cycle delay in both states."""
        from labctl.core.database import Database
        from labctl.core.manager import ResourceManager

        db_path = tmp_path / "info.db"
        db = Database(db_path)
        db.initialize()
        m = ResourceManager(db)
        m.create_sbc(name="info-default")
        sbc2 = m.create_sbc(name="info-override")
        m.update_sbc(sbc2.id, power_cycle_delay_seconds=8.0)

        config_path = tmp_path / "config.yaml"
        config_path.write_text(f"database_path: {db_path}\n")

        r1 = runner.invoke(main, ["-c", str(config_path), "info", "info-default"])
        r2 = runner.invoke(main, ["-c", str(config_path), "info", "info-override"])

        assert r1.exit_code == 0, r1.output
        assert r2.exit_code == 0, r2.output
        assert "cycle delay: 3.0s (default)" in r1.output
        assert "cycle delay: 8.0s (per-SBC)" in r2.output

    def test_cycle_warns_and_raises_below_floor(self, runner):
        sbc = self._make_sbc(cycle_delay=5.0)
        manager, controller = self._wire(sbc)

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.cli._get_power_controller",
                return_value=(controller, sbc),
            ):
                with patch("labctl.cli.time.sleep") as mock_sleep:
                    result = runner.invoke(
                        main, ["power", "cycle", "cycle-sbc", "--delay", "1"]
                    )

        assert result.exit_code == 0, result.output
        controller.power_off.assert_called_once()
        controller.power_on.assert_called_once()
        mock_sleep.assert_called_with(5.0)
        # The warning is printed to stderr; CliRunner mixes streams unless
        # told otherwise.
        assert "Warning" in result.output
        assert "below the SBC minimum" in result.output


class TestPortsCommand:
    """Tests for the ports command."""

    def test_ports_runs(self, runner):
        """Test that ports command runs without error."""
        result = runner.invoke(main, ["ports"])
        # Should succeed even if no ports configured
        assert result.exit_code == 0

    def test_ports_verbose(self, runner):
        """Test ports command with verbose flag."""
        result = runner.invoke(main, ["-v", "ports"])
        assert result.exit_code == 0

    def test_ports_help(self, runner):
        """Test ports command help."""
        result = runner.invoke(main, ["ports", "--help"])
        assert result.exit_code == 0
        assert "List available serial ports" in result.output


class TestPortsAll:
    """`ports --all` also lists USB serial devices no lab symlink points at."""

    def _lab(self, tmp_path):
        raw = tmp_path / "dev"
        raw.mkdir()
        (raw / "ttyUSB0").touch()
        (raw / "ttyUSB1").touch()
        (raw / "ttyACM0").touch()
        lab = tmp_path / "lab"
        lab.mkdir()
        (lab / "port-1").symlink_to(raw / "ttyUSB0")
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            f"database_path: {tmp_path / 'lab.db'}\n"
            f"serial:\n  dev_dir: {lab}\n"
            f"ser2net:\n  config_file: {tmp_path / 'ser2net.yaml'}\n"
        )
        globs = (str(raw / "ttyUSB*"), str(raw / "ttyACM*"))
        return cfg, raw, globs

    def test_all_lists_unlinked_devices(self, runner, tmp_path):
        cfg, raw, globs = self._lab(tmp_path)
        with patch("labctl.cli._RAW_SERIAL_GLOBS", globs):
            result = runner.invoke(main, ["-c", str(cfg), "ports", "--all"])
        assert result.exit_code == 0, result.output
        assert "port-1" in result.output
        other = result.output.split("Other serial devices")[1]
        assert str(raw / "ttyUSB1") in other
        assert str(raw / "ttyACM0") in other
        assert str(raw / "ttyUSB0") not in other

    def test_without_all_only_lab_ports(self, runner, tmp_path):
        cfg, raw, globs = self._lab(tmp_path)
        with patch("labctl.cli._RAW_SERIAL_GLOBS", globs):
            result = runner.invoke(main, ["-c", str(cfg), "ports"])
        assert result.exit_code == 0, result.output
        assert "Other serial devices" not in result.output
        assert "ttyUSB1" not in result.output

    def test_all_with_no_lab_ports(self, runner, tmp_path):
        cfg, raw, globs = self._lab(tmp_path)
        (tmp_path / "lab" / "port-1").unlink()
        with patch("labctl.cli._RAW_SERIAL_GLOBS", globs):
            result = runner.invoke(main, ["-c", str(cfg), "ports", "-a"])
        assert result.exit_code == 0, result.output
        assert "No ports configured" in result.output
        assert str(raw / "ttyUSB0") in result.output

    def test_all_nothing_else(self, runner, tmp_path):
        cfg, raw, globs = self._lab(tmp_path)
        with patch("labctl.cli._RAW_SERIAL_GLOBS", (str(raw / "none*"),)):
            result = runner.invoke(main, ["-c", str(cfg), "ports", "--all"])
        assert result.exit_code == 0, result.output
        assert "No other USB serial devices found." in result.output


class TestConnectCommand:
    """Tests for the connect command."""

    def test_connect_help(self, runner):
        """Test connect command help."""
        result = runner.invoke(main, ["connect", "--help"])
        assert result.exit_code == 0
        assert "Connect to a serial port console" in result.output

    def test_connect_missing_port(self, runner):
        """Test connect with missing port argument."""
        result = runner.invoke(main, ["connect"])
        assert result.exit_code != 0
        assert "Missing argument" in result.output

    def test_connect_nonexistent_port(self, runner):
        """Test connect to non-existent port."""
        result = runner.invoke(main, ["connect", "nonexistent-port"])
        assert result.exit_code != 0
        assert "not found" in result.output.lower()


class TestSdwireReadSafety:
    """Safety checks for SDWire read commands."""

    @pytest.fixture
    def plug_off(self):
        """The board's plug reports it OFF, so the card may be taken."""
        from labctl.power.base import PowerState

        power = MagicMock()
        power.get_state.return_value = PowerState.OFF
        with patch("labctl.power.PowerController.from_plug", return_value=power):
            yield power

    def test_sdwire_cat_rejects_powered_on(self, runner):
        from labctl.power.base import PowerState

        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        sbc.power_plug = MagicMock()
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_power = MagicMock()
        mock_power.get_state.return_value = PowerState.ON
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.power.base.PowerController.from_plug",
                return_value=mock_power,
            ):
                with patch(
                    "labctl.sdwire.controller.SDWireController", return_value=mock_ctrl
                ):
                    result = runner.invoke(
                        main,
                        [
                            "sdwire",
                            "cat",
                            "test-sbc-1",
                            "-p",
                            "1",
                            "--path",
                            "/test.txt",
                        ],
                    )

        assert result.exit_code != 0
        assert "powered on" in result.output
        assert "--force" in result.output
        mock_ctrl.switch_to_host.assert_not_called()

    def test_sdwire_info_rejects_powered_on(self, runner):
        from labctl.power.base import PowerState

        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        sbc.power_plug = MagicMock()
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_power = MagicMock()
        mock_power.get_state.return_value = PowerState.ON
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.power.base.PowerController.from_plug",
                return_value=mock_power,
            ):
                with patch(
                    "labctl.sdwire.controller.SDWireController", return_value=mock_ctrl
                ):
                    result = runner.invoke(main, ["sdwire", "info", "test-sbc-1"])

        assert result.exit_code != 0
        assert "powered on" in result.output
        assert "--force" in result.output
        mock_ctrl.switch_to_host.assert_not_called()

    def test_sdwire_cat_waits_for_host_settle(self, runner, plug_off):
        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        sbc.power_plug = MagicMock()
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False
        mock_ctrl.read_file.return_value = {
            "content": "x",
            "encoding": "text",
            "size": 1,
            "mtime": "2026-04-23T00:00:00Z",
            "mode": "0644",
            "truncated": False,
        }

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.sdwire.controller.SDWireController", return_value=mock_ctrl
            ):
                with patch("time.sleep") as mock_sleep:
                    result = runner.invoke(
                        main,
                        [
                            "sdwire",
                            "cat",
                            "test-sbc-1",
                            "-p",
                            "1",
                            "--path",
                            "/test.txt",
                        ],
                    )

        assert result.exit_code == 0, result.output
        # 1 s: second look for a card on the host. After switching it waits
        # for the card to be readable, not a fixed 2 s (#79 review 7).
        assert [c.args for c in mock_sleep.call_args_list] == [(1.0,)]
        mock_ctrl.wait_for_host.assert_called_once()

    @pytest.mark.parametrize(
        "block_dev,expected",
        [("/dev/sdx", "(/dev/sdx)"), (None, "not readable on the host within 10s")],
    )
    def test_sdwire_host_waits_until_card_readable(self, runner, block_dev, expected):
        """`sdwire host` returns only once the card is readable (or warns)."""
        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        sbc.power_plug = None
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False
        mock_ctrl.wait_for_host.return_value = block_dev

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.sdwire.controller.SDWireController", return_value=mock_ctrl
            ):
                result = runner.invoke(
                    main, ["sdwire", "host", "test-sbc-1", "--force"]
                )

        assert result.exit_code == 0, result.output
        mock_ctrl.switch_to_host.assert_called_once()
        mock_ctrl.wait_for_host.assert_called_once()
        assert expected in result.output

    def _host(self, runner, plug, state=None, error=None, args=()):
        """Run `sdwire host` on a board with ``plug`` (None: no plug) whose
        controller reports ``state`` or raises ``error``."""
        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.power_plug = plug
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False
        mock_ctrl.wait_for_host.return_value = "/dev/sdx"
        power = MagicMock()
        if error is not None:
            power.get_state.side_effect = error
        else:
            power.get_state.return_value = state
        with (
            patch("labctl.cli._get_manager", return_value=manager),
            patch("labctl.sdwire.controller.SDWireController", return_value=mock_ctrl),
            patch("labctl.power.PowerController.from_plug", return_value=power),
        ):
            result = runner.invoke(main, ["sdwire", "host", "test-sbc-1", *args])
        return result, mock_ctrl

    def test_sdwire_host_refuses_without_plug(self, runner):
        """Fails closed (#41): with no plug labctl can't confirm it's off."""
        result, ctrl = self._host(runner, plug=None)
        assert result.exit_code == 1
        assert "Error: test-sbc-1 has no power plug" in result.output
        assert "Use --force to override" in result.output
        ctrl.switch_to_host.assert_not_called()

    def test_sdwire_host_refuses_unreadable_plug(self, runner):
        result, ctrl = self._host(
            runner, plug=MagicMock(), error=RuntimeError("plug unreachable")
        )
        assert result.exit_code == 1
        assert "could not read the power state of test-sbc-1" in result.output
        assert "plug unreachable" in result.output
        ctrl.switch_to_host.assert_not_called()

    def test_sdwire_host_refuses_unknown_state(self, runner):
        from labctl.power.base import PowerState

        result, ctrl = self._host(runner, plug=MagicMock(), state=PowerState.UNKNOWN)
        assert result.exit_code == 1
        assert "power state of test-sbc-1 is unknown" in result.output
        ctrl.switch_to_host.assert_not_called()

    def test_sdwire_host_refuses_powered_on(self, runner):
        from labctl.power.base import PowerState

        result, ctrl = self._host(runner, plug=MagicMock(), state=PowerState.ON)
        assert result.exit_code == 1
        assert "test-sbc-1 is powered on" in result.output
        ctrl.switch_to_host.assert_not_called()

    def test_sdwire_host_proceeds_when_off(self, runner):
        from labctl.power.base import PowerState

        result, ctrl = self._host(runner, plug=MagicMock(), state=PowerState.OFF)
        assert result.exit_code == 0, result.output
        ctrl.switch_to_host.assert_called_once()

    @pytest.mark.parametrize("unreadable", [False, True])
    def test_sdwire_host_force_skips_the_check(self, runner, unreadable):
        from labctl.power.base import PowerState

        result, ctrl = self._host(
            runner,
            plug=MagicMock(),
            state=PowerState.ON,
            error=RuntimeError("x") if unreadable else None,
            args=["--force"],
        )
        assert result.exit_code == 0, result.output
        ctrl.switch_to_host.assert_called_once()

    @pytest.mark.parametrize(
        "args",
        [
            ["ls", "test-sbc-1", "-p", "1"],
            ["cat", "test-sbc-1", "-p", "1", "--path", "/x"],
            ["info", "test-sbc-1"],
        ],
    )
    @pytest.mark.parametrize("case", ["no_plug", "unreadable", "unknown"])
    def test_sdwire_reads_fail_closed(self, runner, args, case):
        """Like MCP sdwire_ls/cat/info and `sdwire host` (#41): only a plug
        reporting OFF lets the card be taken from the board."""
        from labctl.power.base import PowerState

        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.power_plug = None if case == "no_plug" else MagicMock()
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        power = MagicMock()
        if case == "unreadable":
            power.get_state.side_effect = RuntimeError("plug unreachable")
        else:
            power.get_state.return_value = PowerState.UNKNOWN
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False
        with (
            patch("labctl.cli._get_manager", return_value=manager),
            patch("labctl.sdwire.controller.SDWireController", return_value=mock_ctrl),
            patch("labctl.power.PowerController.from_plug", return_value=power),
        ):
            result = runner.invoke(main, ["sdwire", *args])
        assert result.exit_code == 1
        expected = {
            "no_plug": "test-sbc-1 has no power plug",
            "unreadable": "could not read the power state of test-sbc-1",
            "unknown": "power state of test-sbc-1 is unknown",
        }[case]
        assert expected in result.output
        assert "labctl sdwire host" in result.output
        assert "--force" in result.output
        mock_ctrl.switch_to_host.assert_not_called()

    def test_sdwire_cat_reports_cleanup_failure(self, runner, plug_off):
        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        sbc.power_plug = MagicMock()
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False
        mock_ctrl.read_file.return_value = {
            "content": "x",
            "encoding": "text",
            "size": 1,
            "mtime": "2026-04-23T00:00:00Z",
            "mode": "0644",
            "truncated": False,
        }
        mock_ctrl.switch_to_dut.side_effect = RuntimeError("switch back failed")

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.sdwire.controller.SDWireController", return_value=mock_ctrl
            ):
                with patch("time.sleep"):
                    result = runner.invoke(
                        main,
                        [
                            "sdwire",
                            "cat",
                            "test-sbc-1",
                            "-p",
                            "1",
                            "--path",
                            "/test.txt",
                        ],
                    )

        assert result.exit_code != 0
        assert "Failed to restore SD card to DUT mode" in result.output

    def test_sdwire_info_reports_cleanup_failure(self, runner, plug_off):
        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        sbc.power_plug = MagicMock()
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False
        mock_ctrl.get_disk_info.return_value = {
            "device_total_bytes": 1024,
            "disklabel_type": "msdos",
            "partitions": [],
            "free_space_regions": [],
        }
        mock_ctrl.switch_to_dut.side_effect = RuntimeError("switch back failed")

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.sdwire.controller.SDWireController", return_value=mock_ctrl
            ):
                with patch("time.sleep"):
                    result = runner.invoke(main, ["sdwire", "info", "test-sbc-1"])

        assert result.exit_code != 0
        assert "Failed to restore SD card to DUT mode" in result.output


@pytest.mark.usefixtures("no_sleep")
class TestSdwireWritePowerFlow:
    """Write commands should still attempt power-off before host switching."""

    def test_sdwire_flash_still_powers_off_before_switch(self, runner, tmp_path):
        image = tmp_path / "image.img"
        image.write_bytes(b"img")

        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        sbc.power_plug = MagicMock()
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_power = MagicMock()
        mock_ctrl = MagicMock()
        mock_ctrl.get_block_device.return_value = "/dev/sdb"
        mock_ctrl.flash_image.return_value = {
            "bytes_written": 3,
            "elapsed_seconds": 0.1,
        }

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.power.base.PowerController.from_plug",
                return_value=mock_power,
            ):
                with patch(
                    "labctl.sdwire.controller.SDWireController", return_value=mock_ctrl
                ):
                    result = runner.invoke(
                        main,
                        ["sdwire", "flash", "test-sbc-1", str(image), "--no-reboot"],
                    )

        assert result.exit_code == 0, result.output
        mock_power.power_off.assert_called_once()
        mock_ctrl.switch_to_host.assert_called_once()

    def test_sdwire_update_still_powers_off_before_switch(self, runner, tmp_path):
        source = tmp_path / "kernel.img"
        source.write_bytes(b"img")

        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        sbc.power_plug = MagicMock()
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_power = MagicMock()
        mock_ctrl = MagicMock()
        mock_ctrl.update_files.return_value = {
            "copied": ["kernel.img"],
            "renamed": [],
            "deleted": [],
        }

        with patch("labctl.cli._get_manager", return_value=manager):
            with patch(
                "labctl.power.base.PowerController.from_plug",
                return_value=mock_power,
            ):
                with patch(
                    "labctl.sdwire.controller.SDWireController", return_value=mock_ctrl
                ):
                    result = runner.invoke(
                        main,
                        [
                            "sdwire",
                            "update",
                            "test-sbc-1",
                            "-p",
                            "1",
                            "--copy",
                            f"{source}:kernel.img",
                        ],
                    )

        assert result.exit_code == 0, result.output
        mock_power.power_off.assert_called_once()
        mock_ctrl.switch_to_host.assert_called_once()


class TestProxyCommands:
    """Tests for proxy-related CLI help and guidance text."""

    @staticmethod
    def _proxy_config(tmp_path):
        db_path = tmp_path / "labctl.db"
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            f"database_path: {db_path}\n" "proxy:\n" "  port_base: 5500\n"
        )
        return db_path, config_path

    @staticmethod
    def _seed_proxy_sbc(
        db_path,
        device_path="/dev/lab/proxy-sbc",
        *,
        add_debug_port: bool = False,
    ):
        from labctl.core.manager import get_manager

        manager = get_manager(db_path)
        manager.create_sbc(name="proxy-sbc", project="test")
        sbc = manager.get_sbc_by_name("proxy-sbc")
        manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path=str(device_path),
            tcp_port=4004,
            baud_rate=115200,
            alias="proxy-console",
        )
        if add_debug_port:
            manager.assign_serial_port(
                sbc_id=sbc.id,
                port_type=PortType.DEBUG,
                device_path=str(Path(device_path).with_name("proxy-debug")),
                tcp_port=4014,
                baud_rate=115200,
                alias="proxy-debug",
            )
        return manager

    def test_proxy_group_help(self, runner):
        result = runner.invoke(main, ["proxy", "--help"])
        assert result.exit_code == 0
        assert "Share one SBC's serial console with multiple viewers" in result.output
        assert "start" in result.output
        assert "list" in result.output

    def test_proxy_start_help(self, runner):
        result = runner.invoke(main, ["proxy", "start", "--help"])
        assert result.exit_code == 0
        assert "serial output" in result.output
        assert "direct console port" in result.output
        assert "write access" in result.output
        assert "--allow-write" in result.output
        assert "--exit-on-disconnect" in result.output
        assert "--reconnect" in result.output

    def test_proxy_list_explains_foreground_workflow(self, runner):
        result = runner.invoke(main, ["proxy", "list"])
        assert result.exit_code == 0
        assert "Shared serial-console path" in result.output
        assert "proxy start <sbc>" in result.output

    def test_sessions_explains_proxy_scope(self, runner):
        result = runner.invoke(main, ["sessions"])
        assert result.exit_code == 0
        assert "Shared serial proxy only" in result.output
        assert "serial_capture" in result.output
        assert "proxy start <sbc>" in result.output

    def test_proxy_start_reports_port_in_use_cleanly(self, tmp_path, monkeypatch):
        db_path, config_path = self._proxy_config(tmp_path)
        self._seed_proxy_sbc(db_path)

        class FakeProxy:
            def __init__(self, *args, **kwargs):
                pass

            async def start(self):
                raise OSError(errno.EADDRINUSE, "address already in use")

            async def stop(self):
                return None

        monkeypatch.setattr("labctl.serial.proxy.SerialProxy", FakeProxy)

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["-c", str(config_path), "proxy", "start", "proxy-sbc", "--port", "5500"],
        )

        assert result.exit_code != 0
        assert "already in use" in result.output
        assert "--port" in result.output

    def test_proxy_start_is_read_only_by_default(self, runner, tmp_path, monkeypatch):
        db_path, config_path = self._proxy_config(tmp_path)
        self._seed_proxy_sbc(db_path)

        class FakeProxy:
            def __init__(self, *args, **kwargs):
                self.is_running = False

            async def start(self):
                return None

            async def stop(self):
                return None

        monkeypatch.setattr("labctl.serial.proxy.SerialProxy", FakeProxy)

        result = runner.invoke(
            main,
            ["-c", str(config_path), "proxy", "start", "proxy-sbc", "--port", "5500"],
        )

        assert result.exit_code == 0
        assert "write access: disabled (read-only)" in result.output
        assert "This proxy is read-only" in result.output

    def test_proxy_start_allow_write_changes_guidance(
        self, runner, tmp_path, monkeypatch
    ):
        db_path, config_path = self._proxy_config(tmp_path)
        self._seed_proxy_sbc(db_path)

        class FakeProxy:
            def __init__(self, *args, **kwargs):
                self.is_running = False

            async def start(self):
                return None

            async def stop(self):
                return None

        monkeypatch.setattr("labctl.serial.proxy.SerialProxy", FakeProxy)

        result = runner.invoke(
            main,
            [
                "-c",
                str(config_path),
                "proxy",
                "start",
                "proxy-sbc",
                "--port",
                "5500",
                "--allow-write",
            ],
        )

        assert result.exit_code == 0
        assert "write access: enabled" in result.output
        assert "write policy: first" in result.output
        assert "The first client to type" in result.output

    def test_connect_refuses_when_proxy_is_active(self, runner, tmp_path):
        from labctl.serial.proxy import write_proxy_state

        db_path, config_path = self._proxy_config(tmp_path)
        log_dir = tmp_path / "logs"
        config_path.write_text(
            f"database_path: {db_path}\nproxy:\n  log_dir: {log_dir}\n"
        )

        self._seed_proxy_sbc(db_path)
        write_proxy_state(
            name="proxy-sbc",
            log_dir=log_dir,
            proxy_port=5500,
            ser2net_port=4004,
            allow_write=False,
        )

        result = runner.invoke(
            main, ["-c", str(config_path), "connect", "proxy-console"]
        )

        assert result.exit_code != 0
        assert "Shared proxy is active" in result.output
        assert "Refusing direct 'connect' access" in result.output
        assert "nc localhost 5500" in result.output

    def test_connect_refuses_when_proxy_is_active_for_sbc_name(self, runner, tmp_path):
        from labctl.serial.proxy import write_proxy_state

        db_path, config_path = self._proxy_config(tmp_path)
        log_dir = tmp_path / "logs"
        config_path.write_text(
            f"database_path: {db_path}\nproxy:\n  log_dir: {log_dir}\n"
        )

        self._seed_proxy_sbc(db_path)
        write_proxy_state(
            name="proxy-sbc",
            log_dir=log_dir,
            proxy_port=5500,
            ser2net_port=4004,
            allow_write=False,
        )

        result = runner.invoke(main, ["-c", str(config_path), "connect", "proxy-sbc"])

        assert result.exit_code != 0
        assert "Refusing direct 'connect' access" in result.output
        assert "nc localhost 5500" in result.output

    def test_connect_refuses_when_proxy_is_active_for_device_path(
        self, runner, tmp_path
    ):
        from labctl.serial.proxy import write_proxy_state

        db_path, config_path = self._proxy_config(tmp_path)
        log_dir = tmp_path / "logs"
        device_path = tmp_path / "proxy-sbc"
        real_device_path = tmp_path / "ttyUSB0"
        real_device_path.write_text("")
        device_path.symlink_to(real_device_path)
        config_path.write_text(
            f"database_path: {db_path}\nproxy:\n  log_dir: {log_dir}\n"
        )

        self._seed_proxy_sbc(db_path, device_path=device_path)
        write_proxy_state(
            name="proxy-sbc",
            log_dir=log_dir,
            proxy_port=5500,
            ser2net_port=4004,
            allow_write=False,
        )

        result = runner.invoke(
            main, ["-c", str(config_path), "connect", str(real_device_path)]
        )

        assert result.exit_code != 0
        assert "Refusing direct 'connect' access" in result.output
        assert "nc localhost 5500" in result.output

    def test_connect_allows_non_console_alias_when_proxy_is_active(
        self, runner, tmp_path, monkeypatch
    ):
        from labctl.serial.proxy import write_proxy_state

        db_path, config_path = self._proxy_config(tmp_path)
        log_dir = tmp_path / "logs"
        config_path.write_text(
            f"database_path: {db_path}\nproxy:\n  log_dir: {log_dir}\n"
        )

        self._seed_proxy_sbc(db_path, add_debug_port=True)
        write_proxy_state(
            name="proxy-sbc",
            log_dir=log_dir,
            proxy_port=5500,
            ser2net_port=4004,
            allow_write=False,
        )

        calls = []

        def fake_connect_tcp(host, port):
            calls.append((host, port))

        monkeypatch.setattr("labctl.cli._connect_tcp", fake_connect_tcp)

        result = runner.invoke(main, ["-c", str(config_path), "connect", "proxy-debug"])

        assert result.exit_code == 0
        assert calls == [("localhost", 4014)]
        assert "Refusing direct 'connect' access" not in result.output

    def test_console_refuses_when_proxy_is_active(self, runner, tmp_path):
        from labctl.serial.proxy import write_proxy_state

        db_path, config_path = self._proxy_config(tmp_path)
        log_dir = tmp_path / "logs"
        config_path.write_text(
            f"database_path: {db_path}\nproxy:\n  log_dir: {log_dir}\n"
        )

        self._seed_proxy_sbc(db_path)
        write_proxy_state(
            name="proxy-sbc",
            log_dir=log_dir,
            proxy_port=5500,
            ser2net_port=4004,
            allow_write=False,
        )

        result = runner.invoke(main, ["-c", str(config_path), "console", "proxy-sbc"])

        assert result.exit_code != 0
        assert "Shared proxy is active" in result.output
        assert "Refusing direct 'console' access" in result.output
        assert "telnet localhost 5500" in result.output

    def test_console_refuses_when_proxy_is_active_and_ser2net_disabled(
        self, runner, tmp_path
    ):
        from labctl.serial.proxy import write_proxy_state

        db_path, _ = self._proxy_config(tmp_path)
        log_dir = tmp_path / "logs"
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            f"database_path: {db_path}\n"
            "ser2net:\n"
            "  enabled: false\n"
            "proxy:\n"
            f"  log_dir: {log_dir}\n"
        )

        self._seed_proxy_sbc(db_path)
        write_proxy_state(
            name="proxy-sbc",
            log_dir=log_dir,
            proxy_port=5500,
            ser2net_port=4004,
            allow_write=False,
        )

        result = runner.invoke(main, ["-c", str(config_path), "console", "proxy-sbc"])

        assert result.exit_code != 0
        assert "Shared proxy is active" in result.output
        assert "Refusing direct 'console' access" in result.output
        assert "telnet localhost 5500" in result.output

    def test_console_allows_non_console_type_when_proxy_is_active(
        self, runner, tmp_path, monkeypatch
    ):
        from labctl.serial.proxy import write_proxy_state

        db_path, config_path = self._proxy_config(tmp_path)
        log_dir = tmp_path / "logs"
        config_path.write_text(
            f"database_path: {db_path}\nproxy:\n  log_dir: {log_dir}\n"
        )

        self._seed_proxy_sbc(db_path, add_debug_port=True)
        write_proxy_state(
            name="proxy-sbc",
            log_dir=log_dir,
            proxy_port=5500,
            ser2net_port=4004,
            allow_write=False,
        )

        calls = []

        def fake_connect_tcp(host, port):
            calls.append((host, port))

        monkeypatch.setattr("labctl.cli._connect_tcp", fake_connect_tcp)

        result = runner.invoke(
            main, ["-c", str(config_path), "console", "proxy-sbc", "--type", "debug"]
        )

        assert result.exit_code == 0
        assert calls == [("localhost", 4014)]
        assert "Refusing direct 'console' access" not in result.output


@pytest.fixture
def claim_runner(tmp_path, monkeypatch):
    """CLI runner with a throwaway DB so claim commands write nowhere real."""
    db_path = tmp_path / "labctl.db"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"database_path: {db_path}\n"
        "claims:\n"
        "  enabled: true\n"
        "  default_duration_minutes: 30\n"
        "  max_duration_minutes: 60\n"
        "  min_duration_minutes: 1\n"
        "  grace_period_seconds: 0\n"
    )

    # Every CLI invocation creates a fresh manager from config — we
    # seed the DB via a manager instance up front.
    from labctl.core.manager import get_manager

    manager = get_manager(db_path)
    manager.create_sbc(name="pi-5-1", project="test")
    manager.create_sbc(name="pi-5-2", project="test")

    runner = CliRunner()
    return runner, config_path, manager


class TestClaimCommands:
    """Integration tests for claim/release/renew/claims CLI commands."""

    def test_claim_and_release_round_trip(self, claim_runner):
        runner, config, manager = claim_runner

        result = runner.invoke(
            main,
            ["-c", str(config), "claim", "pi-5-1", "-d", "10m", "-r", "bringup"],
        )
        assert result.exit_code == 0, result.output
        assert "Claimed 'pi-5-1'" in result.output

        result = runner.invoke(main, ["-c", str(config), "claims", "list"])
        assert result.exit_code == 0
        assert "pi-5-1" in result.output

        result = runner.invoke(main, ["-c", str(config), "release", "pi-5-1"])
        assert result.exit_code == 0

        result = runner.invoke(main, ["-c", str(config), "claims", "list"])
        assert result.exit_code == 0
        assert "No active claims" in result.output

    def test_session_claim_shown_as_held_for_its_session(self, claim_runner):
        """#73: an MCP session claim's deadline is its heartbeat window."""
        runner, config, manager = claim_runner
        manager.claim_sbc(
            sbc_name="pi-5-1",
            agent_name="mcp-agent",
            session_id="mcp-stdio:1-1",
            session_kind="mcp-stdio",
            duration_seconds=1800,
            reason="long run",
            hold="session",
        )
        result = runner.invoke(main, ["-c", str(config), "claims", "list"])
        assert result.exit_code == 0, result.output
        assert "held for its session" in result.output
        assert "remaining" not in result.output
        result = runner.invoke(main, ["-c", str(config), "status"])
        assert "mcp-agent (session)" in result.output

    def test_renew_show_history_and_stats(self, claim_runner):
        runner, config, manager = claim_runner

        result = runner.invoke(
            main,
            ["-c", str(config), "claim", "pi-5-1", "-d", "10m", "-r", "bringup"],
        )
        assert result.exit_code == 0, result.output

        result = runner.invoke(
            main,
            ["-c", str(config), "renew", "pi-5-1", "-d", "20m"],
        )
        assert result.exit_code == 0, result.output
        assert "Renewed claim on 'pi-5-1'" in result.output

        result = runner.invoke(main, ["-c", str(config), "claims", "show", "pi-5-1"])
        assert result.exit_code == 0, result.output
        assert "held by" in result.output
        assert "reason: bringup" in result.output
        assert "renewed 1x" in result.output

        result = runner.invoke(main, ["-c", str(config), "release", "pi-5-1"])
        assert result.exit_code == 0, result.output

        result = runner.invoke(
            main,
            ["-c", str(config), "claims", "history", "pi-5-1"],
        )
        assert result.exit_code == 0, result.output
        assert "Last 1 claim(s) on 'pi-5-1':" in result.output
        assert "[released]" in result.output
        assert "reason: bringup" in result.output

        result = runner.invoke(main, ["-c", str(config), "claims", "stats"])
        assert result.exit_code == 0, result.output
        assert "Total claims:" in result.output
        assert "Released:" in result.output

    def test_claim_duration_out_of_bounds(self, claim_runner):
        runner, config, _ = claim_runner
        # Config max is 60 minutes; 4h should be rejected.
        result = runner.invoke(
            main,
            ["-c", str(config), "claim", "pi-5-1", "-d", "4h", "-r", "too long"],
        )
        assert result.exit_code != 0
        assert "out of bounds" in result.output.lower()

    def test_claim_conflict_exit_nonzero(self, claim_runner):
        runner, config, manager = claim_runner
        # First claim via manager (different session id)
        manager.claim_sbc(
            sbc_name="pi-5-1",
            agent_name="other",
            session_id="cli-someone-else@host",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        result = runner.invoke(
            main,
            ["-c", str(config), "claim", "pi-5-1", "-r", "mine"],
        )
        assert result.exit_code != 0
        assert "is claimed by 'other'" in result.output

    def test_force_release_overrides(self, claim_runner):
        runner, config, manager = claim_runner
        manager.claim_sbc(
            sbc_name="pi-5-1",
            agent_name="other",
            session_id="cli-someone-else@host",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        result = runner.invoke(
            main,
            [
                "-c",
                str(config),
                "force-release",
                "pi-5-1",
                "-r",
                "operator takeover",
            ],
        )
        assert result.exit_code == 0
        assert manager.get_active_claim("pi-5-1") is None

    def test_request_release_records_request(self, claim_runner):
        runner, config, manager = claim_runner
        manager.claim_sbc(
            sbc_name="pi-5-1",
            agent_name="other",
            session_id="cli-someone-else@host",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        result = runner.invoke(
            main,
            [
                "-c",
                str(config),
                "request-release",
                "pi-5-1",
                "-r",
                "need the bench",
            ],
        )
        assert result.exit_code == 0
        claim = manager.get_active_claim("pi-5-1")
        assert len(claim.pending_requests) == 1

        result = runner.invoke(main, ["-c", str(config), "claims", "show", "pi-5-1"])
        assert result.exit_code == 0, result.output
        assert "request from" in result.output
        assert "need the bench" in result.output

    def test_status_surfaces_claim(self, claim_runner):
        runner, config, manager = claim_runner
        manager.claim_sbc(
            sbc_name="pi-5-1",
            agent_name="other-agent",
            session_id="cli-x@h",
            session_kind="cli",
            duration_seconds=600,
            reason="bringup",
        )
        result = runner.invoke(main, ["-c", str(config), "status"])
        assert result.exit_code == 0
        assert "other-agent" in result.output
        assert "CLAIM" in result.output

    def test_remove_blocked_by_claim_without_force(self, claim_runner):
        runner, config, manager = claim_runner
        manager.claim_sbc(
            sbc_name="pi-5-1",
            agent_name="holder",
            session_id="cli-x@h",
            session_kind="cli",
            duration_seconds=600,
            reason="r",
        )
        result = runner.invoke(
            main,
            ["-c", str(config), "remove", "pi-5-1", "--yes"],
        )
        assert result.exit_code != 0
        assert "claimed" in result.output.lower()
        assert manager.get_sbc_by_name("pi-5-1") is not None

    def test_remove_force_succeeds_while_claimed(self, claim_runner):
        runner, config, manager = claim_runner
        manager.claim_sbc(
            sbc_name="pi-5-2",
            agent_name="holder",
            session_id="cli-x@h",
            session_kind="cli",
            duration_seconds=600,
            reason="r",
        )
        result = runner.invoke(
            main,
            ["-c", str(config), "remove", "pi-5-2", "--yes", "--force"],
        )
        assert result.exit_code == 0
        assert manager.get_sbc_by_name("pi-5-2") is None

    def test_claims_expire_sweeps(self, claim_runner, clock):
        """labctl claims expire releases past-deadline claims."""
        runner, config, manager = claim_runner
        manager.claim_sbc(
            sbc_name="pi-5-1",
            agent_name="short",
            session_id="cli-x@h",
            session_kind="cli",
            duration_seconds=1,
            reason="short",
        )
        clock.advance(1.2)
        result = runner.invoke(
            main,
            ["-c", str(config), "claims", "expire"],
        )
        assert result.exit_code == 0
        assert "expired" in result.output.lower() or "Released" in result.output
        assert manager.get_active_claim("pi-5-1") is None


@pytest.fixture
def activity_runner(tmp_path):
    """CLI runner with a throwaway DB for activity-tail tests."""
    db_path = tmp_path / "labctl.db"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"database_path: {db_path}\n")

    from labctl.core.manager import get_manager

    manager = get_manager(db_path)
    runner = CliRunner()
    return runner, config_path, manager


class TestActivityCommands:
    """Integration tests for activity-stream CLI commands."""

    def test_activity_tail_lists_events(self, activity_runner):
        runner, config, manager = activity_runner
        with audit.activity_context("cli:alice", "cli"):
            manager.create_sbc(name="activity-pi", project="test")

        result = runner.invoke(main, ["-c", str(config), "activity", "tail"])

        assert result.exit_code == 0
        assert "create" in result.output
        assert "activity-pi" in result.output
        assert "cli:alice" in result.output

    def test_activity_tail_filters_by_actor(self, activity_runner):
        runner, config, manager = activity_runner
        with audit.activity_context("cli:alice", "cli"):
            manager.create_sbc(name="alice-pi", project="test")
        with audit.activity_context("cli:bob", "cli"):
            manager.create_sbc(name="bob-pi", project="test")

        result = runner.invoke(
            main,
            ["-c", str(config), "activity", "tail", "--actor", "cli:alice"],
        )

        assert result.exit_code == 0
        assert "alice-pi" in result.output
        assert "bob-pi" not in result.output

    def test_activity_export_ndjson(self, activity_runner):
        runner, config, manager = activity_runner
        with audit.activity_context("cli:alice", "cli"):
            manager.create_sbc(name="export-pi", project="test")

        result = runner.invoke(
            main,
            ["-c", str(config), "activity", "export", "--format", "ndjson"],
        )

        assert result.exit_code == 0
        lines = [line for line in result.output.splitlines() if line.strip()]
        assert lines
        payload = __import__("json").loads(lines[-1])
        assert payload["entity_name"] == "export-pi"
        assert payload["actor"] == "cli:alice"


# ---------------------------------------------------------------------------
# `labctl connect` raw-mode TTY / Ctrl+] escape state machine
# ---------------------------------------------------------------------------


class TestConnectEscapeStateMachine:
    """Pure-function tests for the Ctrl+] escape parser used by raw-mode
    `labctl connect`. No sockets, no terminals — just byte handling."""

    def setup_method(self):
        from labctl.cli import _process_keystrokes

        self.process = _process_keystrokes

    def test_plain_input_passes_through(self):
        out, escape, exit_ = self.process(b"hello", False)
        assert out == b"hello"
        assert escape is False
        assert exit_ is False

    def test_single_escape_sets_pending_state(self):
        """A trailing Ctrl+] in a chunk must set in_escape for the next read."""
        out, escape, exit_ = self.process(b"\x1d", False)
        assert out == b""
        assert escape is True
        assert exit_ is False

    def test_escape_then_q_exits(self):
        """Ctrl+] q in one chunk → exit."""
        out, escape, exit_ = self.process(b"\x1dq", False)
        assert exit_ is True

    def test_escape_then_q_split_across_chunks(self):
        """Common boot-menu typing pattern: keys arrive byte-by-byte."""
        out1, escape1, exit1 = self.process(b"\x1d", False)
        assert escape1 is True and exit1 is False
        out2, escape2, exit2 = self.process(b"q", escape1)
        assert exit2 is True
        assert escape2 is False

    def test_escape_then_ctrl_backslash_also_exits(self):
        out, escape, exit_ = self.process(b"\x1d\x1c", False)
        assert exit_ is True

    def test_doubled_escape_sends_one_literal(self):
        """Ctrl+] Ctrl+] → forward one literal Ctrl+] to the remote."""
        out, escape, exit_ = self.process(b"\x1d\x1d", False)
        assert out == b"\x1d"
        assert escape is False
        assert exit_ is False

    def test_escape_then_other_byte_forwards_both(self):
        """Ctrl+] X (X != q/Q/Ctrl+\\/Ctrl+]) → forward Ctrl+] then X."""
        out, escape, exit_ = self.process(b"\x1da", False)
        assert out == b"\x1da"
        assert escape is False
        assert exit_ is False

    def test_text_before_and_after_escape_in_one_chunk(self):
        """Ensure the parser reads bytes left-to-right within a chunk."""
        out, escape, exit_ = self.process(b"hi\x1dabye", False)
        assert out == b"hi\x1dabye"
        assert escape is False
        assert exit_ is False

    def test_typing_before_escape_then_q_in_next_chunk(self):
        """Pre-escape text is forwarded; q in next chunk still exits."""
        out1, escape1, exit1 = self.process(b"foo\x1d", False)
        assert out1 == b"foo"
        assert escape1 is True and exit1 is False
        out2, escape2, exit2 = self.process(b"q", escape1)
        assert out2 == b""
        assert exit2 is True


class TestConnectTcpDispatch:
    """`_connect_tcp` picks raw mode for TTYs, subprocess fallback otherwise."""

    def test_non_tty_stdin_falls_back_to_subprocess(self, monkeypatch):
        from labctl import cli

        calls = []
        monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
        monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(
            cli.subprocess, "run", lambda *a, **k: calls.append(("run", a, k))
        )

        # Sentinel that fails the test if the raw path is taken.
        def boom(*a, **k):
            raise AssertionError("Should not enter raw mode for non-TTY stdin")

        monkeypatch.setattr(cli, "_connect_tcp_raw", boom)
        cli._connect_tcp("localhost", 4007)

        assert calls, "subprocess fallback should have been invoked"
        # First positional arg is the argv list.
        argv = calls[0][1][0]
        assert argv == ["nc", "localhost", "4007"]

    def test_non_tty_stdout_also_falls_back(self, monkeypatch):
        """If stdout is redirected to a file, raw mode is unsafe."""
        from labctl import cli

        calls = []
        monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: False)
        monkeypatch.setattr(
            cli.subprocess, "run", lambda *a, **k: calls.append(("run", a, k))
        )
        monkeypatch.setattr(
            cli,
            "_connect_tcp_raw",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("Should not enter raw mode")
            ),
        )

        cli._connect_tcp("localhost", 4007)
        assert calls

    def test_tty_stdio_uses_raw_mode(self, monkeypatch):
        from labctl import cli

        called = []
        monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(cli, "_connect_tcp_raw", lambda h, p: called.append((h, p)))
        # Should NOT be invoked.
        monkeypatch.setattr(
            cli.subprocess,
            "run",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("Should not call subprocess from TTY path")
            ),
        )

        cli._connect_tcp("localhost", 4007)
        assert called == [("localhost", 4007)]


# ---------------------------------------------------------------------------
# `labctl status --fast` reads cached power state, never hits the network
# ---------------------------------------------------------------------------


class TestStatusFastMode:
    """`--fast` renders from sbcs.last_power_state without live probes."""

    def _write_config(self, tmp_path, db_path):
        config_path = tmp_path / "config.yaml"
        config_path.write_text(f"database_path: {db_path}\n")
        return config_path

    def _seed_sbc(
        self,
        db_path,
        *,
        name="fast-sbc",
        plug=True,
        last_power_state=None,
        age_seconds=None,
    ):
        from labctl.core.database import Database
        from labctl.core.manager import ResourceManager
        from labctl.core.models import PlugType

        d = Database(db_path)
        d.initialize()
        m = ResourceManager(d)
        sbc = m.create_sbc(name=name)
        if plug:
            m.assign_power_plug(sbc.id, PlugType.TASMOTA, address="10.0.0.1")
        if last_power_state is not None:
            m.update_power_observation(sbc.id, last_power_state)
            if age_seconds is not None:
                # Backdate the cached timestamp so we can assert staleness.
                from datetime import datetime, timedelta, timezone

                ts = (
                    datetime.now(timezone.utc).replace(tzinfo=None)
                    - timedelta(seconds=age_seconds)
                ).strftime("%Y-%m-%d %H:%M:%S")
                d.execute_modify(
                    "UPDATE sbcs SET last_power_at = ? WHERE id = ?", (ts, sbc.id)
                )
        return sbc

    def test_fast_does_not_call_live_probe(self, runner, tmp_path, monkeypatch):
        from labctl import cli

        db_path = tmp_path / "labctl.db"
        config_path = self._write_config(tmp_path, db_path)
        self._seed_sbc(db_path, last_power_state="on")

        # Sentinel: live probe would break the test.
        def boom(*a, **k):
            raise AssertionError("Live probe must not run in --fast mode")

        monkeypatch.setattr(cli, "_collect_status_power_states", boom)

        result = runner.invoke(cli.main, ["-c", str(config_path), "status", "--fast"])
        assert result.exit_code == 0, result.output
        assert "fast-sbc" in result.output
        assert "ON" in result.output

    def test_fast_renders_cached_off(self, runner, tmp_path):
        from labctl import cli

        db_path = tmp_path / "labctl.db"
        config_path = self._write_config(tmp_path, db_path)
        self._seed_sbc(db_path, last_power_state="off")

        result = runner.invoke(cli.main, ["-c", str(config_path), "status", "--fast"])
        assert result.exit_code == 0
        assert "OFF" in result.output

    def test_fast_marks_stale_observation_dim(self, runner, tmp_path):
        """Readings older than 2× monitor interval are dimmed."""
        from labctl import cli

        db_path = tmp_path / "labctl.db"
        config_path = self._write_config(tmp_path, db_path)
        # 5 minutes old → well past the 2-minute threshold
        self._seed_sbc(db_path, last_power_state="on", age_seconds=300)

        # color=True so CliRunner preserves the ANSI escape we assert on.
        result = runner.invoke(
            cli.main, ["-c", str(config_path), "status", "--fast"], color=True
        )
        assert result.exit_code == 0
        # Dim attribute is ANSI \x1b[2m
        assert "\x1b[2m" in result.output

    def test_fast_shows_dash_when_no_observation(self, runner, tmp_path, monkeypatch):
        from labctl import cli

        db_path = tmp_path / "labctl.db"
        config_path = self._write_config(tmp_path, db_path)
        self._seed_sbc(db_path, last_power_state=None)

        # Make sure live probe doesn't run.
        monkeypatch.setattr(
            cli,
            "_collect_status_power_states",
            lambda *a, **k: pytest.fail("should not probe"),
        )

        result = runner.invoke(cli.main, ["-c", str(config_path), "status", "--fast"])
        assert result.exit_code == 0
        # SBC line present, but POWER column should be "-"
        line = next(ln for ln in result.output.splitlines() if "fast-sbc" in ln)
        # The POWER column sits between the IP column and the CLAIM column.
        # Strip ANSI to make the assertion robust.
        import re

        clean = re.sub(r"\x1b\[[0-9;]*m", "", line)
        # Anything other than ON/OFF/? in the POWER column is fine; require dash.
        assert " - " in clean

    def test_default_mode_still_calls_live_probe(self, runner, tmp_path, monkeypatch):
        """Sanity: omitting --fast falls through to the live path."""
        from labctl import cli

        db_path = tmp_path / "labctl.db"
        config_path = self._write_config(tmp_path, db_path)
        self._seed_sbc(db_path, last_power_state="on")

        called: list = []

        def fake_collect(sbcs, reset):
            called.append(len(list(sbcs)))
            return {sbc.name: "ON" for sbc in sbcs}

        monkeypatch.setattr(cli, "_collect_status_power_states", fake_collect)

        result = runner.invoke(cli.main, ["-c", str(config_path), "status"])
        assert result.exit_code == 0, result.output
        assert called, "live probe path should run without --fast"


class TestSdwireReadInPlace:
    """CLI sdwire ls/cat/info mirror the MCP read tools (#41 review 2): a
    card already on the host is read in place with no power check;
    otherwise the board must be confirmed off, or --force."""

    def _run(self, runner, args, *, on_host, plug=None, state=None):
        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.power_plug = plug
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        ctrl = MagicMock()
        ctrl.card_on_host.return_value = on_host
        ctrl.list_files.return_value = {"entries": []}
        ctrl.read_file.return_value = {"content": "x", "encoding": "text"}
        ctrl.get_disk_info.return_value = {"partitions": []}
        power = MagicMock()
        power.get_state.return_value = state
        with (
            patch("labctl.cli._get_manager", return_value=manager),
            patch("labctl.sdwire.controller.SDWireController", return_value=ctrl),
            patch("labctl.power.PowerController.from_plug", return_value=power),
            patch("time.sleep"),
        ):
            result = runner.invoke(main, ["sdwire", *args])
        return result, ctrl

    READS = [
        ["ls", "test-sbc-1", "-p", "1"],
        ["cat", "test-sbc-1", "-p", "1", "--path", "/x"],
        ["info", "test-sbc-1"],
    ]

    @pytest.mark.parametrize("args", READS)
    def test_card_on_host_read_in_place_without_plug(self, runner, args):
        result, ctrl = self._run(runner, args, on_host=True)
        assert result.exit_code == 0, result.output
        ctrl.switch_to_host.assert_not_called()
        ctrl.switch_to_dut.assert_not_called()

    @pytest.mark.parametrize("args", READS)
    def test_no_plug_refused_with_accurate_hint(self, runner, args):
        result, ctrl = self._run(runner, args, on_host=False)
        assert result.exit_code == 1
        assert "test-sbc-1 has no power plug" in result.output
        assert "rerun with --force" in result.output
        assert "labctl sdwire host test-sbc-1 --force" in result.output
        ctrl.switch_to_host.assert_not_called()

    @pytest.mark.parametrize("args", READS)
    def test_force_switches_and_restores(self, runner, args):
        result, ctrl = self._run(runner, [*args, "--force"], on_host=False)
        assert result.exit_code == 0, result.output
        ctrl.switch_to_host.assert_called_once()
        ctrl.switch_to_dut.assert_called_once()

    @pytest.mark.parametrize("args", READS)
    def test_board_off_switches_and_restores(self, runner, args):
        from labctl.power.base import PowerState

        result, ctrl = self._run(
            runner, args, on_host=False, plug=MagicMock(), state=PowerState.OFF
        )
        assert result.exit_code == 0, result.output
        ctrl.switch_to_host.assert_called_once()
        ctrl.switch_to_dut.assert_called_once()

    def test_powered_on_refused_with_force_hint(self, runner):
        from labctl.power.base import PowerState

        result, ctrl = self._run(
            runner, self.READS[0], on_host=False, plug=MagicMock(), state=PowerState.ON
        )
        assert result.exit_code == 1
        assert "test-sbc-1 is powered on" in result.output
        assert "Use --force to override" in result.output
        ctrl.switch_to_host.assert_not_called()


class TestPortAssignBaseTcpPort:
    """serial.base_tcp_port sets where `port assign` auto-assignment starts."""

    def test_auto_assign_starts_at_configured_base(self, tmp_path):
        from labctl.core.manager import get_manager

        db_path = tmp_path / "labctl.db"
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            f"database_path: {db_path}\nserial:\n  base_tcp_port: 6100\n"
        )
        manager = get_manager(db_path)
        manager.create_sbc(name="pi-1")

        result = CliRunner().invoke(
            main,
            ["-c", str(config_path), "port", "assign", "pi-1", "console", "/dev/x"],
        )
        assert result.exit_code == 0, result.output
        assert "tcp:6100" in result.output or "6100" in result.output
        port = manager.get_sbc_by_name("pi-1").serial_ports[0]
        assert port.tcp_port == 6100


class TestSer2netGenerate:
    """`ser2net generate`: --install writes ser2net.config_file; a port with
    no TCP port gets the next free one from serial.base_tcp_port."""

    def _lab(self, tmp_path, base=5100):
        from labctl.core.manager import get_manager

        db_path = tmp_path / "lab.db"
        target = tmp_path / "ser2net.yaml"
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            f"database_path: {db_path}\n"
            f"serial:\n  base_tcp_port: {base}\n"
            f"ser2net:\n  config_file: {target}\n"
        )
        manager = get_manager(db_path, base_tcp_port=base)
        for name in ("a", "b", "c"):
            sbc = manager.create_sbc(name=name)
            manager.assign_serial_port(sbc.id, PortType.CONSOLE, f"/dev/lab/{name}")
        return cfg, target, manager

    def test_install_writes_configured_path(self, runner, tmp_path):
        cfg, target, _ = self._lab(tmp_path)
        result = runner.invoke(
            main, ["-c", str(cfg), "ser2net", "generate", "--install"]
        )
        assert result.exit_code == 0, result.output
        assert f"Installed ser2net config to {target}" in result.output
        assert "/dev/lab/a" in target.read_text()

    def test_install_refuses_symlink(self, runner, tmp_path):
        cfg, target, _ = self._lab(tmp_path)
        victim = tmp_path / "victim"
        victim.write_text("keep\n")
        target.symlink_to(victim)
        result = runner.invoke(
            main, ["-c", str(cfg), "ser2net", "generate", "--install"]
        )
        assert result.exit_code == 1
        assert f"not writing {target}" in result.output
        assert victim.read_text() == "keep\n"

    def _drop_tcp_ports(self, manager):
        """Rows saved without a TCP port (the column is nullable)."""
        manager.db.execute_modify(
            "UPDATE serial_ports SET tcp_port = NULL WHERE device_path != ?",
            ("/dev/lab/a",),
        )

    def _tcp_ports(self, manager):
        return {p.device_path: p.tcp_port for p in manager.list_serial_ports()}

    def test_preview_shows_would_assign_and_saves_nothing(self, tmp_path):
        cfg, _, manager = self._lab(tmp_path, base=5100)
        self._drop_tcp_ports(manager)
        result = CliRunner().invoke(main, ["-c", str(cfg), "ser2net", "generate"])
        assert result.exit_code == 0, result.output
        # a keeps 5100; b and c are left out of the config, not given 4000.
        assert "localhost,5100\n" in result.stdout
        assert "/dev/lab/b" not in result.stdout
        assert "4000" not in result.stdout
        assert "Would assign TCP port 5101 to b console (/dev/lab/b)" in result.stderr
        assert "Would assign TCP port 5102 to c console (/dev/lab/c)" in result.stderr
        assert self._tcp_ports(manager) == {
            "/dev/lab/a": 5100,
            "/dev/lab/b": None,
            "/dev/lab/c": None,
        }

    def test_install_assigns_and_saves(self, runner, tmp_path):
        cfg, target, manager = self._lab(tmp_path, base=5100)
        self._drop_tcp_ports(manager)
        result = runner.invoke(
            main, ["-c", str(cfg), "ser2net", "generate", "--install"]
        )
        assert result.exit_code == 0, result.output
        assert "Assigned TCP port 5101 to b console (/dev/lab/b)" in result.output
        assert "Assigned TCP port 5102 to c console (/dev/lab/c)" in result.output
        assert self._tcp_ports(manager) == {
            "/dev/lab/a": 5100,
            "/dev/lab/b": 5101,
            "/dev/lab/c": 5102,
        }
        text = target.read_text()
        for port in (5100, 5101, 5102):
            assert f"localhost,{port}\n" in text

    def test_install_refuses_past_65535(self, runner, tmp_path):
        cfg, target, manager = self._lab(tmp_path, base=5100)
        self._drop_tcp_ports(manager)
        manager.db.execute_modify(
            "UPDATE serial_ports SET tcp_port = 65535 WHERE device_path = ?",
            ("/dev/lab/a",),
        )
        result = runner.invoke(
            main, ["-c", str(cfg), "ser2net", "generate", "--install"]
        )
        assert result.exit_code == 1
        assert "No TCP port left to auto-assign" in result.output
        assert "skipped b console (/dev/lab/b): no TCP port saved" in result.output
        assert "2 port(s) skipped after an error" in result.output
        # The config is still written, with the ports that have one.
        text = target.read_text()
        assert "localhost,65535\n" in text
        assert "/dev/lab/b" not in text
        assert self._tcp_ports(manager)["/dev/lab/b"] is None

    def test_install_error_on_one_port_keeps_going(self, runner, tmp_path):
        """A failure saving one port skips it (reported like a claimed
        port); the others are saved and written, and the exit is 1."""
        from labctl.core.manager import ResourceManager

        cfg, target, manager = self._lab(tmp_path, base=5100)
        self._drop_tcp_ports(manager)
        real = ResourceManager.assign_serial_port

        def flaky(self, *args, **kwargs):
            if kwargs.get("device_path") == "/dev/lab/b":
                raise ValueError("disk on fire")
            return real(self, *args, **kwargs)

        with patch.object(ResourceManager, "assign_serial_port", flaky):
            result = runner.invoke(
                main, ["-c", str(cfg), "ser2net", "generate", "--install"]
            )
        assert result.exit_code == 1
        assert (
            "skipped b console (/dev/lab/b): no TCP port saved: disk on fire"
        ) in result.output
        assert "Assigned TCP port 5101 to c console (/dev/lab/c)" in result.output
        assert "1 port(s) skipped after an error" in result.output
        assert self._tcp_ports(manager) == {
            "/dev/lab/a": 5100,
            "/dev/lab/b": None,
            "/dev/lab/c": 5101,
        }
        text = target.read_text()
        assert "localhost,5101\n" in text and "/dev/lab/b" not in text

    def test_permission_message_names_configured_path(self, runner, tmp_path):
        cfg, target, _ = self._lab(tmp_path)
        with patch(
            "labctl.cli.write_ser2net_config", side_effect=PermissionError(13, "no")
        ):
            result = runner.invoke(
                main, ["-c", str(cfg), "ser2net", "generate", "--install"]
            )
        assert result.exit_code == 1
        assert f"permission denied writing {target}" in result.output
        assert "install-services.sh" not in result.output

    def test_unwritable_config_saves_nothing(self, runner, tmp_path):
        """The config's writability is checked before any TCP port is
        saved: a refused write leaves the database as it was."""
        cfg, target, manager = self._lab(tmp_path, base=5100)
        self._drop_tcp_ports(manager)
        etc = tmp_path / "etc"
        etc.mkdir()
        cfg.write_text(cfg.read_text().replace(str(target), str(etc / "ser2net.yaml")))
        etc.chmod(0o555)
        try:
            result = runner.invoke(
                main, ["-c", str(cfg), "ser2net", "generate", "--install"]
            )
        finally:
            etc.chmod(0o755)
        assert result.exit_code == 1
        assert "doesn't exist yet" in result.output
        assert "Assigned" not in result.output
        assert self._tcp_ports(manager)["/dev/lab/b"] is None

    def test_rows_reread_before_each_save(self, runner, tmp_path):
        """A port removed, or given a TCP port, after it was listed is
        skipped with a note; the others save from their current rows."""
        from labctl import cli as cli_mod

        cfg, target, manager = self._lab(tmp_path, base=5100)
        manager.db.execute_modify("UPDATE serial_ports SET tcp_port = NULL")
        real = cli_mod._port_assign_claim_check
        sbcs = {s.name: s.id for s in manager.list_sbcs()}
        changed = []

        def meanwhile(ctx, sbc_name, override=False, **kw):
            if kw.get("probe") and not changed:
                changed.append(True)
                # After listing, before the saves: a gets a TCP port
                # elsewhere, c is removed, b's baud rate changes.
                manager.db.execute_modify(
                    "UPDATE serial_ports SET tcp_port = 5999 WHERE sbc_id = ?",
                    (sbcs["a"],),
                )
                manager.db.execute_modify(
                    "DELETE FROM serial_ports WHERE sbc_id = ?", (sbcs["c"],)
                )
                manager.db.execute_modify(
                    "UPDATE serial_ports SET baud_rate = 9600 WHERE sbc_id = ?",
                    (sbcs["b"],),
                )
            return real(ctx, sbc_name, override, **kw)

        with patch.object(cli_mod, "_port_assign_claim_check", meanwhile):
            result = runner.invoke(
                main, ["-c", str(cfg), "ser2net", "generate", "--install"]
            )
        assert result.exit_code == 0, result.output
        assert (
            "skipped a console (/dev/lab/a): it has TCP port 5999 now" in result.output
        )
        assert "skipped c console (/dev/lab/c): it was removed" in result.output
        b = manager.get_serial_port(sbcs["b"], PortType.CONSOLE)
        assert b.tcp_port == 6000  # above a's 5999
        assert b.baud_rate == 9600  # saved from the current row
        assert manager.get_serial_port(sbcs["a"], PortType.CONSOLE).tcp_port == 5999
        text = target.read_text()
        assert "localhost,5999\n" in text and "localhost,6000\n" in text

    def test_failure_after_saving_lists_saved_ports(self, runner, tmp_path):
        cfg, target, manager = self._lab(tmp_path, base=5100)
        self._drop_tcp_ports(manager)
        with patch(
            "labctl.cli.write_ser2net_config", side_effect=OSError(28, "disk full")
        ):
            result = runner.invoke(
                main, ["-c", str(cfg), "ser2net", "generate", "--install"]
            )
        assert result.exit_code == 1
        assert f"not writing {target}: disk full" in result.output
        assert (
            "These TCP ports were already saved (kept in the database): "
            "b console (/dev/lab/b) -> 5101, c console (/dev/lab/c) -> 5102"
        ) in result.output


class TestSer2netWriteHint:
    """_ser2net_write_hint: what to do about a refused write."""

    def test_missing_in_reachable_dir(self, tmp_path):
        from labctl.cli import _ser2net_write_hint

        hint = _ser2net_write_hint(str(tmp_path / "ser2net.yaml"))
        assert "doesn't exist yet" in hint
        assert "sudo labctl ser2net generate --install" in hint
        assert "make it writable for you" in hint

    def test_missing_etc_file_mentions_scripts(self, monkeypatch):
        from labctl import cli

        def absent(path):
            raise FileNotFoundError(2, "absent")

        monkeypatch.setattr(cli.os, "lstat", absent)
        monkeypatch.setattr(cli.os.path, "isdir", lambda p: True)
        hint = cli._ser2net_write_hint("/etc/ser2net.yaml")
        assert "doesn't exist yet" in hint
        assert "rerun install-services.sh or update.sh" in hint

    def test_unreachable_path(self, tmp_path):
        from labctl.cli import _ser2net_write_hint

        locked = tmp_path / "locked"
        locked.mkdir()
        (locked / "ser2net.yaml").write_text("x")
        locked.chmod(0o000)
        try:
            hint = _ser2net_write_hint(str(locked / "ser2net.yaml"))
        finally:
            locked.chmod(0o755)
        assert "couldn't be reached" in hint
        assert "doesn't exist" not in hint

    def test_missing_directory(self, tmp_path):
        from labctl.cli import _ser2net_write_hint

        hint = _ser2net_write_hint(str(tmp_path / "nope" / "ser2net.yaml"))
        assert "directory couldn't be reached" in hint

    def test_existing_file(self, tmp_path):
        from labctl.cli import _ser2net_write_hint

        path = tmp_path / "ser2net.yaml"
        path.write_text("x")
        assert _ser2net_write_hint(str(path)) == (
            "make it writable for you, or use sudo"
        )


class TestSer2netGenerateClaims:
    """`ser2net generate --install` makes `port assign`'s claim checks
    before saving a TCP port. Leaving a claimed board's port out would
    change its console, so it refuses outright unless --override-claim."""

    def _lab(self, tmp_path):
        from labctl.core.manager import get_manager

        db_path = tmp_path / "lab.db"
        target = tmp_path / "ser2net.yaml"
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            f"database_path: {db_path}\n"
            "serial:\n  base_tcp_port: 5100\n"
            f"ser2net:\n  config_file: {target}\n"
        )
        manager = get_manager(db_path, base_tcp_port=5100)
        for name in ("free", "held"):
            sbc = manager.create_sbc(name=name)
            manager.assign_serial_port(sbc.id, PortType.CONSOLE, f"/dev/lab/{name}")
        manager.db.execute_modify("UPDATE serial_ports SET tcp_port = NULL")
        return cfg, target, manager

    def _claim(self, manager, sbc_name="held"):
        manager.claim_sbc(
            sbc_name=sbc_name,
            agent_name="agent-x",
            session_id="other-session",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="testing",
        )

    def _ports(self, manager):
        return {
            (p.sbc_id, p.device_path): p.tcp_port for p in manager.list_serial_ports()
        }

    def _install(self, runner, cfg, *extra):
        return runner.invoke(
            main, ["-c", str(cfg), "ser2net", "generate", "--install", *extra]
        )

    def test_claimed_board_refuses_whole_install(self, runner, tmp_path):
        cfg, target, manager = self._lab(tmp_path)
        self._claim(manager)
        before = self._ports(manager)
        result = self._install(runner, cfg)
        assert result.exit_code == 1
        assert (
            "held console (/dev/lab/held): 'held' is claimed by 'agent-x'"
        ) in result.output
        assert "Error: nothing installed" in result.output
        assert "--override-claim" in result.output
        assert self._ports(manager) == before  # free's port not saved either
        assert not target.exists()

    def test_board_sharing_a_claimed_boards_device_refuses(self, runner, tmp_path):
        cfg, target, manager = self._lab(tmp_path)
        sharer = manager.create_sbc(name="sharer")
        manager.assign_serial_port(sharer.id, PortType.CONSOLE, "/dev/lab/held")
        manager.db.execute_modify("UPDATE serial_ports SET tcp_port = NULL")
        self._claim(manager)
        result = self._install(runner, cfg)
        assert result.exit_code == 1
        assert (
            "sharer console (/dev/lab/held): 'held' is claimed by 'agent-x' "
            "(it shares hardware with 'sharer')"
        ) in result.output
        assert not target.exists()

    def test_override_assigns_and_records(self, runner, tmp_path):
        from labctl.core import audit

        cfg, target, manager = self._lab(tmp_path)
        self._claim(manager)
        result = self._install(runner, cfg, "--override-claim")
        assert result.exit_code == 0, result.output
        assert "Assigned TCP port" in result.output
        assert None not in self._ports(manager).values()
        assert "/dev/lab/held" in target.read_text()
        overrides = [
            e
            for e in audit.query_events(manager.db, sbc="held")
            if e["action"] == "claim_override"
        ]
        assert overrides

    def test_claimed_board_with_tcp_port_unaffected(self, runner, tmp_path):
        """Only ports that would need a new TCP port are checked: a claimed
        board whose port has one is written as before."""
        cfg, target, manager = self._lab(tmp_path)
        manager.db.execute_modify(
            "UPDATE serial_ports SET tcp_port = 5200 WHERE device_path = ?",
            ("/dev/lab/held",),
        )
        self._claim(manager)
        result = self._install(runner, cfg)
        assert result.exit_code == 0, result.output
        text = target.read_text()
        assert "localhost,5200\n" in text and "/dev/lab/free" in text

    def test_claim_taken_after_probe_refuses_at_save(self, runner, tmp_path):
        """A claim appearing between the probe and the saves still refuses
        (the same check as `port assign`); ports saved before it are named."""
        from labctl import cli as cli_mod

        cfg, target, manager = self._lab(tmp_path)
        real = cli_mod._port_assign_claim_check

        def probe_clear(ctx, sbc_name, override=False, **kw):
            if kw.get("probe"):
                return None  # nothing claimed at probe time ...
            if sbc_name == "held":
                self._claim(manager)  # ... then claimed before its save
            return real(ctx, sbc_name, override, **kw)

        with patch.object(cli_mod, "_port_assign_claim_check", probe_clear):
            result = self._install(runner, cfg)
        assert result.exit_code == 1
        assert "'held' is claimed by 'agent-x'" in result.output
        assert (
            "These TCP ports were already saved (kept in the database): "
            "free console (/dev/lab/free) -> 5100"
        ) in result.output
        ports = {p.device_path: p.tcp_port for p in manager.list_serial_ports()}
        assert ports == {"/dev/lab/free": 5100, "/dev/lab/held": None}
        assert not target.exists()

    def test_own_cli_claim_not_refused(self, runner, tmp_path):
        from labctl.cli import _cli_session_id

        cfg, _, manager = self._lab(tmp_path)
        manager.claim_sbc(
            sbc_name="held",
            agent_name="me",
            session_id=_cli_session_id(),
            session_kind="cli",
            duration_seconds=600,
            reason="mine",
        )
        result = self._install(runner, cfg)
        assert result.exit_code == 0, result.output
        assert None not in self._ports(manager).values()

    @pytest.mark.parametrize("sudo_user, refused", [("alice", False), ("bob", True)])
    def test_sudo_keeps_the_invoking_users_claim(
        self, runner, tmp_path, monkeypatch, sudo_user, refused
    ):
        """`sudo labctl ser2net generate --install` (euid 0, SUDO_USER) acts
        for the user who ran sudo: their own CLI claim doesn't refuse it;
        someone else's still does."""
        import getpass

        cfg, target, manager = self._lab(tmp_path)
        monkeypatch.setattr(getpass, "getuser", lambda: "alice")
        claimed = runner.invoke(main, ["-c", str(cfg), "claim", "held", "-r", "mine"])
        assert claimed.exit_code == 0, claimed.output

        monkeypatch.setattr(getpass, "getuser", lambda: "root")
        monkeypatch.setattr("os.geteuid", lambda: 0)
        monkeypatch.setenv("SUDO_USER", sudo_user)
        result = self._install(runner, cfg)
        if refused:
            assert result.exit_code == 1
            assert "'held' is claimed by 'alice'" in result.output
            assert not target.exists()
        else:
            assert result.exit_code == 0, result.output
            assert None not in self._ports(manager).values()

    def test_claims_disabled_not_refused(self, runner, tmp_path):
        cfg, _, manager = self._lab(tmp_path)
        cfg.write_text(cfg.read_text() + "claims:\n  enabled: false\n")
        self._claim(manager)
        result = self._install(runner, cfg)
        assert result.exit_code == 0, result.output

    def test_port_assign_uses_the_same_check(self, runner, tmp_path):
        """`port assign` and `generate --install` share one claim check."""
        cfg, _, manager = self._lab(tmp_path)
        self._claim(manager)
        with patch("labctl.cli._port_assign_claim_check", return_value=None) as check:
            runner.invoke(
                main,
                ["-c", str(cfg), "port", "assign", "held", "console", "/dev/lab/x"],
            )
            self._install(runner, cfg)
        assert check.call_count >= 2
        assert {c.args[1] for c in check.call_args_list} >= {"held"}


class TestSdwireLargeFiles:
    """`sdwire cat --offset/--length` and `sdwire hash` (#78)."""

    @pytest.fixture
    def power(self):
        """The board's plug; reports OFF unless a test changes it."""
        from labctl.power.base import PowerState

        power = MagicMock()
        power.get_state.return_value = PowerState.OFF
        return power

    @pytest.fixture
    def ctrl(self, power):
        """A board on the DUT side; yields the mocked SDWireController."""
        sbc = MagicMock()
        sbc.name = "test-sbc-1"
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        ctrl = MagicMock()
        ctrl.card_on_host.return_value = False
        with (
            patch("labctl.cli._get_manager", return_value=manager),
            patch("labctl.power.PowerController.from_plug", return_value=power),
            patch("labctl.sdwire.controller.SDWireController", return_value=ctrl),
            patch("time.sleep"),
        ):
            yield ctrl

    def _run(self, runner, *args):
        return runner.invoke(
            main, ["sdwire", *args, "test-sbc-1", "-p", "1", "--path", "/f"]
        )

    def test_cat_range(self, runner, ctrl):
        ctrl.read_file.return_value = {"content": "234", "truncated": True}

        result = self._run(runner, "cat", "--offset", "2", "--length", "3")

        assert result.exit_code == 0, result.output
        assert ctrl.read_file.call_args.kwargs["offset"] == 2
        assert ctrl.read_file.call_args.kwargs["length"] == 3
        assert '"truncated": true' in result.output
        ctrl.switch_to_dut.assert_called_once()

    @pytest.mark.parametrize(
        "args, message",
        [
            (("--offset", "-1"), "offset"),
            (("--length", "-1"), "length"),
            (("--length", "11", "--max-bytes", "10"), "length exceeds max_bytes"),
            (("--max-bytes", "0"), "max_bytes must be greater than 0"),
        ],
    )
    def test_cat_bad_range_refused_before_switching(self, runner, ctrl, args, message):
        result = self._run(runner, "cat", *args)

        assert result.exit_code == 1
        assert message in result.output
        ctrl.switch_to_host.assert_not_called()

    @pytest.mark.parametrize(
        "args, limit",
        [
            ((), 1024 * 1024),
            (("--length", "3"), 1024 * 1024),
            (("--length", "5000000"), 5000000),
            (("--length", "3", "--max-bytes", "10"), 10),
        ],
    )
    def test_cat_length_stands_in_for_max_bytes(self, runner, ctrl, args, limit):
        """--length over 1 MiB needs no --max-bytes too (#81)."""
        ctrl.read_file.return_value = {"content": "x"}

        result = self._run(runner, "cat", *args)

        assert result.exit_code == 0, result.output
        assert ctrl.read_file.call_args.kwargs["max_bytes"] == limit

    def test_hash(self, runner, ctrl):
        ctrl.hash_file.return_value = {
            "algorithm": "crc32",
            "digest": "0000abcd",
            "bytes_hashed": 10,
        }

        result = self._run(
            runner, "hash", "-a", "crc32", "--offset", "4", "--length", "10"
        )

        assert result.exit_code == 0, result.output
        ctrl.hash_file.assert_called_once_with(
            partition=1, path="/f", algorithm="crc32", offset=4, length=10
        )
        assert '"digest": "0000abcd"' in result.output
        ctrl.switch_to_dut.assert_called_once()

    def test_hash_unknown_algorithm_rejected(self, runner, ctrl):
        result = self._run(runner, "hash", "-a", "sha3")

        assert result.exit_code != 0
        ctrl.switch_to_host.assert_not_called()

    def test_hash_negative_offset_refused_before_switching(self, runner, ctrl):
        result = self._run(runner, "hash", "--offset", "-1")

        assert result.exit_code == 1
        assert "offset" in result.output
        ctrl.switch_to_host.assert_not_called()

    def test_hash_offset_past_end(self, runner, ctrl):
        from labctl.sdwire.controller import SDWireArgumentError

        ctrl.hash_file.side_effect = SDWireArgumentError(
            "offset_out_of_range", "offset 99 is past the end of the file (3 bytes)"
        )

        result = self._run(runner, "hash", "--offset", "99")

        assert result.exit_code == 1
        assert "past the end" in result.output
        ctrl.switch_to_dut.assert_called_once()

    @pytest.mark.parametrize("command", ["cat", "hash"])
    def test_card_reader_io_error(self, runner, ctrl, command):
        import errno

        err = OSError(errno.EIO, "Input/output error")
        ctrl.read_file.side_effect = err
        ctrl.hash_file.side_effect = err

        result = self._run(runner, command)

        assert result.exit_code == 1
        assert "Error: Read failed: /f" in result.output
        ctrl.switch_to_dut.assert_called_once()

    @pytest.mark.parametrize("command", ["cat", "hash"])
    def test_claim_kept_alive_until_card_restored(self, runner, ctrl, command):
        # A long CLI read can outlast the claim (#79 review 6).
        keepalive = MagicMock()
        ctrl.read_file.return_value = {"content": "x"}
        ctrl.hash_file.return_value = {"digest": "00"}
        seen = []
        ctrl.switch_to_dut.side_effect = lambda: seen.append(
            keepalive.return_value.stop.called
        )

        with patch("labctl.cli._sdwire_read_keepalive", keepalive):
            result = self._run(runner, command)

        assert result.exit_code == 0, result.output
        keepalive.assert_called_once()
        assert seen == [False]
        keepalive.return_value.stop.assert_called_once()

    @pytest.mark.parametrize("command", ["cat", "hash"])
    def test_keepalive_stopped_when_restore_raises(self, runner, ctrl, command):
        keepalive = MagicMock()
        ctrl.read_file.return_value = {"content": "x"}
        ctrl.hash_file.return_value = {"digest": "00"}
        ctrl.switch_to_dut.side_effect = OSError(19, "No such device")

        with patch("labctl.cli._sdwire_read_keepalive", keepalive):
            result = self._run(runner, command)

        assert result.exit_code == 1
        # Reported as a failed restore, not a traceback (#79 review 8).
        assert "Failed to restore SD card to DUT mode" in result.output
        keepalive.return_value.stop.assert_called_once()

    @pytest.mark.parametrize("command", ["cat", "hash"])
    def test_warns_when_card_not_readable_then_reads(self, runner, ctrl, command):
        # Without the sudo dd rule the probe can miss a card that reads
        # fine: warn, then read anyway (#79 review 8).
        ctrl.wait_for_host.return_value = None
        ctrl.read_file.return_value = {"content": "x"}
        ctrl.hash_file.return_value = {"digest": "00"}

        result = self._run(runner, command)

        assert result.exit_code == 0, result.output
        assert "not readable on the host within 10 s" in result.output
        ctrl.switch_to_dut.assert_called_once()

    @pytest.mark.parametrize(
        "args, expected",
        [
            ((), "File is not valid UTF-8: /f"),
            (("--offset", "3"), "starts or ends inside"),
        ],
    )
    def test_cat_binary_content_names_a_cut_range(self, runner, ctrl, args, expected):
        ctrl.read_file.side_effect = ValueError("binary_content")

        result = self._run(runner, "cat", *args)

        assert result.exit_code == 1
        assert expected in result.output

    def test_hash_refuses_powered_on_board(self, runner, ctrl, power):
        from labctl.power.base import PowerState

        power.get_state.return_value = PowerState.ON

        result = self._run(runner, "hash")

        assert result.exit_code != 0
        assert "powered on" in result.output
        ctrl.switch_to_host.assert_not_called()


class TestSdwireAdd:
    """`sdwire add` checks the serial number against discovery (#82)."""

    SERIAL = "20120501030900000.10.2"

    @pytest.fixture
    def discover(self):
        with patch(
            "labctl.sdwire.controller.discover_sdwire_devices",
            return_value=[
                {"serial_number": self.SERIAL, "device_type": "sdwirec"},
                {"serial_number": "sd-wire_1", "device_type": "sdwire"},
            ],
        ) as discover:
            yield discover

    @pytest.fixture
    def add(self, runner, tmp_path, discover):
        """Runs `sdwire add`; returns the result and what is registered."""
        from labctl.core.manager import get_manager

        config = tmp_path / "config.yaml"
        config.write_text(f"database_path: {tmp_path / 'labctl.db'}\n")

        def run(*args):
            result = runner.invoke(main, ["-c", str(config), "sdwire", "add", *args])
            devices = get_manager(tmp_path / "labctl.db").list_sdwire_devices()
            return result, [(d.name, d.serial_number, d.device_type) for d in devices]

        return run

    def test_connected_serial(self, add):
        result, devices = add("sdw-1", "sd-wire_1")

        assert result.exit_code == 0, result.output
        assert devices == [("sdw-1", "sd-wire_1", "sdwire")]

    def test_type_overrides_the_detected_one(self, add):
        result, devices = add("sdw-1", "sd-wire_1", "--type", "sdwirec")

        assert result.exit_code == 0, result.output
        assert devices == [("sdw-1", "sd-wire_1", "sdwirec")]

    def test_unknown_serial_refused(self, add):
        result, devices = add("sdw-1", "nope")

        assert result.exit_code == 1
        assert "No connected SDWire device has serial number 'nope'" in result.output
        assert f"Connected: {self.SERIAL}, sd-wire_1." in result.output
        assert "--force" in result.output
        assert devices == []

    def test_nothing_connected(self, add, discover):
        discover.return_value = []

        result, devices = add("sdw-1", "nope")

        assert result.exit_code == 1
        assert "No SDWire devices were found" in result.output
        assert devices == []

    @pytest.mark.parametrize(
        "options, wrong, corrected",
        [
            ((), "my wire", "'my wire'"),
            (("--type", "sdwirec"), "my-wire", "--type sdwirec my-wire"),
            (("--type", "sdwirec", "--"), "-w", "--type sdwirec -- -w"),
        ],
    )
    def test_swapped_arguments(self, add, options, wrong, corrected):
        result, devices = add(*options, self.SERIAL, wrong)

        assert result.exit_code == 1
        assert "swapped" in result.output
        command = f"labctl sdwire add {corrected} {self.SERIAL}"
        assert f"Did you mean: {command}\n" in result.output
        assert f"Connected: {self.SERIAL}, sd-wire_1." in result.output
        assert devices == []

    def test_discovery_unavailable(self, add, discover):
        discover.side_effect = RuntimeError("no sdwire package")

        result, devices = add("sdw-1", self.SERIAL)

        assert result.exit_code == 1
        assert "discovery failed (no sdwire package)" in result.output
        assert "--force" in result.output
        assert devices == []

    def test_force_registers_an_unplugged_device(self, add):
        result, devices = add("sdw-1", "nope", "--force")

        assert result.exit_code == 0, result.output
        assert devices == [("sdw-1", "nope", "sdwirec")]

    def test_force_still_detects_the_type(self, add):
        result, devices = add("sdw-1", "sd-wire_1", "--force")

        assert result.exit_code == 0, result.output
        assert devices == [("sdw-1", "sd-wire_1", "sdwire")]

    def test_force_without_discovery(self, add, discover):
        discover.side_effect = RuntimeError("no sdwire package")

        result, devices = add("sdw-1", self.SERIAL, "--force")

        assert result.exit_code == 0, result.output
        assert devices == [("sdw-1", self.SERIAL, "sdwirec")]


# --- Device custody (#84, #85) ---


def _me():
    from labctl.cli import _cli_user

    return _cli_user()


def _cli(runner, config, *args):
    return runner.invoke(main, ["-c", str(config), *args])


def _released_by_other(manager, sbc="pi-5-1", *, agent="other", statement=None):
    """Another agent claims ``sbc`` over MCP and releases it."""
    session = f"mcp-stdio:{agent}"
    manager.claim_sbc(
        sbc_name=sbc,
        agent_name=agent,
        session_id=session,
        session_kind="mcp-stdio",
        duration_seconds=600,
        reason=f"{agent}'s work",
    )
    return manager.release_claim(sbc, session, statement=statement)


class TestClaimCustodyNotice:
    def test_first_claim_has_no_earlier_claim(self, claim_runner):
        runner, config, manager = claim_runner
        result = _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        assert result.exit_code == 0, result.output
        assert (
            "Custody: activity recorded (no earlier claim of yours on record)"
            in result.output
        )
        assert manager.get_active_claim("pi-5-1").custody_id == f"cli:{_me()}"

    def test_no_activity_since_own_release_is_one_line(self, claim_runner):
        from labctl.core import timeutil

        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        _cli(runner, config, "release", "pi-5-1")
        released = manager.list_claim_history("pi-5-1")[0]
        result = _cli(runner, config, "claim", "pi-5-1", "-r", "again")
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        assert lines[0].startswith("Claimed 'pi-5-1'")
        assert lines[1:] == [
            "Custody: no activity recorded since your release at "
            f"{timeutil.local(released.released_at)}."
        ]

    def test_activity_lists_holders_actions_and_warning(self, claim_runner):
        from labctl.core.models import ReleaseStatement

        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        _cli(runner, config, "release", "pi-5-1")
        _released_by_other(
            manager,
            statement=ReleaseStatement(
                functional="no", functional_state="kernel panic at boot"
            ),
        )
        sbc = manager.get_sbc_by_name("pi-5-1")
        with audit.activity_context("api:bob", "api"):
            manager.update_sbc(sbc.id, description="moved to bench 2")
        result = _cli(runner, config, "claim", "pi-5-1", "-r", "again")
        assert result.exit_code == 0, result.output
        out = result.output
        assert "Custody: activity recorded since your release at" in out
        assert "  held by other [mcp-stdio:other]" in out
        assert "released, functional: no" in out
        assert "  outside those claims, api:bob: update_sbc x1" in out
        assert "  Details: labctl custody pi-5-1" in out
        assert "  Warning: last holder other released it as not functional" in out

    def test_holder_without_statement(self, claim_runner):
        runner, config, manager = claim_runner
        manager.claim_sbc(
            sbc_name="pi-5-1",
            agent_name="gone",
            session_id="mcp-stdio:gone",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="r",
        )
        manager.force_release_claim("pi-5-1", "stuck")
        result = _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        assert result.exit_code == 0, result.output
        assert (
            "ended without a statement (force-released); state unknown" in result.output
        )

    def test_at_most_five_holders(self, claim_runner):
        runner, config, manager = claim_runner
        for i in range(7):
            _released_by_other(manager, agent=f"agent-{i}")
        result = _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        assert result.exit_code == 0, result.output
        # The compact block: at most 5, fewer if they don't fit its size.
        shown = result.output.count("  held by ")
        assert 1 <= shown <= 5
        assert f"  +{7 - shown} more holder(s)" in result.output
        assert "agent-6" in result.output  # newest first
        assert "agent-0" not in result.output

    def test_custody_id_option(self, claim_runner):
        runner, config, manager = claim_runner
        result = _cli(
            runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "ci-run-7"
        )
        assert result.exit_code == 0, result.output
        assert manager.get_active_claim("pi-5-1").custody_id == "ci-run-7"

    @pytest.mark.parametrize("bad", ["x" * 129, "a\tb"])
    def test_invalid_custody_id_claims_nothing(self, claim_runner, bad):
        runner, config, manager = claim_runner
        result = _cli(runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", bad)
        assert result.exit_code == 2
        assert "--custody-id" in result.output
        assert manager.get_open_claim("pi-5-1") is None

    def test_claims_disabled_still_claims_and_reports(self, claim_runner):
        runner, config, manager = claim_runner
        config.write_text(config.read_text().replace("enabled: true", "enabled: false"))
        result = _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        assert result.exit_code == 0, result.output
        assert "Custody: activity recorded" in result.output


class TestReleaseStatementOptions:
    def test_statement_stored(self, claim_runner):
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        result = _cli(
            runner,
            config,
            "release",
            "pi-5-1",
            "--summary",
            "reflashed",
            "--functional-state",
            "boots to a shell",
            "--functional",
            "YES",
            "--fingerprint",
            "uname -r=6.6.1",
            "--fingerprint",
            "cmdline=console=ttyS0 root=/dev/mmcblk0p2",
        )
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        assert lines == [
            "Released claim on 'pi-5-1'",
            "Recorded: functional=yes, summary: reflashed, fingerprint: 2 keys",
        ]
        released = manager.list_claim_history("pi-5-1")[0]
        assert released.statement_dict() == {
            "summary": "reflashed",
            "functional_state": "boots to a shell",
            "functional": "yes",
            "fingerprint": {
                "uname -r": "6.6.1",
                "cmdline": "console=ttyS0 root=/dev/mmcblk0p2",
            },
        }

    def test_plain_release_is_unknown(self, claim_runner):
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        assert _cli(runner, config, "release", "pi-5-1").exit_code == 0
        released = manager.list_claim_history("pi-5-1")[0]
        assert released.statement_dict()["functional"] == "unknown"

    @pytest.mark.parametrize(
        "args",
        [
            ["--fingerprint", "no-equals-sign"],
            ["--fingerprint", "=value"],
            ["--fingerprint", "k=1", "--fingerprint", "k=2"],
            ["--functional", "maybe"],
        ],
    )
    def test_usage_errors_release_nothing(self, claim_runner, args):
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        result = _cli(runner, config, "release", "pi-5-1", *args)
        assert result.exit_code == 2, result.output
        assert manager.get_active_claim("pi-5-1") is not None

    @pytest.mark.parametrize(
        "args,option",
        [
            (["--summary", "x" * 2049], "--summary"),
            (["--functional-state", "y" * 1025], "--functional-state"),
            (["--fingerprint", " k=v"], "--fingerprint"),
        ],
    )
    def test_invalid_statement_releases_nothing(self, claim_runner, args, option):
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        result = _cli(runner, config, "release", "pi-5-1", *args)
        assert result.exit_code == 2
        assert f"Invalid value for '{option}'" in result.output
        assert "Nothing was released" in result.output
        assert manager.get_active_claim("pi-5-1") is not None


class TestCustodyCommand:
    def test_text_shows_full_record_and_caveat(self, claim_runner):
        from labctl.core.models import ReleaseStatement

        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        _cli(runner, config, "release", "pi-5-1")
        _released_by_other(
            manager,
            statement=ReleaseStatement(
                summary="new rootfs",
                functional="yes",
                functional_state="boots",
                fingerprint={"os": "bookworm"},
            ),
        )
        result = _cli(runner, config, "custody", "pi-5-1")
        assert result.exit_code == 0, result.output
        out = result.output
        assert f"Custody of 'pi-5-1' for cli:{_me()}" in out
        assert "Activity recorded since your release at" in out
        assert "Holders since: 1" in out
        assert "other [mcp-stdio:other]" in out
        assert "summary: new rootfs" in out
        assert "at power-on: boots" in out
        assert "recorded at release:" in out
        assert "Actions outside those claims: none" in out
        assert "  os = bookworm" in out
        assert "only activity recorded through labctl" in out
        assert "SSH" in out and "ser2net" in out and "bench" in out

    def test_text_without_activity(self, claim_runner):
        runner, config, _ = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        _cli(runner, config, "release", "pi-5-1")
        result = _cli(runner, config, "custody", "pi-5-1")
        assert result.exit_code == 0, result.output
        assert "  No activity recorded since your release at" in result.output
        assert "Holders since: none" in result.output
        assert "Last fingerprint: none" in result.output

    def test_json_is_the_block(self, claim_runner):
        import json

        runner, config, manager = claim_runner
        _released_by_other(manager)
        result = _cli(runner, config, "custody", "pi-5-1", "--json")
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == {
            "sbc_name": "pi-5-1",
            **manager.get_custody("pi-5-1", f"cli:{_me()}", full=True),
        }

    def test_custody_id_and_since(self, claim_runner):
        import json

        runner, config, manager = claim_runner
        _released_by_other(manager)
        result = _cli(
            runner,
            config,
            "custody",
            "pi-5-1",
            "--json",
            "--custody-id",
            "mcp-stdio:other",
            "--since",
            "2020-01-01T00:00:00Z",
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["baseline"] == "2020-01-01T00:00:00.000000Z"
        assert data["holders_since"] == []
        text = _cli(
            runner, config, "custody", "pi-5-1", "--since", "2020-01-01T00:00:00Z"
        )
        assert "Activity recorded since " in text.output
        assert "since your release" not in text.output

    def test_errors(self, claim_runner):
        runner, config, _ = claim_runner
        unknown = _cli(runner, config, "custody", "ghost")
        assert unknown.exit_code == 1
        assert "ghost" in unknown.output
        bad_since = _cli(runner, config, "custody", "pi-5-1", "--since", "soon")
        assert bad_since.exit_code == 2
        assert "--since" in bad_since.output


class TestReleaseRecordedLine:
    def test_plain_release(self, claim_runner):
        runner, config, _ = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        result = _cli(runner, config, "release", "pi-5-1")
        assert result.output.splitlines() == [
            "Released claim on 'pi-5-1'",
            "Recorded: functional=unknown",
        ]

    def test_long_summary_and_observed_state(self, claim_runner):
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        with audit.activity_context(f"cli:{_me()}", "cli"):
            audit.Target(manager.db, manager.get_sbc_by_name("pi-5-1")).record(
                "power_on", "ok"
            )
        result = _cli(runner, config, "release", "pi-5-1", "--summary", "s" * 61)
        assert result.exit_code == 0, result.output
        assert result.output.splitlines()[1] == (
            f"Recorded: functional=unknown, summary: {'s' * 60}…; " "observed: power=on"
        )


class TestClaimHeldBoard:
    def test_refusal_shows_custody_first(self, claim_runner):
        """Re-claiming a board you hold: the custody notice for the held
        claim, then the unchanged refusal (exit 1)."""
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "held")
        result = _cli(runner, config, "claim", "pi-5-1", "-r", "again")
        assert result.exit_code == 1
        assert (
            "Custody: activity recorded (no earlier claim of yours on record)"
            in result.output
        )
        assert "Error: you already hold the claim on 'pi-5-1'" in result.output
        assert result.output.index("Custody:") < result.output.index("Error:")
        assert manager.get_active_claim("pi-5-1").custody_id == "held"
        assert "not applied" not in result.output

    def test_bare_reclaim_reports_for_the_claims_custody_id(self, claim_runner):
        """The caller's own held claim is never another holder to it: a
        bare re-claim reports for the claim's custody_id."""
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "T")
        _cli(runner, config, "release", "pi-5-1")
        _cli(runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "T")
        result = _cli(runner, config, "claim", "pi-5-1", "-r", "again")
        assert result.exit_code == 1
        assert "Custody: no activity recorded since your release at" in (result.output)
        assert "[T]" not in result.output
        assert "not applied" not in result.output

    def test_bare_reclaim_of_another_sessions_claim_keeps_default(self, claim_runner):
        """A claim the CLI holds by another session (not this user's CLI
        session) is reported for the caller's default identity."""
        from labctl.core.models import ClaimActor

        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "T")
        claim = manager.get_active_claim("pi-5-1")
        with (
            patch(
                "labctl.cli._cli_claim_actor",
                return_value=ClaimActor(session_id=claim.session_id, operator=True),
            ),
            patch("labctl.cli._cli_session_id", return_value="cli:someone@else"),
        ):
            result = _cli(runner, config, "claim", "pi-5-1", "-r", "again")
        assert result.exit_code == 1
        assert "Custody: activity recorded" in result.output
        assert "[T]" in result.output

    def test_other_custody_id_noted_and_reported_for_own_claim(self, claim_runner):
        """Re-claiming your own claim with another --custody-id: the claim
        keeps its own, the note says so (as MCP and REST do), and the
        notice is for the claim's custody_id: your own claim is never
        another holder to you."""
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "T2")
        _cli(runner, config, "release", "pi-5-1")
        _cli(runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "T1")
        result = _cli(
            runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "T2"
        )
        bare = _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        assert result.exit_code == 1
        assert (
            "Note: custody_id 'T2' was not applied: your claim keeps its "
            "custody_id 'T1'." in result.output
        )
        assert "[T1]" not in result.output
        assert "since your release" not in result.output
        notice = [ln for ln in result.output.splitlines() if "Custody:" in ln]
        assert notice == [ln for ln in bare.output.splitlines() if "Custody:" in ln]
        assert manager.get_active_claim("pi-5-1").custody_id == "T1"

    def test_other_sessions_claim_with_custody_id_reported_for_it(self, claim_runner):
        """Another session's claim (not this user's CLI session) with an
        explicit --custody-id: reported for that id, as before."""
        from labctl.core.models import ClaimActor

        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "T2")
        _cli(runner, config, "release", "pi-5-1")
        _cli(runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "T1")
        claim = manager.get_active_claim("pi-5-1")
        with (
            patch(
                "labctl.cli._cli_claim_actor",
                return_value=ClaimActor(session_id=claim.session_id, operator=True),
            ),
            patch("labctl.cli._cli_session_id", return_value="cli:someone@else"),
        ):
            result = _cli(
                runner, config, "claim", "pi-5-1", "-r", "r", "--custody-id", "T2"
            )
        assert result.exit_code == 1
        assert "Custody: activity recorded since your release at" in result.output
        assert "[T1]" in result.output

    def test_custody_failure_after_claim_is_a_notice(self, claim_runner):
        """The claim is made: a failing custody lookup is a one-line
        notice, and the command still succeeds (and the held-claim
        refusal is unchanged)."""
        from labctl.core.manager import ResourceManager

        runner, config, manager = claim_runner
        with patch.object(
            ResourceManager,
            "get_custody",
            side_effect=RuntimeError("database is locked"),
        ):
            made = _cli(runner, config, "claim", "pi-5-1", "-r", "r")
            again = _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        assert made.exit_code == 0, made.output
        assert "Custody unavailable: database is locked" in made.output
        assert manager.get_active_claim("pi-5-1") is not None
        assert again.exit_code == 1
        assert "Custody unavailable: database is locked" in again.output
        assert "Error: you already hold the claim on 'pi-5-1'" in again.output


class TestClaimCustodyNoticeIsCompact:
    def test_notice_uses_the_compact_block(self, claim_runner):
        """The notice after a claim reads the compact block (it shows at
        most 5 holders) and counts the ones it leaves out."""
        from labctl.core.manager import ResourceManager

        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        _cli(runner, config, "release", "pi-5-1")
        for i in range(8):
            session = f"mcp-stdio:{i}-1"
            manager.claim_sbc("pi-5-1", f"w{i}", session, "mcp-stdio", 600, "r")
            manager.release_claim("pi-5-1", session)
        calls = []
        real = ResourceManager.get_custody

        def spy(self, *args, **kwargs):
            calls.append(kwargs.get("full", False))
            return real(self, *args, **kwargs)

        with patch.object(ResourceManager, "get_custody", spy):
            result = _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        assert result.exit_code == 0, result.output
        assert calls == [False]
        assert result.output.count("  held by ") == 5
        assert "  +3 more holder(s)" in result.output


class TestCustodyDefaultIdentity:
    def test_bare_custody_while_holding_own_claim(self, claim_runner):
        """labctl claim --custody-id task, then a bare labctl custody: the
        report is for "task", so the caller's own open claim is not
        another holder (as the claim notice said)."""
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "w", "--custody-id", "task")
        _cli(runner, config, "release", "pi-5-1")
        claimed = _cli(
            runner, config, "claim", "pi-5-1", "-r", "w", "--custody-id", "task"
        )
        assert "no activity recorded" in claimed.output, claimed.output
        result = _cli(runner, config, "custody", "pi-5-1", "--json")
        assert result.exit_code == 0, result.output
        block = json.loads(result.output)
        assert block["activity_since_your_release"] is False
        assert "task" not in [h["custody_id"] for h in block["holders_since"]]
        assert block == {
            "sbc_name": "pi-5-1",
            **manager.get_custody("pi-5-1", "task", full=True),
        }
        text = _cli(runner, config, "custody", "pi-5-1")
        assert "for task" in text.output

    def test_bare_custody_of_another_sessions_claim_is_cli_user(self, claim_runner):
        """A claim held by another session is not yours: cli:<user>."""
        from labctl import cli

        runner, config, manager = claim_runner
        manager.claim_sbc(
            "pi-5-1", "w", "mcp-stdio:9-9", "mcp-stdio", 600, "r", custody_id="t"
        )
        result = _cli(runner, config, "custody", "pi-5-1", "--json")
        block = json.loads(result.output)
        assert block == {
            "sbc_name": "pi-5-1",
            **manager.get_custody("pi-5-1", cli._cli_custody_id(), full=True),
        }
        assert [h["custody_id"] for h in block["holders_since"]] == ["t"]


class TestCustodyBlankSince:
    @pytest.mark.parametrize("since", ["", "  "])
    def test_blank_since_is_no_since(self, claim_runner, since):
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        _cli(runner, config, "release", "pi-5-1")
        blank = _cli(runner, config, "custody", "pi-5-1", "--since", since, "--json")
        plain = _cli(runner, config, "custody", "pi-5-1", "--json")
        assert blank.exit_code == 0, blank.output
        assert json.loads(blank.output) == json.loads(plain.output)


class TestCliAuditContextScoped:
    def test_actor_reset_after_invocation(self, claim_runner):
        """labctl.cli.main's cli:<user> lasts for the invocation only: a
        direct claim afterwards in the same process derives its own
        custody identity."""
        runner, config, manager = claim_runner
        assert _cli(runner, config, "custody", "pi-5-1").exit_code == 0
        assert audit.current_actor() == "internal"
        claim = manager.claim_sbc(
            sbc_name="pi-5-2",
            agent_name="w",
            session_id="web:zed",
            session_kind="web",
            duration_seconds=60,
            reason="r",
            owner="zed",
        )
        assert claim.custody_id == "api:zed"

    def test_actions_inside_invocation_are_the_cli_users(self, claim_runner):
        runner, config, manager = claim_runner
        _cli(runner, config, "claim", "pi-5-1", "-r", "r")
        [row] = manager.db.execute("SELECT actor FROM audit_log WHERE action = 'claim'")
        assert row["actor"] == f"cli:{_me()}"

    def test_release_and_refusal_recorded_as_cli_user(self, claim_runner):
        """A command that ends in sys.exit(1) (a non-claimant's release)
        records its refusal as the CLI user, and the actor is reset
        afterwards."""
        runner, config, manager = claim_runner
        manager.claim_sbc(
            sbc_name="pi-5-1",
            agent_name="o",
            session_id="mcp-stdio:other",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="r",
        )
        result = _cli(runner, config, "release", "pi-5-1")
        assert result.exit_code == 1
        rows = manager.db.execute(
            "SELECT action, actor FROM audit_log WHERE action NOT IN "
            "('claim', 'create')"
        )
        actors = [r["actor"] for r in rows]
        assert actors and set(actors) == {f"cli:{_me()}"}, list(map(dict, rows))
        assert audit.current_actor() == "internal"

    def test_error_exit_resets_actor(self, claim_runner):
        runner, config, _ = claim_runner
        assert _cli(runner, config, "custody", "ghost").exit_code == 1
        assert audit.current_actor() == "internal"

    def test_outer_context_restored_after_invocation(self, claim_runner):
        runner, config, _ = claim_runner
        with audit.activity_context("outer:me", "test"):
            assert _cli(runner, config, "custody", "pi-5-1").exit_code == 0
            assert audit.current_actor() == "outer:me"
            assert audit.current_source() == "test"

    def test_monitor_daemon_runs_as_daemon_monitor(self, claim_runner):
        """labctl monitor names its own actor (daemon:monitor) for the
        daemon's work, and the context is reset after it."""
        runner, config, manager = claim_runner
        seen = {}

        class FakeDaemon:
            def __init__(self, manager, **kwargs):
                self.manager = manager

            def start(self):
                seen["actor"] = audit.current_actor()
                seen["source"] = audit.current_source()
                self.manager._audit_log("daemon_probe", "sbc", None, "pi-5-1", "x")

        with patch("labctl.health.MonitorDaemon", FakeDaemon):
            result = _cli(runner, config, "monitor", "--no-alerts")
        assert result.exit_code == 0, result.output
        assert (seen["actor"], seen["source"]) == ("daemon:monitor", "daemon")
        [row] = manager.db.execute(
            "SELECT actor FROM audit_log WHERE action = 'daemon_probe'"
        )
        assert row["actor"] == "daemon:monitor"
        assert audit.current_actor() == "internal"


class TestPowerReadCommand:
    """`labctl power read` (#94)."""

    READING = {
        "sbc_name": "pi",
        "watts": 6.023,
        "volts": 119.627,
        "amps": 0.082,
        "outlet_on": True,
        "measured_at": "2026-12-07T06:30:00.000000Z",
        "server_time": "2026-12-07T06:30:00.100000Z",
        "plug": {"type": "kasa", "address": "192.168.4.140", "index": 3},
    }

    def _invoke(self, runner, args, *, reading=None, error=None):
        manager = MagicMock()
        manager.get_sbc_by_name.side_effect = lambda name: (
            SimpleNamespace(name=name) if name == "pi" else None
        )
        read = MagicMock(return_value=reading or dict(self.READING))
        if error is not None:
            read.side_effect = error
        with patch("labctl.cli._get_manager", return_value=manager):
            with patch("labctl.power.metering.read_sbc_power", read):
                return runner.invoke(main, ["power", "read", *args]), read

    def test_prints_the_reading(self, runner):
        result, read = self._invoke(runner, ["pi"])

        assert result.exit_code == 0, result.output
        assert read.call_count == 1
        assert "Power:  6.023 W" in result.output
        assert "Volts:  119.627 V" in result.output
        assert "Amps:   0.082 A" in result.output
        assert "kasa @ 192.168.4.140 [3] (outlet ON)" in result.output

    def test_json(self, runner):
        result, _ = self._invoke(runner, ["pi", "--json"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == self.READING

    def test_names_boards_sharing_the_outlet(self, runner):
        reading = dict(self.READING, outlet_shared_with=["pi-b"])
        result, _ = self._invoke(runner, ["pi"], reading=reading)

        assert "also feeds pi-b" in result.output

    def test_unknown_board(self, runner):
        result, read = self._invoke(runner, ["nope"])

        assert result.exit_code == 1
        assert "not found" in result.output
        assert read.call_count == 0

    def test_plug_without_a_meter(self, runner):
        from labctl.power import MeteringNotSupportedError

        error = MeteringNotSupportedError("The Kasa device has no energy meter")
        result, _ = self._invoke(runner, ["pi"], error=error)

        assert result.exit_code == 1
        assert "has no energy meter" in result.output

    def test_board_without_a_plug(self, runner):
        from labctl.power.metering import NoPowerPlugError

        error = NoPowerPlugError("No power plug assigned to 'pi'")
        result, _ = self._invoke(runner, ["pi"], error=error)

        assert result.exit_code == 1
        assert "No power plug" in result.output

    def test_read_failure(self, runner):
        error = RuntimeError("Kasa read_power failed after 3 attempts")
        result, _ = self._invoke(runner, ["pi"], error=error)

        assert result.exit_code == 1
        assert "after 3 attempts" in result.output

    def test_json_error_is_json_on_stdout(self, runner):
        from labctl.power.metering import NoPowerPlugError

        error = NoPowerPlugError("No power plug assigned to 'pi'")
        result, _ = self._invoke(runner, ["pi", "--json"], error=error)

        assert result.exit_code == 1
        assert json.loads(result.stdout) == {
            "error": "no_power_plug",
            "sbc_name": "pi",
            "message": "No power plug assigned to 'pi'",
        }

    def test_json_unknown_board(self, runner):
        result, _ = self._invoke(runner, ["nope", "--json"])

        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "sbc_not_found"

    def test_hint_goes_to_stderr(self, runner):
        from labctl.power.metering import NoPowerPlugError

        error = NoPowerPlugError("No power plug assigned to 'pi'")
        result, _ = self._invoke(runner, ["pi"], error=error)

        assert result.stdout == ""
        assert "labctl plug assign" in result.stderr

    def test_missing_extra(self, runner):
        from labctl.extras import MissingExtraError

        result, _ = self._invoke(
            runner, ["pi", "--json"], error=MissingExtraError("kasa")
        )

        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "missing_extra"


class TestPowerTimeArg:
    """`power samples` window times: ISO passes through; a time ago is
    turned into ISO (#94 part 3)."""

    @pytest.mark.parametrize(
        "text,seconds",
        [("90s", 90), ("10m", 600), ("2h", 7200), ("1d", 86400), ("1.5m", 90)],
    )
    def test_time_ago(self, text, seconds):
        from datetime import datetime, timezone

        from labctl.cli import _power_time_arg

        now = datetime(2026, 12, 9, 1, 0, 0, tzinfo=timezone.utc)
        got = timeutil_from(_power_time_arg(text, now))
        assert (now - got).total_seconds() == seconds

    def test_iso_and_none_pass_through(self):
        from labctl.cli import _power_time_arg

        assert _power_time_arg("2026-12-09T01:05:14Z", None) == "2026-12-09T01:05:14Z"
        assert _power_time_arg(None, None) is None
        assert _power_time_arg("10 minutes", None) == "10 minutes"
        # Lowercase units only: "1M" isn't a minute (a month?); it is left
        # for the window parser, which refuses it.
        assert _power_time_arg("1M", None) == "1M"


def timeutil_from(text):
    from labctl.core import timeutil

    return timeutil.from_db(text)


def _ctrl_c():
    """A Ctrl-C as single-threaded labctl gets it: SIGINT to the main
    thread, pending there while it holds interrupts off.

    Not os.kill(os.getpid()): the kernel hands a process-directed signal
    that the main thread blocks to another thread if there is one
    (pytest-xdist's), and Python then raises it in the main thread at
    once, inside the hold-off, or not until a blocking wait() ends."""
    import signal
    import threading

    signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)


class _SignalWhenReady:
    """Sends ``signum`` to this process once a child has written
    ``ready`` (its handlers are installed), not after a fixed delay that a
    loaded machine can outrun."""

    def __init__(self, ready, signum, timeout=60.0):
        import threading

        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(ready, signum, timeout), daemon=True
        )
        self._thread.start()

    def _run(self, ready, signum, timeout):
        import os

        deadline = time.monotonic() + timeout
        while not ready.exists():
            if self._stop.wait(0.02) or time.monotonic() > deadline:
                return
        os.kill(os.getpid(), signum)

    def cancel(self):
        self._stop.set()


_signal_when_ready = _SignalWhenReady


class TestPowerSamplingCommands:
    """`labctl power samples`, `power watch` and `power measure` against a
    real database (#94 part 3)."""

    @pytest.fixture(autouse=True)
    def default_sigint(self):
        # Python's own SIGINT handler (KeyboardInterrupt), whatever an
        # earlier test on this worker left (the monitor daemon's tests
        # install their own); restored afterwards.
        import signal

        before = signal.signal(signal.SIGINT, signal.default_int_handler)
        yield
        signal.signal(signal.SIGINT, before)
        # measure must leave no interrupt held off (it would swallow later
        # tests' signals, and a real labctl's after measure returns).
        held = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        interrupts = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
        signal.pthread_sigmask(signal.SIG_UNBLOCK, interrupts)
        assert not (set(held) & interrupts), f"left blocked: {held}"

    @pytest.fixture
    def manager(self, tmp_path):
        from labctl.core.manager import get_manager
        from labctl.core.models import PlugType

        m = get_manager(tmp_path / "labctl.db")
        for name, index in (("pi-a", 3), ("pi-b", 4)):
            sbc = m.create_sbc(name)
            m.assign_power_plug(sbc.id, PlugType.KASA, "192.168.4.140", index)
        m.create_sbc("bare")
        return m

    def invoke(self, runner, manager, *args):
        with patch("labctl.cli._get_manager", return_value=manager):
            return runner.invoke(main, ["power", *args])

    def store(self, manager, name, offsets, watts=6.0):
        """Readings of ``name`` at ``offsets`` seconds from now."""
        from datetime import timedelta

        from labctl.core import timeutil
        from labctl.power.base import PowerReading
        from labctl.power.samples import insert_samples

        sbc_id = manager.get_sbc_by_name(name).id
        now = timeutil.now()
        insert_samples(
            manager.db,
            [
                (sbc_id, PowerReading(watts, 120.0, 0.05, now + timedelta(seconds=s)))
                for s in offsets
            ],
        )

    def heartbeat(self, manager, boards=None):
        from labctl.core import timeutil
        from labctl.power.samples import write_heartbeat

        write_heartbeat(manager.db, timeutil.now(), {"boards": boards or {}})

    # --- power samples ----------------------------------------------------
    # The tests that check a window's contents stop the clock: "--since 10s"
    # is relative to when the command runs, not to when the readings were
    # stored, so on a running clock the results vary with any delay (#117).

    def test_samples_summary(self, runner, manager, clock):
        self.store(manager, "pi-a", range(-12, 60))
        self.heartbeat(manager)

        result = self.invoke(runner, manager, "samples", "pi-a", "--since", "10s")

        assert result.exit_code == 0, result.output
        assert "Energy:    60.0 J" in result.output
        assert "mean 6.000 W, min 6.000 W, max 6.000 W" in result.output
        assert "covering 100.0% of the window" in result.output
        assert "Poller:    running" in result.output
        assert "also feeds" not in result.output

    def test_samples_json_and_listed_readings(self, runner, manager, clock):
        self.store(manager, "pi-a", range(-12, 60))
        self.heartbeat(manager)

        result = self.invoke(
            runner, manager, "samples", "pi-a", "--since", "10s", "--json", "--samples"
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["sbc_name"] == "pi-a"
        assert data["energy_joules"] == 60.0
        assert data["window_seconds"] == 10.0
        assert len(data["samples"]) == 11  # every second, both ends included

    def test_samples_lists_readings_for_people(self, runner, manager, clock):
        self.store(manager, "pi-a", range(-12, 60))
        self.heartbeat(manager)

        result = self.invoke(
            runner, manager, "samples", "pi-a", "--since", "10s", "--samples"
        )

        assert result.exit_code == 0, result.output
        assert "Readings:\n" in result.output
        assert result.output.count("   6.000 W") == 11

    def test_samples_gaps_are_listed(self, runner, manager, clock):
        self.store(manager, "pi-a", [-61, -59, -2, -1, 1])
        self.heartbeat(manager)

        result = self.invoke(runner, manager, "samples", "pi-a", "--since", "60s")

        assert result.exit_code == 0, result.output
        assert "Gaps:      1, the longest 57.0 s" in result.output, result.output

    def test_samples_no_poller_is_an_error_with_a_hint(self, runner, manager):
        result = self.invoke(runner, manager, "samples", "pi-a", "--since", "10m")

        assert result.exit_code == 1
        assert "no power poller running" in result.output
        assert "labctl-monitor" in result.output

    def test_samples_json_errors(self, runner, manager):
        cases = [
            (("pi-a", "--since", "yesterday"), "invalid_window"),
            (("pi-a", "--since", "10m"), "no_poller"),
            (("bare", "--since", "10m"), "no_power_plug"),
            (("nope", "--since", "10m"), "sbc_not_found"),
        ]
        for args, code in cases:
            result = self.invoke(runner, manager, "samples", *args, "--json")
            assert result.exit_code == 1, args
            assert json.loads(result.stdout)["error"] == code, args

    # --- power watch ------------------------------------------------------

    def test_watch_and_stop(self, runner, manager):
        from labctl.power.samples import watch_ends

        self.heartbeat(manager)
        sbc_id = manager.get_sbc_by_name("pi-a").id

        result = self.invoke(runner, manager, "watch", "pi-a", "--minutes", "5")

        assert result.exit_code == 0, result.output
        assert "Watching pi-a at 3 Hz until" in result.output
        assert "labctl time now: " in result.output
        assert watch_ends(manager.db, sbc_id) is not None
        row = manager.db.execute_one(
            "SELECT actor, details FROM audit_log WHERE action = 'power_watch'"
        )
        assert row["actor"].startswith("cli:")

        result = self.invoke(runner, manager, "watch", "pi-a", "--stop")

        assert result.exit_code == 0, result.output
        assert "Stopped 1 watch of yours on pi-a" in result.output
        assert watch_ends(manager.db, sbc_id) is None

    def test_watch_caps_minutes_and_warns_without_a_poller(self, runner, manager):
        result = self.invoke(
            runner, manager, "watch", "pi-a", "--minutes", "1000", "--json"
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["note"] == "watches last at most 120 minutes"
        assert "no power poller running" in data["warning"]

    def test_watch_errors(self, runner, manager):
        result = self.invoke(runner, manager, "watch", "bare", "--json")
        assert json.loads(result.stdout)["error"] == "no_power_plug"
        result = self.invoke(runner, manager, "watch", "pi-a", "--minutes", "-1")
        assert result.exit_code == 2  # click rejects it

    # --- power measure ----------------------------------------------------

    @pytest.fixture
    def quick(self):
        with patch("labctl.cli.MEASURE_WATCH_SETTLE_SECONDS", 0):
            yield

    def test_measure_needs_seconds_or_a_command(self, runner, manager):
        for args in (("pi-a",), ("pi-a", "--seconds", "1", "--", "true")):
            result = self.invoke(runner, manager, "measure", *args)
            assert result.exit_code == 2, args
            assert "either --seconds or a command" in result.output

    def test_measure_refuses_without_a_poller(self, runner, manager):
        from labctl.power.samples import watch_ends

        result = self.invoke(
            runner, manager, "measure", "pi-a", "--seconds", "1", "--json"
        )

        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "no_poller"
        assert watch_ends(manager.db, manager.get_sbc_by_name("pi-a").id) is None

    def test_measure_refuses_an_outlet_that_cannot_meter(self, runner, manager):
        self.heartbeat(manager, {"pi-a": {"state": "not_metering", "message": "no"}})

        result = self.invoke(
            runner, manager, "measure", "pi-a", "--seconds", "1", "--json"
        )

        assert json.loads(result.stdout)["error"] == "not_metering"

    def test_measure_seconds(self, runner, manager, quick):
        from labctl.power.samples import watch_ends

        # Readings on both sides of the short run, close enough to cover it.
        self.store(manager, "pi-a", [-3, 5, 15, 25])
        self.heartbeat(manager)

        result = self.invoke(runner, manager, "measure", "pi-a", "--seconds", "0.2")

        assert result.exit_code == 0, result.output
        assert "mean 6.000 W" in result.output
        assert "covering 100.0% of the window" in result.output
        assert watch_ends(manager.db, manager.get_sbc_by_name("pi-a").id) is None
        actions = [
            r["action"]
            for r in manager.db.execute(
                "SELECT action FROM audit_log WHERE action LIKE 'power_%watch'"
                " ORDER BY id"
            )
        ]
        assert actions == ["power_watch", "power_unwatch"]

    def test_measure_command_keeps_the_callers_other_watch(
        self, runner, manager, quick
    ):
        import sys

        from labctl.power.samples import watch_ends

        self.store(manager, "pi-a", [-3, 8, 18, 28])
        self.heartbeat(manager)
        sbc_id = manager.get_sbc_by_name("pi-a").id
        assert self.invoke(runner, manager, "watch", "pi-a").exit_code == 0
        before = watch_ends(manager.db, sbc_id)

        result = self.invoke(
            runner,
            manager,
            "measure",
            "pi-a",
            "--json",
            "--",
            sys.executable,
            "-c",
            "import sys; sys.exit(3)",
        )

        assert result.exit_code == 3, result.output
        data = json.loads(result.stdout)
        assert data["run"]["exit_status"] == 3
        assert data["run"]["command"][0] == sys.executable
        assert data["mean_watts"] == pytest.approx(6.0)
        # Its own watch is over; the `power watch` above still runs.
        assert watch_ends(manager.db, sbc_id) == before

    def test_measure_command_that_cannot_start(self, runner, manager, quick):
        from labctl.power.samples import watch_ends

        self.heartbeat(manager)

        result = self.invoke(
            runner, manager, "measure", "pi-a", "--json", "--", "/nonexistent/x"
        )

        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "command_failed"
        assert watch_ends(manager.db, manager.get_sbc_by_name("pi-a").id) is None

    def test_measure_json_keeps_the_commands_output_off_stdout(
        self, runner, manager, quick
    ):
        import sys

        self.store(manager, "pi-a", [-3, 8, 18, 28])
        self.heartbeat(manager)

        result = self.invoke(
            runner,
            manager,
            "measure",
            "pi-a",
            "--json",
            "--",
            sys.executable,
            "-c",
            "print('progress 1'); print('progress 2')",
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["run"]["exit_status"] == 0

    def test_measure_a_command_killed_by_a_signal(self, runner, manager, quick):
        import sys

        self.store(manager, "pi-a", [-3, 8, 18, 28])
        self.heartbeat(manager)
        kill = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"

        result = self.invoke(
            runner, manager, "measure", "pi-a", "--", sys.executable, "-c", kill
        )

        assert result.exit_code == 137  # 128 + 9, as a shell gives it
        assert "killed by signal 9" in result.output

    def test_measure_sigterm_ends_the_watch_and_prints(self, runner, manager, quick):
        from labctl.cli import _MeasureSignal
        from labctl.power.samples import watch_ends

        self.store(manager, "pi-a", [-3, 8, 18, 28])
        self.heartbeat(manager)
        real_sleep = time.sleep

        def sleep(seconds):
            if seconds == 60:  # the run
                raise _MeasureSignal(15)
            real_sleep(seconds)

        with patch("labctl.cli.time.sleep", sleep):
            result = self.invoke(
                runner, manager, "measure", "pi-a", "--seconds", "60", "--json"
            )

        assert result.exit_code == 143, result.output
        assert json.loads(result.stdout)["run"]["interrupted"] is True
        assert watch_ends(manager.db, manager.get_sbc_by_name("pi-a").id) is None

    def test_measure_ctrl_c_while_waiting_prints_what_there_is(
        self, runner, manager, quick
    ):
        self.heartbeat(manager)
        pending = {
            "sbc_name": "pi-a",
            "readings_pending": True,
            "note": "ask again in about 4 s",
        }

        def sleep(seconds):
            if seconds == 0.5:  # waiting for the closing readings
                raise KeyboardInterrupt

        with patch("labctl.power.samples.sbc_window", return_value=dict(pending)):
            with patch("labctl.cli.time.sleep", sleep):
                result = self.invoke(
                    runner, manager, "measure", "pi-a", "--seconds", "1", "--json"
                )

        # It only stops the wait: the run's status (0) stands.
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["readings_pending"] is True
        assert data["run"]["wait_interrupted"] is True
        assert "interrupted" not in data["run"]

    def test_measure_ctrl_c_before_the_run(self, runner, manager):
        from labctl.power.samples import watch_ends

        self.heartbeat(manager)

        def sleep(seconds):
            raise KeyboardInterrupt

        with patch("labctl.cli.time.sleep", sleep):
            result = self.invoke(runner, manager, "measure", "pi-a", "--seconds", "5")
            as_json = self.invoke(
                runner, manager, "measure", "pi-a", "--seconds", "5", "--json"
            )

        assert result.exit_code == 130
        assert "interrupted before the run started" in result.output
        assert watch_ends(manager.db, manager.get_sbc_by_name("pi-a").id) is None
        assert as_json.exit_code == 130
        data = json.loads(as_json.stdout)
        assert data["error"] == "interrupted"
        assert data["run"] == {"seconds": 5.0, "interrupted": True}

    def test_ctrl_c_before_the_first_window_waits_for_its_summary(
        self, runner, manager, quick
    ):
        self.heartbeat(manager)
        pending = {"sbc_name": "pi-a", "readings_pending": True, "note": "wait"}
        calls = []

        def window(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                _ctrl_c()  # held off until it returns
            return dict(pending)

        with patch("labctl.power.samples.sbc_window", window):
            result = self.invoke(
                runner, manager, "measure", "pi-a", "--seconds", "0.1", "--json"
            )

        # The summary came first; the Ctrl-C then only stopped the wait.
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["run"]["wait_interrupted"] is True
        assert len(calls) == 1

    def test_measure_window_failure_keeps_the_commands_status(
        self, runner, manager, quick
    ):
        import sys

        from labctl.power.samples import NoPollerError

        self.heartbeat(manager)

        with patch(
            "labctl.power.samples.sbc_window", side_effect=NoPollerError("gone")
        ):
            result = self.invoke(
                runner,
                manager,
                "measure",
                "pi-a",
                "--json",
                "--",
                sys.executable,
                "-c",
                "import sys; sys.exit(3)",
            )

        assert result.exit_code == 3
        data = json.loads(result.stdout)
        assert data["error"] == "no_poller"
        assert data["run"]["exit_status"] == 3

    def test_measure_notes_a_watch_cut_short(self, runner, manager, quick):
        from labctl.power.samples import stop_watches

        self.store(manager, "pi-a", [-3, 8, 18, 28])
        self.heartbeat(manager)
        sbc_id = manager.get_sbc_by_name("pi-a").id
        real_sleep = time.sleep

        def sleep(seconds):
            if seconds == 0.3:  # the run: someone stops every watch
                stop_watches(manager.db, sbc_id)
            real_sleep(seconds)

        with patch("labctl.cli.time.sleep", sleep):
            result = self.invoke(
                runner, manager, "measure", "pi-a", "--seconds", "0.3", "--json"
            )

        assert result.exit_code == 0, result.output
        assert "before the run did" in json.loads(result.stdout)["watch_note"]

    def test_measure_summary_on_a_dead_terminal_keeps_the_status(
        self, runner, manager, quick
    ):
        self.store(manager, "pi-a", [-3, 8, 18, 28])
        self.heartbeat(manager)

        with patch("labctl.cli._print_power_window", side_effect=OSError(5, "EIO")):
            result = self.invoke(runner, manager, "measure", "pi-a", "--seconds", "0.1")

        assert result.exit_code == 0
        assert result.exception is None or isinstance(result.exception, SystemExit)

    def _sigint_child(self, marker):
        return (
            "import signal, sys, time\n"
            f"def stop(*_): open({str(marker)!r}, 'w').write('INT'); sys.exit(7)\n"
            "signal.signal(signal.SIGINT, stop)\n"
            f"open({str(marker.with_name('ready'))!r}, 'w').close()\n"
            "time.sleep(30)\n"
        )

    def test_ctrl_c_at_a_terminal_is_not_sent_twice(self, tmp_path):
        import signal
        import sys

        from labctl.cli import _run_measured_command

        marker = tmp_path / "stopped"
        timer = _signal_when_ready(marker.with_name("ready"), signal.SIGINT)
        try:
            with patch("labctl.cli._terminal_reached_child", return_value=True):
                with patch("labctl.cli.MEASURE_CHILD_GRACE_SECONDS", 0.5):
                    with pytest.raises(KeyboardInterrupt):
                        _run_measured_command(
                            (sys.executable, "-c", self._sigint_child(marker)), False
                        )
        finally:
            timer.cancel()

        # The terminal's own SIGINT would have reached it; labctl sent none,
        # so it was killed after the grace period.
        assert not marker.exists()

    def test_an_interrupt_while_the_command_starts_still_reaches_it(self):
        import subprocess
        import sys

        from labctl.cli import _run_measured_command

        real_popen = subprocess.Popen
        started = []

        def popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            started.append(proc)
            _ctrl_c()  # held off until proc is known
            return proc

        with patch("labctl.cli.subprocess.Popen", popen):
            with patch("labctl.cli._terminal_reached_child", return_value=False):
                with pytest.raises(KeyboardInterrupt):
                    _run_measured_command(
                        (sys.executable, "-c", "import time; time.sleep(30)"), False
                    )

        # Not orphaned: it was stopped (killed by the signal passed on, not
        # left to finish its 30 s) and reaped.
        assert started and started[0].returncode is not None
        assert started[0].returncode != 0

    def test_an_interrupt_just_before_the_unblock_leaves_nothing_blocked(self):
        # With another thread running, the kernel may hand it the signal
        # (it doesn't block it), and Python raises the KeyboardInterrupt in
        # the main thread wherever it is: here, just before the mask is
        # restored. The default_sigint fixture fails the test if that left
        # the mask blocked (seen on CI, Python 3.13).
        import os
        import signal
        import sys

        from labctl.cli import _run_measured_command

        real_sigmask = signal.pthread_sigmask
        raised = []
        parent = os.getpid()  # not the child's preexec_fn unblock

        def sigmask(how, mask):
            if how == signal.SIG_SETMASK and not raised and os.getpid() == parent:
                raised.append(1)
                raise KeyboardInterrupt  # before the mask is set
            return real_sigmask(how, mask)

        with patch("labctl.cli._terminal_reached_child", return_value=False):
            with patch("signal.pthread_sigmask", sigmask):
                with pytest.raises(KeyboardInterrupt):
                    _run_measured_command(
                        (sys.executable, "-c", "import time; time.sleep(30)"), False
                    )

        assert raised

    def test_nohup_keeps_sighup_ignored(self):
        import signal

        from labctl.cli import _measure_signal_handlers, _restore_signal_handlers

        before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            old = _measure_signal_handlers()
            try:
                assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
                assert signal.SIGHUP not in old
                assert signal.SIGTERM in old  # still caught
            finally:
                _restore_signal_handlers(old)
        finally:
            signal.signal(signal.SIGHUP, before)

    def test_a_command_the_interrupt_missed_gets_sigterm_before_sigkill(self, tmp_path):
        import signal
        import sys

        from labctl.cli import _run_measured_command

        marker = tmp_path / "stopped"
        child = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            f"def stop(*_): open({str(marker)!r}, 'w').write('TERM'); sys.exit(7)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            f"open({str(marker.with_name('ready'))!r}, 'w').close()\n"
            "time.sleep(30)\n"
        )
        timer = _signal_when_ready(marker.with_name("ready"), signal.SIGINT)
        try:
            with patch("labctl.cli._terminal_reached_child", return_value=True):
                with patch("labctl.cli.MEASURE_CHILD_GRACE_SECONDS", 0.3):
                    with pytest.raises(KeyboardInterrupt):
                        _run_measured_command((sys.executable, "-c", child), False)
        finally:
            timer.cancel()

        assert marker.read_text() == "TERM"

    def test_ctrl_c_while_the_summary_prints_is_ignored(self, runner, manager, quick):
        import os
        import signal

        from labctl.cli import _print_power_window as real_print

        self.store(manager, "pi-a", [-3, 8, 18, 28])
        self.heartbeat(manager)

        def print_window(result):
            os.kill(os.getpid(), signal.SIGINT)  # a second Ctrl-C, now
            real_print(result)

        with patch("labctl.cli._print_power_window", print_window):
            result = self.invoke(runner, manager, "measure", "pi-a", "--seconds", "0.1")

        assert result.exit_code == 0, result.output
        assert "Energy:" in result.output
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler

    def test_measure_reports_what_the_watch_said_at_the_start(
        self, runner, manager, quick
    ):
        from labctl.power import samples

        self.store(manager, "pi-a", [-3, 8, 18, 28])
        self.heartbeat(manager)
        real_watch = samples.sbc_watch

        def watch(*args, **kwargs):
            result = real_watch(*args, **kwargs)
            if args[2]:
                result.update(note="watches last at most 1 minutes", warning="w")
            return result

        with patch("labctl.power.samples.sbc_watch", watch):
            result = self.invoke(
                runner, manager, "measure", "pi-a", "--seconds", "0.1", "--json"
            )

        data = json.loads(result.stdout)
        assert data["watch_start"] == {
            "note": "watches last at most 1 minutes",
            "warning": "w",
        }

    def test_measure_board_name_after_dashdash(self, runner, manager, quick):
        import sys

        self.store(manager, "pi-a", [-3, 8, 18, 28])
        self.heartbeat(manager)

        result = self.invoke(
            runner, manager, "measure", "--", "pi-a", sys.executable, "-c", "pass"
        )

        assert result.exit_code == 0, result.output
        assert "Command:   exit status 0" in result.output

    def test_watch_stop_with_minutes_is_a_usage_error(self, runner, manager):
        result = self.invoke(
            runner, manager, "watch", "pi-a", "--stop", "--minutes", "30"
        )

        assert result.exit_code == 2
        assert "don't go together" in result.output

    def test_measure_seconds_has_a_floor(self, runner, manager):
        result = self.invoke(runner, manager, "measure", "pi-a", "--seconds", "0.01")

        assert result.exit_code == 2

    def test_sigterm_is_passed_on_to_the_command(self, tmp_path):
        import signal
        import sys

        from labctl.cli import (
            _measure_signal_handlers,
            _MeasureSignal,
            _restore_signal_handlers,
            _run_measured_command,
        )

        marker = tmp_path / "stopped"
        child = (
            "import signal, sys, time\n"
            f"def stop(*_): open({str(marker)!r}, 'w').write('TERM'); sys.exit(7)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            f"open({str(marker.with_name('ready'))!r}, 'w').close()\n"
            "time.sleep(30)\n"
        )
        old = _measure_signal_handlers()
        timer = _signal_when_ready(marker.with_name("ready"), signal.SIGTERM)
        try:
            with pytest.raises(_MeasureSignal):
                _run_measured_command((sys.executable, "-c", child), False)
        finally:
            timer.cancel()
            _restore_signal_handlers(old)

        assert marker.read_text() == "TERM"  # stopped cleanly, not killed

    def test_measure_does_not_end_a_watch_it_never_started(
        self, runner, manager, quick
    ):
        self.heartbeat(manager)
        watch = MagicMock(side_effect=RuntimeError("database is locked"))

        with patch("labctl.power.samples.sbc_watch", watch):
            result = self.invoke(
                runner, manager, "measure", "pi-a", "--seconds", "1", "--json"
            )

        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "internal_error"
        assert watch.call_count == 1  # no power_unwatch for it

    def test_watch_stop_ends_a_left_over_measure_watch(self, runner, manager):
        import os
        import subprocess
        import sys

        from labctl.power.samples import add_watch, watch_end_for

        # A pid that is surely gone: a process that has exited and been reaped.
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        sbc_id = manager.get_sbc_by_name("pi-a").id
        assert self.invoke(runner, manager, "watch", "pi-a").exit_code == 0
        actor = manager.db.execute_one("SELECT requested_by FROM power_watches")[0]
        from labctl.power.samples import _process_start

        start = _process_start(os.getpid())
        left_over = f"{actor}#measure-{dead.pid}-0"
        running = f"{actor}#measure-{os.getpid()}-{start}"  # still running
        # A killed measure whose pid this (later) process has reused.
        reused = f"{actor}#measure-{os.getpid()}-{int(start) - 1}"
        someone_else = f"{actor}x#measure-{dead.pid}-0"
        for who in (left_over, running, reused, someone_else):
            add_watch(manager.db, sbc_id, 60, who)

        result = self.invoke(runner, manager, "watch", "pi-a", "--stop")

        assert "Stopped 3 watches of yours" in result.output  # with its own
        assert "power measure of yours still running" in result.output
        from labctl.core import timeutil

        now = timeutil.now()
        assert watch_end_for(manager.db, sbc_id, left_over) <= now
        assert watch_end_for(manager.db, sbc_id, reused) <= now
        assert watch_end_for(manager.db, sbc_id, running) > now
        assert watch_end_for(manager.db, sbc_id, someone_else) > now

    def test_measure_needs_the_command_after_dashdash(self, runner, manager):
        result = self.invoke(
            runner, manager, "measure", "pi-a", "./bench", "--samples", "10"
        )

        assert result.exit_code == 2
        assert "put the command after --" in result.output

    def test_measure_seconds_leaves_room_in_the_window(self, runner, manager):
        result = self.invoke(runner, manager, "measure", "pi-a", "--seconds", "604800")

        assert result.exit_code == 2

    def test_measure_ends_a_watch_stored_just_before_an_interrupt(
        self, runner, manager, quick
    ):
        from labctl.power import samples
        from labctl.power.samples import watch_ends

        self.heartbeat(manager)
        real_watch = samples.sbc_watch
        calls = []

        def watch(*args, **kwargs):
            calls.append(args[2])
            result = real_watch(*args, **kwargs)
            if len(calls) == 1:  # stored, then Ctrl-C before it returns
                raise KeyboardInterrupt
            return result

        with patch("labctl.power.samples.sbc_watch", watch):
            result = self.invoke(runner, manager, "measure", "pi-a", "--seconds", "1")

        assert result.exit_code == 130
        assert calls[-1] == 0
        assert watch_ends(manager.db, manager.get_sbc_by_name("pi-a").id) is None

    def test_sigint_is_passed_on_to_the_command(self, tmp_path):
        # A SIGINT sent to labctl alone (timeout -s INT, a CI cancel).
        import signal
        import sys

        from labctl.cli import _run_measured_command

        marker = tmp_path / "stopped"
        child = (
            "import signal, sys, time\n"
            f"def stop(*_): open({str(marker)!r}, 'w').write('INT'); sys.exit(7)\n"
            "signal.signal(signal.SIGINT, stop)\n"
            f"open({str(marker.with_name('ready'))!r}, 'w').close()\n"
            "time.sleep(30)\n"
        )
        timer = _signal_when_ready(marker.with_name("ready"), signal.SIGINT)
        try:
            with pytest.raises(KeyboardInterrupt):
                _run_measured_command((sys.executable, "-c", child), False)
        finally:
            timer.cancel()

        assert marker.read_text() == "INT"

    def test_samples_too_long_ago_is_an_invalid_window(self, runner, manager):
        result = self.invoke(
            runner, manager, "samples", "pi-a", "--since", "999999999d", "--json"
        )

        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "invalid_window"
