"""Every path that powers a board on drives its pre_power bindings first
(issue #36), and refuses without switching power when a relay can't be
opened."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from labctl.actuators.base import DriverError, WriteOutcome
from labctl.actuators.mock import MockRelayDriver
from labctl.cli import main
from labctl.core.config import Config, Ser2NetConfig, SerialConfig
from labctl.core.manager import get_manager
from labctl.core.models import (
    ChannelState,
    DesiredState,
    DriverName,
    PlugType,
    PortType,
    SamplePhase,
    ShapeMode,
)
from labctl.power.base import PowerOutcomeUnknownError
from labctl.power.outlet_lock import outlet_lock

STRAP_CLOSED = (1, True, WriteOutcome.OK)
# The board's plug outlet, as the REST/web cycle guard keys it.
OUTLET = ("tasmota", "10.0.0.5", 1)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """A board on a plug with an asserted recovery strap (active=closed)
    on a mock relay, and a power controller that records what the relay
    had been told when power came on."""
    db_path = tmp_path / "labctl.db"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"database_path: {db_path}\n")

    manager = get_manager(db_path)
    sbc = manager.create_sbc(name="board", project="test")
    manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.5", 1)
    manager.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/lab/board", 4100)
    actuator = manager.create_actuator(
        "relay-a", DriverName.LCUS1_SERIAL, device_path="/dev/lab/relay-a"
    )
    channel = manager.add_actuator_channel(
        actuator.id, 1, default_state=ChannelState.OPEN
    )
    binding = manager.create_binding(
        sbc.id,
        "recovery_mode",
        channel.id,
        shape_mode=ShapeMode.LATCH,
        shape_active=ChannelState.CLOSED,
        sample_phase=SamplePhase.PRE_POWER,
    )
    manager.update_binding_desired_state(binding.id, DesiredState.ASSERTED)

    driver = MockRelayDriver(channel_count=2)
    monkeypatch.setattr("labctl.actuators.runtime.get_driver", lambda *a, **kw: driver)
    monkeypatch.setattr("labctl.actuators.runtime.time.sleep", lambda s: None)

    events = []
    controller = MagicMock()
    controller.power_off.side_effect = lambda: events.append("off") or True
    controller.power_on.side_effect = (
        lambda: events.append(("on", list(driver.write_log))) or True
    )
    controller.get_state.return_value = MagicMock(value="on")
    monkeypatch.setattr(
        "labctl.power.base.PowerController.from_plug",
        lambda plug: controller,
    )

    runner = CliRunner()

    def run(*args):
        return runner.invoke(main, ["-c", str(config_path), *args])

    return type(
        "Lab",
        (),
        {
            "manager": manager,
            "db_path": db_path,
            "driver": driver,
            "controller": controller,
            "events": events,
            "run": staticmethod(run),
        },
    )


def _strap_closed_before_on(lab):
    ons = [e for e in lab.events if isinstance(e, tuple)]
    assert ons, f"power never came on: {lab.events}"
    assert all(STRAP_CLOSED in log for _, log in ons), lab.events


@pytest.fixture
def unopenable(lab, monkeypatch):
    def refuse(transport):
        raise DriverError("permission denied opening /dev/lab/relay-a: hint")

    monkeypatch.setattr(lab.driver, "open", refuse)
    return lab


# --- CLI ---


class TestCli:
    def test_power_on(self, lab):
        result = lab.run("power", "on", "board")
        assert result.exit_code == 0, result.output
        _strap_closed_before_on(lab)

    def test_power_cycle(self, lab):
        result = lab.run("power", "cycle", "board", "--yes")
        assert result.exit_code == 0, result.output
        assert lab.events[0] == "off"
        _strap_closed_before_on(lab)

    def test_power_cycle_nan_delay_is_one_error_line(self, lab):
        result = lab.run("power", "cycle", "board", "--delay", "nan", "--yes")
        assert result.exit_code == 1
        assert (
            "Error: delay must be a number of seconds from 0 to 86400" in result.output
        )
        assert "Traceback" not in result.output
        lab.controller.power_off.assert_not_called()

    def test_power_on_sets_straps_of_boards_sharing_the_plug(self, lab):
        """The outlet powers every board on it, so a board sharing it has
        its strap set too, before power comes on."""
        manager = lab.manager
        other = manager.create_sbc(name="board-b", project="test")
        manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 1)
        actuator = manager.get_actuator_by_name("relay-a")
        channel2 = manager.add_actuator_channel(
            actuator.id, 2, default_state=ChannelState.OPEN
        )
        b2 = manager.create_binding(
            other.id,
            "recovery_mode",
            channel2.id,
            shape_mode=ShapeMode.LATCH,
            shape_active=ChannelState.CLOSED,
            sample_phase=SamplePhase.PRE_POWER,
        )
        manager.update_binding_desired_state(b2.id, DesiredState.ASSERTED)

        result = lab.run("power", "on", "board")
        assert result.exit_code == 0, result.output
        ((_, log),) = [e for e in lab.events if isinstance(e, tuple)]
        assert STRAP_CLOSED in log
        assert (2, True, WriteOutcome.OK) in log

    def test_power_cycle_dry_run_refuses_a_delay_the_real_run_would(self, lab):
        result = lab.run(
            "power", "cycle", "board", "--delay", "nan", "--dry-run", "--yes"
        )
        assert result.exit_code == 1
        assert "Error: delay must be a number of seconds" in result.output
        assert "Dry run" not in result.output

    def test_power_cycle_bad_stored_delay_says_how_to_clear_it(self, lab):
        """A delay stored before `edit --cycle-delay` checked the range."""
        import sqlite3

        with closing(sqlite3.connect(lab.db_path)) as db, db:
            db.execute("UPDATE sbcs SET power_cycle_delay_seconds = 1e9")
        result = lab.run("power", "cycle", "board", "-y")
        assert result.exit_code == 1
        assert "labctl edit board --cycle-delay -1" in result.output
        lab.controller.power_off.assert_not_called()

    def test_power_all_on(self, lab):
        result = lab.run("power-all", "on", "--yes")
        assert result.exit_code == 0, result.output
        assert "board: ON OK" in result.output
        _strap_closed_before_on(lab)

    def test_power_all_on_unopenable_relay(self, unopenable):
        result = unopenable.run("power-all", "on", "--yes")
        assert "board: ERROR - " in result.output
        assert "permission denied" in result.output
        unopenable.controller.power_on.assert_not_called()

    @pytest.fixture
    def console(self):
        """The serial console shows the boot pattern straight away."""
        from labctl.serial.capture import CaptureResult

        with patch(
            "labctl.serial.boot_test.capture_serial_output",
            return_value=CaptureResult(output="login:", lines=1, pattern_matched=True),
        ):
            yield

    def test_boot_test(self, lab, console):
        result = lab.run("boot-test", "board", "-e", "login", "--no-deploy", "-r", "2")
        assert result.exit_code == 0, result.output
        assert "2/2" in result.output
        assert lab.events.count("off") == 2
        _strap_closed_before_on(lab)

    def test_boot_test_plug_on_failure_fails_the_run(self, lab, console):
        lab.controller.power_on.side_effect = lambda: False
        result = lab.run("boot-test", "board", "-e", "login", "--no-deploy", "-r", "1")
        assert "0/1" in result.output
        assert "power_on failed on 'board'" in result.output

    def test_boot_test_unopenable_relay_refused_up_front(self, unopenable, console):
        """Found before the image is deployed or any run starts."""
        with patch("labctl.serial.boot_test.run_boot_test") as run_boot_test:
            result = unopenable.run(
                "boot-test", "board", "-e", "login", "--no-deploy", "-r", "2"
            )
        assert result.exit_code == 1
        assert "Error: actuator 'relay-a' for 'recovery_mode' can't be used" in (
            result.output
        )
        assert "Nothing changed." in result.output
        run_boot_test.assert_not_called()
        unopenable.controller.power_off.assert_not_called()

    def test_boot_test_relay_failing_mid_test_fails_the_run(
        self, lab, console, monkeypatch
    ):
        """A relay that goes away after the start is recorded as a failed
        run, like a plug failure."""
        from labctl.actuators import runtime

        real_check = runtime.check_power_on
        calls = []

        def check_then_fail(manager, sbc):
            calls.append(sbc.name)
            if len(calls) > 1:
                raise runtime.PrePowerCheckError("relay gone")
            return real_check(manager, sbc)

        monkeypatch.setattr(runtime, "check_power_on", check_then_fail)
        result = lab.run("boot-test", "board", "-e", "login", "--no-deploy", "-r", "1")
        assert result.exit_code == 0, result.output
        assert "0/1" in result.output
        assert "relay gone" in result.output

    @pytest.fixture
    def sdwire(self, lab):
        device = lab.manager.create_sdwire_device("sdw-1", "bdgrd_sdwirec_001")
        lab.manager.assign_sdwire(lab.manager.get_sbc_by_name("board").id, device.id)
        ctrl = MagicMock()
        ctrl.get_block_device.return_value = "/dev/sdb"
        ctrl.flash_image.return_value = {
            "bytes_written": 3,
            "elapsed_seconds": 0.1,
            "block_device": "/dev/sdb",
        }
        ctrl.update_files.return_value = {
            "copied": ["kernel.img"],
            "renamed": [],
            "deleted": [],
        }
        with patch("labctl.sdwire.controller.SDWireController", return_value=ctrl):
            yield ctrl

    def test_boot_test_deploy_powers_off_before_switching_the_card(
        self, lab, sdwire, console, tmp_path
    ):
        """The card never leaves a running board (bus contention)."""
        image = tmp_path / "kernel.img"
        image.write_bytes(b"img")
        sdwire.switch_to_host.side_effect = lambda: lab.events.append("host")
        result = lab.run(
            "boot-test", "board", "-e", "login", "-r", "1",
            "--image", str(image), "--dest", "kernel.img",
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert lab.events[:2] == ["off", "host"], lab.events
        sdwire.update_files.assert_called_once()
        _strap_closed_before_on(lab)

    @pytest.mark.parametrize("failure", ["false", "raises"])
    def test_boot_test_deploy_refused_when_power_off_fails(
        self, lab, sdwire, console, tmp_path, failure
    ):
        image = tmp_path / "kernel.img"
        image.write_bytes(b"img")
        if failure == "false":
            lab.controller.power_off.side_effect = lambda: False
        else:
            lab.controller.power_off.side_effect = OSError("plug unreachable")
        result = lab.run(
            "boot-test", "board", "-e", "login", "-r", "1",
            "--image", str(image), "--dest", "kernel.img",
        )  # fmt: skip
        assert result.exit_code == 1
        assert "could not power off 'board' before switching its SD card" in (
            result.output
        )
        assert "nothing was written to the card" in result.output
        if failure == "raises":
            assert "plug unreachable" in result.output
        sdwire.switch_to_host.assert_not_called()
        sdwire.update_files.assert_not_called()
        lab.controller.power_on.assert_not_called()

    @pytest.mark.parametrize("failure", [RuntimeError, OSError])
    def test_boot_test_deploy_failure_after_power_off_says_board_left_off(
        self, lab, sdwire, console, tmp_path, failure
    ):
        """Any failure once the board is off is one Error line (no
        traceback), hands the card back, and says the board is off."""
        image = tmp_path / "kernel.img"
        image.write_bytes(b"img")
        sdwire.update_files.side_effect = failure("mount failed")
        result = lab.run(
            "boot-test", "board", "-e", "login", "-r", "1",
            "--image", str(image), "--dest", "kernel.img",
        )  # fmt: skip
        assert result.exit_code == 1
        assert not isinstance(result.exception, failure), result.exception
        assert "deploy to 'board' failed: mount failed" in result.output
        assert "left powered off" in result.output
        sdwire.switch_to_dut.assert_called_once()
        lab.controller.power_on.assert_not_called()

    @pytest.mark.parametrize("command", ["flash", "update"])
    def test_sdwire_write_refused_when_power_off_fails(
        self, lab, sdwire, tmp_path, command
    ):
        """The card is never switched away from a board that may be running
        (it used to carry on with a warning)."""
        image = tmp_path / "image.img"
        image.write_bytes(b"img")
        lab.controller.power_off.side_effect = lambda: False
        if command == "flash":
            args = ("sdwire", "flash", "board", str(image), "--no-reboot", "-y")
        else:
            args = (
                "sdwire", "update", "board", "-p", "1", "--copy",
                f"{image}:kernel.img", "-y",
            )  # fmt: skip
        result = lab.run(*args)
        assert result.exit_code == 1
        assert "could not power off 'board'" in result.output
        assert "nothing was written to the card" in result.output
        sdwire.switch_to_host.assert_not_called()
        sdwire.flash_image.assert_not_called()
        sdwire.update_files.assert_not_called()

    def test_sdwire_flash_reboot(self, lab, sdwire, tmp_path):
        image = tmp_path / "image.img"
        image.write_bytes(b"img")
        result = lab.run("sdwire", "flash", "board", str(image), "--yes")
        assert result.exit_code == 0, result.output
        _strap_closed_before_on(lab)

    def test_sdwire_flash_unopenable_relay_refused_up_front(
        self, unopenable, sdwire, tmp_path
    ):
        """Found before the board is switched off and the card written."""
        image = tmp_path / "image.img"
        image.write_bytes(b"img")
        result = unopenable.run("sdwire", "flash", "board", str(image), "--yes")
        assert result.exit_code == 1
        assert "Error: actuator 'relay-a' for 'recovery_mode' can't be used" in (
            result.output
        )
        assert "Nothing changed." in result.output
        unopenable.controller.power_off.assert_not_called()
        sdwire.switch_to_host.assert_not_called()
        sdwire.flash_image.assert_not_called()

    def test_sdwire_flash_no_reboot_skips_the_relay_check(
        self, unopenable, sdwire, tmp_path
    ):
        image = tmp_path / "image.img"
        image.write_bytes(b"img")
        result = unopenable.run(
            "sdwire", "flash", "board", str(image), "--no-reboot", "--yes"
        )
        assert result.exit_code == 0, result.output
        sdwire.flash_image.assert_called_once()

    def test_sdwire_flash_strap_failure_after_flash(self, lab, sdwire, tmp_path):
        """The relay passes the check but the write fails at reboot: the
        error says the board was flashed and left off."""
        image = tmp_path / "image.img"
        image.write_bytes(b"img")
        lab.driver.next_write_outcome = WriteOutcome.WRITE_FAILED
        result = lab.run("sdwire", "flash", "board", str(image), "--yes")
        assert result.exit_code == 1
        assert "Error: flashed, but the power cycle failed and board may be off: " in (
            result.output
        )
        assert "'board' was left powered off" in result.output
        lab.controller.power_on.assert_not_called()

    def test_sdwire_update_reboot(self, lab, sdwire, tmp_path):
        source = tmp_path / "kernel.img"
        source.write_bytes(b"img")
        result = lab.run(
            "sdwire",
            "update",
            "board",
            "-p",
            "1",
            "--copy",
            f"{source}:kernel.img",
            "--reboot",
            "--yes",
        )
        assert result.exit_code == 0, result.output
        _strap_closed_before_on(lab)

    def test_sdwire_update_unopenable_relay(self, unopenable, sdwire, tmp_path):
        source = tmp_path / "kernel.img"
        source.write_bytes(b"img")
        result = unopenable.run(
            "sdwire",
            "update",
            "board",
            "-p",
            "1",
            "--copy",
            f"{source}:kernel.img",
            "--reboot",
            "--yes",
        )
        assert result.exit_code == 1
        assert "Error: actuator 'relay-a' for 'recovery_mode' can't be used" in (
            result.output
        )
        unopenable.controller.power_off.assert_not_called()
        sdwire.update_files.assert_not_called()


# --- MCP ---


class TestMcp:
    @pytest.fixture(autouse=True)
    def _manager(self, lab):
        # The two-step confirmation (D012) is tested elsewhere.
        with (
            patch("labctl.mcp_server._get_manager", return_value=lab.manager),
            patch("labctl.mcp_server._confirmation_required", return_value=False),
        ):
            yield

    def test_power_on(self, lab):
        from labctl.mcp_server import power_on

        assert power_on(sbc_name="board").startswith("Power ON: board")
        _strap_closed_before_on(lab)

    def test_power_cycle(self, lab):
        from labctl.mcp_server import power_cycle

        assert power_cycle(sbc_name="board", delay=0.0).startswith("Power cycled")
        assert lab.events[0] == "off"
        _strap_closed_before_on(lab)

    def test_power_on_unopenable_relay(self, unopenable):
        from labctl.mcp_server import power_on

        result = power_on(sbc_name="board")
        assert result.startswith("Error: ")
        assert "permission denied" in result
        unopenable.controller.power_on.assert_not_called()

    def test_power_cycle_unopenable_relay_leaves_board_on(self, unopenable):
        from labctl.mcp_server import power_cycle

        result = power_cycle(sbc_name="board", delay=0.0)
        assert result.startswith(
            "Error: actuator 'relay-a' for 'recovery_mode' can't be used"
        )
        unopenable.controller.power_off.assert_not_called()


# --- Web ---


@pytest.fixture
def client(lab, monkeypatch):
    from labctl.web.app import create_app

    # The REST cycle rate limit is per board name, module-wide.
    monkeypatch.setattr("labctl.web.api._power_cycle_times", {})
    monkeypatch.setattr("labctl.web.api._power_cycles_in_progress", set())

    config = Config(
        database_path=lab.db_path,
        serial=SerialConfig(dev_dir=Path("/dev/lab")),
        ser2net=Ser2NetConfig(enabled=False),
    )
    app = create_app(config)
    app.config["TESTING"] = True
    return app.test_client()


class TestWeb:
    @pytest.mark.parametrize("action", ["on", "cycle"])
    def test_api(self, lab, client, action):
        resp = client.post(
            "/api/sbcs/board/power", json={"action": action, "delay": 0.0}
        )
        assert resp.status_code == 200, resp.get_json()
        _strap_closed_before_on(lab)

    @pytest.mark.parametrize("action", ["on", "cycle"])
    def test_api_unopenable_relay(self, unopenable, client, action):
        resp = client.post(
            "/api/sbcs/board/power", json={"action": action, "delay": 0.0}
        )
        # Refused before anything was switched.
        assert resp.status_code == 409
        assert resp.get_json()["switched"] is False
        assert "permission denied" in resp.get_json()["error"]
        unopenable.controller.power_on.assert_not_called()
        unopenable.controller.power_off.assert_not_called()

    def test_api_on_strap_write_failure_is_not_switched(self, lab, client):
        lab.driver.next_write_outcome = WriteOutcome.WRITE_FAILED
        resp = client.post("/api/sbcs/board/power", json={"action": "on"})
        assert resp.status_code == 409
        assert resp.get_json()["switched"] is False
        lab.controller.power_on.assert_not_called()

    def test_api_cycle_strap_write_failure_after_power_off(self, lab, client):
        lab.driver.next_write_outcome = WriteOutcome.WRITE_FAILED
        resp = client.post(
            "/api/sbcs/board/power", json={"action": "cycle", "delay": 0.0}
        )
        assert resp.status_code == 500
        assert "left powered off" in resp.get_json()["error"]
        assert "switched" not in resp.get_json()

    @pytest.mark.parametrize(
        "delay", ["5", -1, None, True, "Infinity", 1e20, "10" * 200]
    )
    def test_api_bad_delay_refused_before_power_off(self, lab, client, delay):
        if delay == "Infinity":  # the JSON token, which Python parses to inf
            body = '{"action": "cycle", "delay": Infinity}'
        elif delay == "10" * 200:  # an int too large for a float
            body = '{"action": "cycle", "delay": ' + delay + "}"
        else:
            body = json.dumps({"action": "cycle", "delay": delay})
        resp = client.post(
            "/api/sbcs/board/power", data=body, content_type="application/json"
        )
        assert resp.status_code == 400
        assert "delay" in resp.get_json()["error"]
        lab.controller.power_off.assert_not_called()

    @pytest.mark.parametrize("action", ["on", "cycle"])
    def test_view(self, lab, client, action):
        resp = client.post(f"/sbc/board/power/{action}")
        assert resp.status_code == 302
        _strap_closed_before_on(lab)

    @pytest.mark.parametrize("action", ["on", "cycle"])
    def test_view_unopenable_relay(self, unopenable, client, action):
        resp = client.post(f"/sbc/board/power/{action}", follow_redirects=True)
        assert b"permission denied" in resp.data
        unopenable.controller.power_on.assert_not_called()
        unopenable.controller.power_off.assert_not_called()


# --- The stored cycle delay on every path (#41) ---


class TestStoredCycleDelay:
    """The board's stored cycle delay is the default and the minimum of
    every power cycle, and an out-of-range one (stored before `edit
    --cycle-delay` checked the range) is refused before anything is
    switched or written."""

    @pytest.fixture
    def slept(self, lab, monkeypatch):
        waits = []
        monkeypatch.setattr("labctl.actuators.runtime.time.sleep", waits.append)
        return waits

    @staticmethod
    def _store(lab, value):
        import sqlite3

        with closing(sqlite3.connect(lab.db_path)) as db, db:
            db.execute("UPDATE sbcs SET power_cycle_delay_seconds = ?", (value,))

    @pytest.fixture
    def sdwire(self, lab):
        device = lab.manager.create_sdwire_device("sdw-1", "bdgrd_sdwirec_001")
        lab.manager.assign_sdwire(lab.manager.get_sbc_by_name("board").id, device.id)
        ctrl = MagicMock()
        ctrl.get_block_device.return_value = "/dev/sdb"
        ctrl.flash_image.return_value = {
            "bytes_written": 3,
            "elapsed_seconds": 0.1,
            "block_device": "/dev/sdb",
        }
        ctrl.update_files.return_value = {
            "copied": ["kernel.img"],
            "renamed": [],
            "deleted": [],
        }
        with (
            patch("labctl.sdwire.controller.SDWireController", return_value=ctrl),
            patch("time.sleep"),
        ):
            yield ctrl

    @pytest.fixture
    def console(self):
        from labctl.serial.capture import CaptureResult

        with patch(
            "labctl.serial.boot_test.capture_serial_output",
            return_value=CaptureResult(output="login:", lines=1, pattern_matched=True),
        ):
            yield

    @pytest.fixture
    def image(self, tmp_path):
        path = tmp_path / "image.img"
        path.write_bytes(b"img")
        return path

    def test_sdwire_flash_reboot_waits_stored_delay(self, lab, sdwire, image, slept):
        self._store(lab, 8.0)
        result = lab.run("sdwire", "flash", "board", str(image), "--yes")
        assert result.exit_code == 0, result.output
        # time.sleep is patched process-wide; the others are settle waits.
        assert 8.0 in slept and 3.0 not in slept

    def test_sdwire_flash_dry_run_shows_delay(self, lab, sdwire, image):
        self._store(lab, 8.0)
        result = lab.run("sdwire", "flash", "board", str(image), "--dry-run")
        assert result.exit_code == 0, result.output
        assert (
            "power-cycle board (waiting 8.0s between off and on: the SBC minimum)"
            in result.output
        )

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_sdwire_flash_refuses_bad_stored_delay(self, lab, sdwire, image, dry_run):
        self._store(lab, 1e9)
        args = ["sdwire", "flash", "board", str(image), "--yes"]
        result = lab.run(*args, *(["--dry-run"] if dry_run else []))
        assert result.exit_code == 1
        assert "the cycle delay stored for 'board'" in result.output
        assert "labctl edit board --cycle-delay -1. Nothing changed." in result.output
        lab.controller.power_off.assert_not_called()
        sdwire.switch_to_host.assert_not_called()
        sdwire.flash_image.assert_not_called()

    def test_sdwire_flash_no_reboot_ignores_bad_stored_delay(self, lab, sdwire, image):
        """No power cycle, so no delay to check."""
        self._store(lab, 1e9)
        result = lab.run("sdwire", "flash", "board", str(image), "--no-reboot", "-y")
        assert result.exit_code == 0, result.output

    def test_sdwire_update_reboot_waits_stored_delay(self, lab, sdwire, slept):
        self._store(lab, 6.0)
        result = lab.run(
            "sdwire", "update", "board", "-p", "1", "-d", "x", "--reboot", "--yes"
        )
        assert result.exit_code == 0, result.output
        assert 6.0 in slept and 3.0 not in slept

    def test_sdwire_update_dry_run_shows_delay(self, lab, sdwire):
        result = lab.run(
            "sdwire", "update", "board", "-p", "1", "-d", "x", "--reboot", "--dry-run"
        )
        assert result.exit_code == 0, result.output
        assert (
            "power-cycle board (waiting 3.0s between off and on: the default minimum)"
            in result.output
        )

    def test_sdwire_update_refuses_bad_stored_delay(self, lab, sdwire):
        self._store(lab, -5.0)
        result = lab.run(
            "sdwire", "update", "board", "-p", "1", "-d", "x", "--reboot", "--yes"
        )
        assert result.exit_code == 1
        assert "the cycle delay stored for 'board'" in result.output
        lab.controller.power_off.assert_not_called()
        sdwire.update_files.assert_not_called()

    def test_boot_test_waits_stored_delay(self, lab, console, slept):
        self._store(lab, 4.5)
        result = lab.run("boot-test", "board", "-e", "login", "--no-deploy", "-r", "2")
        assert result.exit_code == 0, result.output
        assert slept.count(4.5) == 2 and 3.0 not in slept

    def test_boot_test_refuses_bad_stored_delay(self, lab, sdwire, console, image):
        self._store(lab, 1e9)
        result = lab.run(
            "boot-test", "board", "-i", str(image), "-d", "k.img", "-e", "login"
        )
        assert result.exit_code == 1
        assert "the cycle delay stored for 'board'" in result.output
        assert "Nothing changed." in result.output
        lab.controller.power_off.assert_not_called()
        sdwire.update_files.assert_not_called()

    @pytest.mark.parametrize("command", ["enter-recovery", "exit-recovery"])
    def test_recovery_refuses_bad_stored_delay(self, lab, slept, command):
        self._store(lab, 1e9)
        result = lab.run(command, "board", "--yes")
        assert result.exit_code == 1
        assert "labctl edit board --cycle-delay -1" in result.output
        assert "Traceback" not in result.output
        lab.controller.power_off.assert_not_called()
        assert slept == []

    def test_power_cycle_bad_stored_delay_is_one_error_line(self, lab):
        self._store(lab, 1e9)
        result = lab.run("power", "cycle", "board", "--delay", "5", "-y")
        assert result.exit_code == 1
        errors = [line for line in result.output.splitlines() if "Error" in line]
        assert errors == [
            "Error: the cycle delay stored for 'board' (1000000000.0) is out of "
            "range (0 to 86400 seconds); clear it with: labctl edit board "
            "--cycle-delay -1"
        ]
        lab.controller.power_off.assert_not_called()

    def test_mcp_power_cycle_waits_stored_minimum(self, lab, slept):
        from labctl import mcp_server

        self._store(lab, 5.0)
        with (
            patch.object(mcp_server, "_get_manager", return_value=lab.manager),
            patch.object(mcp_server, "_confirmation_required", return_value=False),
            patch.object(mcp_server, "_check_claim", return_value=None),
        ):
            result = mcp_server.power_cycle(sbc_name="board", delay=0.5)
        assert result.startswith("Power cycled: board (delay: 5.0s)")
        assert slept == [5.0]

    def test_api_cycle_defaults_to_stored_delay(self, lab, client, slept):
        self._store(lab, 2.5)
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()["delay_seconds"] == 2.5
        assert slept == [2.5]

    def test_api_cycle_raises_delay_to_stored_minimum(self, lab, client, slept):
        self._store(lab, 2.5)
        resp = client.post(
            "/api/sbcs/board/power", json={"action": "cycle", "delay": 1}
        )
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()["delay_seconds"] == 2.5
        assert slept == [2.5]

    def test_api_cycle_refuses_bad_stored_delay(self, lab, client, slept):
        self._store(lab, 1e9)
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 400
        assert "labctl edit board --cycle-delay -1" in resp.get_json()["error"]
        lab.controller.power_off.assert_not_called()
        assert slept == []

    def test_view_cycle_waits_stored_delay(self, lab, client, slept):
        self._store(lab, 3.5)
        resp = client.post("/sbc/board/power/cycle")
        assert resp.status_code == 302
        assert slept == [3.5]

    def test_view_cycle_refuses_bad_stored_delay(self, lab, client, slept):
        self._store(lab, 1e9)
        resp = client.post("/sbc/board/power/cycle")
        assert resp.status_code == 302
        lab.controller.power_off.assert_not_called()
        assert slept == []


class TestCycleRuleAndOverlap:
    """One delay rule on every surface, and REST/web cycles of a board
    don't overlap (#41 review)."""

    def test_cli_negative_delay_is_an_error(self, lab):
        result = lab.run("power", "cycle", "board", "--delay", "-1", "-y")
        assert result.exit_code == 1
        assert "Error: delay must be a number of seconds from 0 to 86400" in (
            result.output
        )
        lab.controller.power_off.assert_not_called()

    def test_cli_small_delay_raised_with_warning(self, lab):
        result = lab.run("power", "cycle", "board", "--delay", "1", "-y")
        assert result.exit_code == 0, result.output
        assert "--delay 1.0s is below the default minimum of 3.0s" in result.output

    def test_api_small_delay_raised_to_default_floor(self, lab, client):
        resp = client.post(
            "/api/sbcs/board/power", json={"action": "cycle", "delay": 0.5}
        )
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()["delay_seconds"] == 3.0

    def test_api_null_delay_refused(self, lab, client):
        resp = client.post(
            "/api/sbcs/board/power", json={"action": "cycle", "delay": None}
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == (
            "delay must be a number of seconds, not null"
        )
        lab.controller.power_off.assert_not_called()

    def test_api_marks_the_cycle_in_progress_while_it_waits(
        self, lab, client, monkeypatch
    ):
        from labctl.web import api

        seen = []
        monkeypatch.setattr(
            "labctl.actuators.runtime.time.sleep",
            lambda s: seen.append(OUTLET in api._power_cycles_in_progress),
        )
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 200, resp.get_json()
        assert seen == [True]
        assert OUTLET not in api._power_cycles_in_progress

    def test_api_overlapping_cycle_refused(self, lab, client, monkeypatch):
        from labctl.web import api

        monkeypatch.setattr(api, "_power_cycles_in_progress", {OUTLET})
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 429
        assert "already in progress" in resp.get_json()["error"]
        lab.controller.power_off.assert_not_called()

    def test_api_failed_cycle_clears_the_marker(self, lab, client):
        from labctl.web import api

        lab.controller.power_off.side_effect = RuntimeError("plug gone")
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 500
        assert OUTLET not in api._power_cycles_in_progress
        # One that switched nothing doesn't start the rate-limit interval.
        assert OUTLET not in api._power_cycle_times

    @pytest.mark.parametrize("surface", ["api", "view"])
    @pytest.mark.parametrize(
        "off,on",
        [
            (False, None),  # a timeout is reported so: it may have switched
            (PowerOutcomeUnknownError("timed out"), None),
            (AttributeError("a reply without a state"), None),
            (True, RuntimeError("plug gone")),
            (True, sqlite3.OperationalError("database is locked")),
        ],
    )
    def test_failed_cycle_that_switched_is_rate_limited(
        self, lab, client, surface, off, on
    ):
        """#38: the outlet was cycled as far as the hardware is concerned."""

        def step(result):
            if isinstance(result, Exception):
                raise result
            return result

        lab.controller.power_off.side_effect = lambda: step(off)
        lab.controller.power_on.side_effect = lambda: step(on)
        if surface == "api":
            resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
            assert resp.status_code == 500
        else:
            client.post("/sbc/board/power/cycle")
        lab.controller.power_off.assert_called_once()
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 429
        assert "Rate limited" in resp.get_json()["error"]

    def test_view_overlapping_cycle_refused(self, lab, client, monkeypatch):
        from labctl.web import api

        monkeypatch.setattr(api, "_power_cycles_in_progress", {OUTLET})
        resp = client.post("/sbc/board/power/cycle")
        assert resp.status_code == 302
        lab.controller.power_off.assert_not_called()

    def test_view_cycle_rate_limited_after_rest_cycle(self, lab, client):
        assert (
            client.post("/api/sbcs/board/power", json={"action": "cycle"}).status_code
            == 200
        )
        lab.controller.power_off.reset_mock()
        client.post("/sbc/board/power/cycle")
        lab.controller.power_off.assert_not_called()


class TestOutletRules:
    """Boards on one plug outlet are cycled together (#41 review 2): the
    largest stored delay among them is the floor, and REST/web guards are
    per outlet."""

    @pytest.fixture
    def sharer(self, lab):
        other = lab.manager.create_sbc(name="board-b", project="test")
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 1)
        return other

    @staticmethod
    def _store(lab, name, value):
        import sqlite3

        with closing(sqlite3.connect(lab.db_path)) as db, db:
            db.execute(
                "UPDATE sbcs SET power_cycle_delay_seconds = ? WHERE name = ?",
                (value, name),
            )

    @pytest.fixture
    def slept(self, lab, monkeypatch):
        waits = []
        monkeypatch.setattr("labctl.actuators.runtime.time.sleep", waits.append)
        return waits

    def test_cli_cycle_uses_sharers_larger_delay(self, lab, sharer, slept):
        self._store(lab, "board", 4.0)
        self._store(lab, "board-b", 9.0)
        result = lab.run("power", "cycle", "board", "-y")
        assert result.exit_code == 0, result.output
        assert slept == [9.0]

    def test_cli_warning_names_the_sharer(self, lab, sharer):
        self._store(lab, "board-b", 9.0)
        result = lab.run("power", "cycle", "board", "--delay", "5", "-y")
        assert result.exit_code == 0, result.output
        assert (
            "--delay 5.0s is below the minimum of 'board-b' (on the same "
            "outlet) of 9.0s"
        ) in result.output

    def test_sharers_bad_stored_delay_refuses(self, lab, sharer, slept):
        self._store(lab, "board-b", 1e9)
        result = lab.run("power", "cycle", "board", "-y")
        assert result.exit_code == 1
        assert "the cycle delay stored for 'board-b'" in result.output
        assert "('board-b' shares 'board''s power outlet)" in result.output
        lab.controller.power_off.assert_not_called()
        assert slept == []

    def test_api_cycle_uses_sharers_larger_delay(self, lab, sharer, client, slept):
        self._store(lab, "board-b", 6.0)
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()["delay_seconds"] == 6.0

    def test_api_sharers_cycle_blocks_this_boards_cycle(
        self, lab, sharer, client, monkeypatch
    ):
        """board-b's cycle switches board's outlet too."""
        from labctl.web import api

        monkeypatch.setattr(api, "_power_cycles_in_progress", {OUTLET})
        resp = client.post("/api/sbcs/board-b/power", json={"action": "cycle"})
        assert resp.status_code == 429
        assert "power outlet is already in progress" in resp.get_json()["error"]
        lab.controller.power_off.assert_not_called()

    def test_api_rate_limit_is_per_outlet(self, lab, sharer, client):
        assert (
            client.post("/api/sbcs/board/power", json={"action": "cycle"}).status_code
            == 200
        )
        resp = client.post("/api/sbcs/board-b/power", json={"action": "cycle"})
        assert resp.status_code == 429
        assert "Rate limited" in resp.get_json()["error"]

    def test_api_other_outlet_not_blocked(self, lab, client, monkeypatch):
        from labctl.web import api

        monkeypatch.setattr(
            api, "_power_cycles_in_progress", {("tasmota", "10.0.0.5", 2)}
        )
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 200, resp.get_json()

    def test_api_whole_device_index_overlaps(self, lab, client, monkeypatch):
        from labctl.web import api

        monkeypatch.setattr(
            api, "_power_cycles_in_progress", {("tasmota", "10.0.0.5", 0)}
        )
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 429

    @pytest.mark.parametrize("action", ["on", "off"])
    def test_api_on_off_refused_mid_cycle(
        self, lab, sharer, client, monkeypatch, action
    ):
        from labctl.web import api

        monkeypatch.setattr(api, "_power_cycles_in_progress", {OUTLET})
        resp = client.post("/api/sbcs/board-b/power", json={"action": action})
        assert resp.status_code == 409
        body = resp.get_json()
        assert body["switched"] is False
        assert "power outlet is in progress" in body["error"]
        lab.controller.power_on.assert_not_called()
        lab.controller.power_off.assert_not_called()

    @pytest.mark.parametrize("action", ["on", "off"])
    def test_view_on_off_refused_mid_cycle(self, lab, client, monkeypatch, action):
        from labctl.web import api

        monkeypatch.setattr(api, "_power_cycles_in_progress", {OUTLET})
        resp = client.post(f"/sbc/board/power/{action}")
        assert resp.status_code == 302
        lab.controller.power_on.assert_not_called()
        lab.controller.power_off.assert_not_called()

    def test_api_on_allowed_when_no_cycle_running(self, lab, client):
        resp = client.post("/api/sbcs/board/power", json={"action": "on"})
        assert resp.status_code == 200, resp.get_json()


class TestOutletFloorPerBoard:
    """Each board's floor is its stored delay or 3 s, and the outlet's is
    the largest (#41 review 3)."""

    @pytest.fixture
    def sharer(self, lab):
        other = lab.manager.create_sbc(name="board-b", project="test")
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 1)
        return other

    def test_sharers_short_delay_doesnt_lower_this_board(
        self, lab, sharer, monkeypatch
    ):
        import sqlite3

        with closing(sqlite3.connect(lab.db_path)) as db, db:
            db.execute(
                "UPDATE sbcs SET power_cycle_delay_seconds = 0.5 WHERE name = 'board-b'"
            )
        waits = []
        monkeypatch.setattr("labctl.actuators.runtime.time.sleep", waits.append)
        result = lab.run("power", "cycle", "board", "-y")
        assert result.exit_code == 0, result.output
        assert waits == [3.0]


class TestNoPlugWrites:
    """Writing the card of a board with no plug is refused unless
    --no-plug-ok / no_plug_ok (#41 review 4)."""

    @pytest.fixture
    def unplugged(self, lab):
        manager = lab.manager
        sbc = manager.create_sbc(name="loose", project="test")
        device = manager.create_sdwire_device("sdw-2", "bdgrd_sdwirec_002")
        manager.assign_sdwire(sbc.id, device.id)
        ctrl = MagicMock()
        ctrl.get_block_device.return_value = "/dev/sdb"
        ctrl.flash_image.return_value = {
            "bytes_written": 3,
            "elapsed_seconds": 0.1,
            "block_device": "/dev/sdb",
        }
        ctrl.update_files.return_value = {"copied": [], "renamed": [], "deleted": ["x"]}
        with (
            patch("labctl.sdwire.controller.SDWireController", return_value=ctrl),
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("time.sleep"),
        ):
            yield ctrl

    @pytest.fixture
    def image(self, tmp_path):
        path = tmp_path / "image.img"
        path.write_bytes(b"img")
        return path

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_cli_flash_refused(self, lab, unplugged, image, dry_run):
        args = ["sdwire", "flash", "loose", str(image), "-y"]
        result = lab.run(*args, *(["--dry-run"] if dry_run else []))
        assert result.exit_code == 1
        assert "'loose' has no power plug" in result.output
        assert "rerun with --no-plug-ok" in result.output
        unplugged.switch_to_host.assert_not_called()

    def test_cli_flash_no_plug_ok(self, lab, unplugged, image):
        result = lab.run("sdwire", "flash", "loose", str(image), "-y", "--no-plug-ok")
        assert result.exit_code == 0, result.output
        unplugged.flash_image.assert_called_once()

    def test_cli_flash_dry_run_says_power_off_skipped(self, lab, unplugged, image):
        result = lab.run(
            "sdwire", "flash", "loose", str(image), "--no-plug-ok", "--dry-run"
        )
        assert result.exit_code == 0, result.output
        assert "skip the power-off of loose (no power plug; --no-plug-ok)" in (
            result.output
        )

    def test_cli_update_refused(self, lab, unplugged):
        result = lab.run("sdwire", "update", "loose", "-p", "1", "-d", "x", "-y")
        assert result.exit_code == 1
        assert "'loose' has no power plug" in result.output
        unplugged.update_files.assert_not_called()

    def test_cli_update_no_plug_ok(self, lab, unplugged):
        result = lab.run(
            "sdwire", "update", "loose", "-p", "1", "-d", "x", "-y", "--no-plug-ok"
        )
        assert result.exit_code == 0, result.output
        unplugged.update_files.assert_called_once()

    def _mcp(self, lab):
        from labctl import mcp_server

        return (
            patch.object(mcp_server, "_get_manager", return_value=lab.manager),
            patch.object(mcp_server, "_check_claim", return_value=None),
        )

    def test_mcp_update_refused_and_ok(self, lab, unplugged):
        from labctl import mcp_server

        a, b = self._mcp(lab)
        with (
            a,
            b,
            patch.object(mcp_server, "_confirmation_required", return_value=False),
        ):
            result = mcp_server.sdwire_update(
                sbc_name="loose", partition=1, deletes=["x"]
            )
            assert result.startswith("Error: 'loose' has no power plug")
            assert "no_plug_ok=true" in result
            unplugged.update_files.assert_not_called()
            result = mcp_server.sdwire_update(
                sbc_name="loose", partition=1, deletes=["x"], no_plug_ok=True
            )
        assert result.startswith("Partition 1: Deleted: x"), result

    def test_mcp_flash_refused(self, lab, unplugged):
        from labctl import mcp_server

        a, b = self._mcp(lab)
        with (
            a,
            b,
            patch.object(mcp_server, "_confirmation_required", return_value=False),
        ):
            result = mcp_server.flash_image(sbc_name="loose", image_path="/nope.img")
        assert result.startswith("Error: 'loose' has no power plug")
        unplugged.flash_image.assert_not_called()

    def test_mcp_plan_refuses_without_token(self, lab, unplugged):
        from labctl import mcp_server
        from labctl.core.config import Config

        a, b = self._mcp(lab)
        with a, b, patch.object(mcp_server, "_get_config", return_value=Config()):
            result = mcp_server.flash_image(sbc_name="loose", image_path="/x.img")
            assert result.startswith("Error: 'loose' has no power plug")
            assert "confirm_token" not in result
            plan = json.loads(
                mcp_server.sdwire_update(
                    sbc_name="loose", partition=1, deletes=["x"], no_plug_ok=True
                )
            )
        assert plan["will_do"] == {
            "power_off": "not switched off: no power plug (no_plug_ok)"
        }


# --- The claim is lost while a cycle has the board off (#143, D033) ---


DELAY = 47.0  # the stored cycle delay, to tell its sleep from other waits
OTHER = ("other-agent", "other-session", "mcp", 600, "taking over")


def _expire(lab):
    import sqlite3

    with closing(sqlite3.connect(lab.db_path)) as db, db:
        db.execute("UPDATE claims SET expires_at = '2020-01-01 00:00:00.000000'")


LOSSES = {
    "lapsed": (_expire, "no longer held by this caller"),
    "force-released": (
        lambda lab: lab.manager.force_release_claim("board", "op", "needed"),
        "no longer held by this caller",
    ),
    "taken over": (
        lambda lab: (
            lab.manager.force_release_claim("board", "op", "needed"),
            lab.manager.claim_sbc("board", *OTHER),
        ),
        "now claimed by 'other-agent'",
    ),
}


class TestClaimLostMidCycle:
    """The board is left off, no strap is driven, nothing more is
    switched, and each surface says so in its own way."""

    @pytest.fixture(autouse=True)
    def _stored_delay(self, lab):
        import sqlite3

        with closing(sqlite3.connect(lab.db_path)) as db, db:
            db.execute("UPDATE sbcs SET power_cycle_delay_seconds = ?", (DELAY,))

    @pytest.fixture
    def during_delay(self, lab, monkeypatch):
        """Run a function once, in the first sleep of the cycle delay."""

        def arrange(fn):
            pending = [fn]

            def sleep(seconds):
                # A power-on waits for what is left of the delay instead.
                if pending and DELAY - 5 < seconds <= DELAY:
                    pending.pop()(lab)

            monkeypatch.setattr("time.sleep", sleep)
            return pending

        return arrange

    @pytest.fixture(params=LOSSES)
    def lost(self, request, during_delay):
        lose, why = LOSSES[request.param]
        during_delay(lose)
        return why

    @pytest.fixture
    def taken(self, during_delay):
        during_delay(lambda lab: lab.manager.claim_sbc("board", *OTHER))
        return "'board' is now claimed by 'other-agent'"

    @pytest.fixture
    def card(self, lab, tmp_path):
        device = lab.manager.create_sdwire_device("sdw-1", "bdgrd_sdwirec_001")
        lab.manager.assign_sdwire(lab.manager.get_sbc_by_name("board").id, device.id)
        ctrl = MagicMock()
        ctrl.get_block_device.return_value = "/dev/sdb"
        ctrl.flash_image.return_value = {
            "bytes_written": 3,
            "elapsed_seconds": 0.1,
            "block_device": "/dev/sdb",
        }
        ctrl.update_files.return_value = {"copied": [], "renamed": [], "deleted": ["x"]}
        ctrl.image = tmp_path / "image.img"
        ctrl.image.write_bytes(b"img")
        with (
            patch("labctl.sdwire.controller.SDWireController", return_value=ctrl),
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
        ):
            yield ctrl

    @pytest.fixture
    def console(self):
        from labctl.serial.capture import CaptureResult

        with patch(
            "labctl.serial.boot_test.capture_serial_output",
            return_value=CaptureResult(output="login:", lines=1, pattern_matched=True),
        ):
            yield

    @pytest.fixture
    def mcp(self, lab):
        config = Config(database_path=lab.db_path)
        config.mcp.allowed_read_paths = [str(lab.db_path.parent)]
        with (
            patch("labctl.mcp_server._get_manager", return_value=lab.manager),
            patch("labctl.mcp_server._get_config", return_value=config),
            patch("labctl.mcp_server._confirmation_required", return_value=False),
        ):
            from labctl import mcp_server

            yield mcp_server

    @staticmethod
    def _claim_cli(lab):
        from labctl.cli import _cli_session_id

        lab.manager.claim_sbc("board", "me", _cli_session_id(), "cli", 600, "mine")

    @staticmethod
    def _claim_mcp(mcp):
        assert "error" not in json.loads(mcp.claim_sbc(sbc_name="board", reason="r"))

    @staticmethod
    def _events(lab, *actions):
        import sqlite3

        marks = ", ".join("?" * len(actions))
        with closing(sqlite3.connect(lab.db_path)) as db, db:
            rows = db.execute(
                "SELECT action, entity_name, result, details, actor FROM audit_log"
                f" WHERE action IN ({marks}) ORDER BY id",
                actions,
            ).fetchall()
        return [(a, n, r, json.loads(d or "{}"), who) for a, n, r, d, who in rows]

    def _left_off(self, lab, action, offs=1):
        """Off, and nothing after it: no strap, no power; and on record."""
        assert lab.events == ["off"] * offs
        assert lab.driver.write_log == []
        (_, name, result, details, _), *_ = self._events(lab, action)[-1:]
        assert (name, result) == ("board", "error")
        assert details["left_off"] is True
        assert details["left_off_reason"]

    # CLI

    @pytest.mark.parametrize("command", ["power cycle", "enter-recovery"])
    def test_cli(self, lab, lost, command):
        self._claim_cli(lab)
        result = lab.run(*command.split(), "board", "--yes")
        assert result.exit_code == 4, result.output
        assert lost in result.output
        assert "'board' was left powered off (nothing more was switched)" in (
            result.output
        )
        action = command.replace("power cycle", "power_cycle").replace("-", "_")
        self._left_off(lab, action)

    def test_cli_exit_recovery_keeps_the_strap(self, lab, taken):
        result = lab.run("exit-recovery", "board", "--yes")
        assert result.exit_code == 4, result.output
        assert taken in result.output
        self._left_off(lab, "exit_recovery")
        binding = lab.manager.get_binding_by_target(
            lab.manager.get_sbc_by_name("board").id, "recovery_mode"
        )
        assert binding.desired_state is DesiredState.ASSERTED

    def test_cli_ordinary_failure_still_exits_1(self, lab):
        lab.controller.power_on.side_effect = lambda: False
        assert lab.run("power", "cycle", "board", "--yes").exit_code == 1

    def test_cli_claim_kept_goes_on(self, lab, during_delay):
        self._claim_cli(lab)
        during_delay(lambda lab: None)
        result = lab.run("power", "cycle", "board", "--yes")
        assert result.exit_code == 0, result.output
        _strap_closed_before_on(lab)

    def test_cli_overridden_claim_doesnt_stop_it(self, lab):
        lab.manager.claim_sbc("board", *OTHER)
        result = lab.run("power", "cycle", "board", "--yes", "--override-claim")
        assert result.exit_code == 0, result.output
        _strap_closed_before_on(lab)

    def test_cli_a_claim_made_after_an_override_does(self, lab, during_delay):
        lab.manager.claim_sbc("board", *OTHER)

        def newcomer(lab):
            lab.manager.force_release_claim("board", "op", "needed")
            lab.manager.claim_sbc("board", "third", "third-session", "mcp", 600, "r")

        during_delay(newcomer)
        result = lab.run("power", "cycle", "board", "--yes", "--override-claim")
        assert result.exit_code == 4, result.output
        assert "now claimed by 'third'" in result.output

    @pytest.mark.parametrize("command", ["flash", "update"])
    def test_cli_card_reboot(self, lab, card, taken, command):
        args = {
            "flash": ["flash", "board", str(card.image)],
            "update": ["update", "board", "-p", "1", "-d", "x", "--reboot"],
        }[command]
        result = lab.run("sdwire", *args, "--yes")
        assert result.exit_code == 4, result.output
        done = {"flash": "flashed", "update": "files updated"}[command]
        assert f"Error: {done}, but the power cycle of 'board' stopped" in (
            result.output
        )
        assert taken in result.output
        self._left_off(lab, "power_cycle", offs=2)  # before the write, and the cycle's

    @pytest.mark.parametrize("command", ["flash", "update"])
    def test_cli_board_lost_during_the_card_write(self, lab, card, command):
        """Someone else may have it running by the time of the reboot."""
        self._claim_cli(lab)

        def write(*args, **kwargs):
            LOSSES["taken over"][0](lab)
            return {
                "bytes_written": 3,
                "elapsed_seconds": 0.1,
                "copied": [],
                "renamed": [],
                "deleted": ["x"],
            }

        card.flash_image.side_effect = card.update_files.side_effect = write
        args = {
            "flash": ["flash", "board", str(card.image)],
            "update": ["update", "board", "-p", "1", "-d", "x", "--reboot"],
        }[command]
        result = lab.run("sdwire", *args, "--yes")
        assert result.exit_code == 4, result.output
        assert "board was not power cycled because" in result.output
        assert "it was left powered off" in result.output
        self._left_off(lab, "power_cycle")  # the off is the one before the write

    @pytest.mark.parametrize("command", ["flash", "update"])
    def test_cli_claim_lost_during_the_card_commands_power_off(
        self, lab, card, monkeypatch, command
    ):
        """A slow plug takes a while; nobody else has claimed it yet."""
        self._claim_cli(lab)
        real = lab.controller.power_off

        def power_off(*args, **kwargs):
            LOSSES["force-released"][0](lab)
            return real(*args, **kwargs)

        monkeypatch.setattr(lab.controller, "power_off", power_off)
        args = {
            "flash": ["flash", "board", str(card.image)],
            "update": ["update", "board", "-p", "1", "-d", "x", "--reboot"],
        }[command]
        result = lab.run("sdwire", *args, "--yes")
        assert result.exit_code == 4, result.output
        assert "no longer held by this caller" in result.output
        self._left_off(lab, "power_cycle")

    @pytest.mark.parametrize("runs", ["1", "3"])
    @pytest.mark.parametrize("stop", [[], ["--stop-on-failure"]])
    def test_cli_boot_test(self, lab, console, taken, runs, stop):
        """No later run may switch the board on, as one does after a cycle
        that failed with the board off."""
        result = lab.run(
            "boot-test", "board", "-e", "login", "--no-deploy", "-r", runs, *stop
        )
        assert result.exit_code == 4, result.output
        assert f"STOPPED after 1 of {runs} runs" in result.output
        assert taken in result.output
        # Not the end that --stop-on-failure asks for, nor a failed cycle.
        assert "STOPPED at the first failure" not in result.output
        assert "stopped_early" not in result.output
        assert "board may be" not in result.output
        self._left_off(lab, "power_cycle")

    # MCP

    @pytest.mark.parametrize("tool", ["power_cycle", "enter_recovery", "exit_recovery"])
    def test_mcp(self, lab, mcp, lost, tool):
        self._claim_mcp(mcp)
        result = json.loads(getattr(mcp, tool)(sbc_name="board"))
        assert result["error"] == "left_off"
        assert result["sbc_name"] == "board"
        assert result["boards_left_off"] == ["board"]
        assert result["state"] == "off"
        assert lost in result["reason"]
        assert "'board' was left powered off" in result["message"]
        self._left_off(lab, tool)

    def test_mcp_names_the_boards_sharing_the_outlet(self, lab, mcp, taken):
        other = lab.manager.create_sbc(name="mate", project="test")
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 1)
        result = json.loads(mcp.power_cycle(sbc_name="board"))
        assert result["boards_left_off"] == ["board", "mate"]
        rows = self._events(lab, "power_cycle")
        assert {name for _, name, *_ in rows} == {"board", "mate"}
        assert all(details["left_off"] is True for *_, details, _ in rows)

    def test_mcp_claim_on_a_sharing_board_stops_it(self, lab, mcp, during_delay):
        other = lab.manager.create_sbc(name="mate", project="test")
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 1)
        during_delay(lambda lab: lab.manager.claim_sbc("mate", *OTHER))
        result = json.loads(mcp.power_cycle(sbc_name="board"))
        assert result["error"] == "left_off"
        assert "'mate' is now claimed by 'other-agent'" in result["reason"]

    def test_mcp_sdwire_update(self, lab, mcp, card, taken):
        result = mcp.sdwire_update(
            sbc_name="board", partition=1, deletes=["x"], reboot=True
        )
        assert result.startswith("Error: left_off: power cycle of 'board' stopped")
        assert taken in result
        assert "Deleted: x, done." in result
        self._left_off(lab, "power_cycle", offs=2)

    def test_mcp_flash_image(self, lab, mcp, card, taken):
        """It switches on after waiting out the delay since its power-off."""
        result = mcp.flash_image(
            sbc_name="board", image_path=str(card.image), reboot=True
        )
        assert result.startswith("Error: left_off: power-on of 'board' stopped")
        assert taken in result
        assert "Flashed" in result
        self._left_off(lab, "power_on")

    def test_mcp_boot_test(self, lab, mcp, console, taken):
        result = mcp.boot_test(sbc_name="board", expect_pattern="login", runs=3)
        assert result.startswith("Stopped: "), result
        assert "STOPPED after 1 of 3 runs" in result
        assert taken in result
        self._left_off(lab, "power_cycle")
        (test,) = [t for t in mcp._BOOT_TESTS.all() if t.runs_requested == 3][-1:]
        assert test.to_dict()["runs"][0]["left_off"] is True
        assert test.safe.is_set()

    # REST and web

    def test_api(self, lab, client, taken):
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 423
        body = resp.get_json()
        assert body["error"] == "left_off"
        assert body["switched"] is True
        assert body["state"] == "off"
        assert body["boards_left_off"] == ["board"]
        assert body["reason"] == taken
        assert "'board' was left powered off" in body["message"]
        self._left_off(lab, "power_cycle")

    @pytest.mark.parametrize("how", ["lapsed", "force-released"])
    def test_api_own_claim_lost(self, lab, client, during_delay, how):
        lab.manager.claim_sbc("board", "me", "web:anonymous", "web", 600, "mine")
        during_delay(LOSSES[how][0])
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 423
        assert LOSSES[how][1] in resp.get_json()["reason"]

    @pytest.mark.parametrize("url", ["/api/sbcs/board/power", "/sbc/board/power/cycle"])
    def test_web_overridden_claim_doesnt_stop_it(self, lab, client, url):
        lab.manager.claim_sbc("board", *OTHER)
        body = {"action": "cycle", "override_claim": True}
        kwargs = {"json": body} if "api" in url else {"data": {"override_claim": "1"}}
        assert client.post(url, **kwargs).status_code in (200, 302)
        _strap_closed_before_on(lab)

    def test_view(self, lab, client, taken):
        resp = client.post("/sbc/board/power/cycle", follow_redirects=True)
        assert b"was left powered off" in resp.data
        assert b"other-agent" in resp.data
        self._left_off(lab, "power_cycle")

    # Custody

    def test_custody_says_left_off_and_by_whom(self, lab, during_delay):
        """The next holder sees who left the board off, on the board and on
        one sharing its outlet, instead of a power cycle."""
        from labctl.cli import _cli_user

        other = lab.manager.create_sbc(name="mate", project="test")
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 1)
        during_delay(LOSSES["taken over"][0])
        self._claim_cli(lab)
        lab.run("power", "cycle", "board", "--yes")
        for name in ("board", "mate"):
            block = lab.manager.get_custody(name, "someone-else", full=True)
            counts = {
                a["actor"]: a["counts"]
                for a in block["actions_since"]
                if "left_off" in a["counts"]
            }
            assert counts == {f"cli:{_cli_user()}": {"left_off": 1}}, name
            sbc = lab.manager.get_sbc_by_name(name)
            assert lab.manager.observed_state(sbc)["power"]["state"] == "off", name

    def test_the_new_holder_may_have_switched_it_on(self, lab, mcp, during_delay):
        """The stopped cycle is logged last, and must not make a board that
        is running look off."""
        from labctl.actuators.runtime import power_on_with_bindings

        def take_over(lab):
            lab.manager.claim_sbc("board", *OTHER)
            sbc = lab.manager.get_sbc_by_name("board")
            power_on_with_bindings(
                lab.manager, sbc, lab.controller, no_wait=True, reason="mine"
            )

        during_delay(take_over)
        result = json.loads(mcp.power_cycle(sbc_name="board"))
        assert result["error"] == "left_off"
        assert result["state"] == "on"
        assert result["boards_left_off"] == []
        assert "'board' has been switched on by someone else since" in (
            result["message"]
        )
        sbc = lab.manager.get_sbc_by_name("board")
        assert lab.manager.observed_state(sbc)["power"]["state"] == "on"
        block = lab.manager.get_custody("board", "someone-else", full=True)
        assert not [a for a in block["actions_since"] if "left_off" in a["counts"]]

    @pytest.mark.parametrize("then_off", [False, True])
    def test_switched_on_while_the_stopped_cycle_is_being_logged(
        self, lab, mcp, taken, monkeypatch, then_off
    ):
        """The new holder's power-on is logged after the stopped cycle read
        the outlet as off, and before the cycle's own event."""
        from labctl.actuators import runtime

        real = runtime.left_off_error

        def left_off_error(*args):
            error = real(*args)
            sbc = lab.manager.get_sbc_by_name("board")
            runtime.power_on_with_bindings(
                lab.manager, sbc, lab.controller, no_wait=True, reason="mine"
            )
            if then_off:
                runtime.power_off_board(lab.manager, sbc, lab.controller)
            return error

        monkeypatch.setattr(runtime, "left_off_error", left_off_error)
        assert json.loads(mcp.power_cycle(sbc_name="board"))["state"] == "off"
        *_, (action, _, _, details, _) = self._events(
            lab, "power_on", "power_off", "power_cycle"
        )
        assert (action, details["power_state"]) == ("power_cycle", "off")
        sbc = lab.manager.get_sbc_by_name("board")
        state = lab.manager.observed_state(sbc)["power"]["state"]
        assert state == ("off" if then_off else "on")

    @pytest.mark.parametrize("seconds, seen", [(39, False), (41, True)])
    def test_monitor_reading_newer_than_the_power_off_wins(
        self, lab, mcp, during_delay, seconds, seen
    ):
        """Though the stopped cycle's event is logged after the reading; but
        a reading so soon that it may be of a probe from before the off
        doesn't. The result and custody agree."""
        import sqlite3
        from datetime import timedelta

        from labctl.core import timeutil

        def seen_on(lab):
            lab.manager.claim_sbc("board", *OTHER)
            with closing(sqlite3.connect(lab.db_path)) as db, db:
                off_at = db.execute("SELECT off_at FROM outlet_switches").fetchone()[0]
                at = timeutil.from_db(off_at) + timedelta(seconds=seconds)
                db.execute(
                    "UPDATE sbcs SET last_power_state = 'on', last_power_at = ?",
                    (timeutil.to_db(at),),
                )

        during_delay(seen_on)
        result = json.loads(mcp.power_cycle(sbc_name="board"))
        assert result["error"] == "left_off"
        sbc = lab.manager.get_sbc_by_name("board")
        power = lab.manager.observed_state(sbc)["power"]
        expected = ("on", "monitor") if seen else ("off", "action")
        assert (power["state"], power["source"]) == expected
        assert result["state"] == power["state"]

    @pytest.mark.parametrize("tool", ["power_cycle", "enter_recovery", "exit_recovery"])
    @pytest.mark.parametrize("change", ["moved", "removed"])
    def test_plug_changed_during_the_delay(self, lab, mcp, during_delay, tool, change):
        """The old outlet may be another holder's board's by now."""

        def change_plug(lab):
            sbc = lab.manager.get_sbc_by_name("board")
            lab.manager.remove_power_plug(sbc.id)
            if change == "moved":
                lab.manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.9", 1)
            other = lab.manager.create_sbc(name="mate", project="test")
            lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 1)
            lab.manager.claim_sbc("mate", *OTHER)

        during_delay(change_plug)
        result = json.loads(getattr(mcp, tool)(sbc_name="board"))
        assert result["error"] == "left_off"
        assert "power plug of 'board' was changed" in result["reason"]
        self._stays_off(lab)
        (row,) = [r for r in self._events(lab, tool) if r[1] == "board"]
        assert (row[2], row[3]["left_off"]) == ("error", True)

    @pytest.mark.parametrize("surface", ["mcp", "cli", "api", "view"])
    def test_claim_that_cant_be_checked_leaves_it_off(
        self, lab, mcp, client, during_delay, monkeypatch, surface
    ):
        """It may be someone else's by now, so it isn't switched on."""
        import sqlite3

        from labctl.core.manager import ResourceManager

        def fails(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr("labctl.core.claim_keepalive.CONFIRM_RETRY_SECONDS", 0)
        during_delay(
            lambda lab: monkeypatch.setattr(ResourceManager, "check_claim", fails)
        )
        if surface == "mcp":
            assert json.loads(mcp.power_cycle(sbc_name="board"))["error"] == "left_off"
        elif surface == "cli":
            assert lab.run("power", "cycle", "board", "--yes").exit_code == 4
        elif surface == "api":
            result = client.post("/api/sbcs/board/power", json={"action": "cycle"})
            assert result.status_code == 423
        else:
            client.post("/sbc/board/power/cycle")
        self._left_off(lab, "power_cycle")

    @pytest.fixture
    def db_down(self, during_delay, monkeypatch):
        """The whole database is unreadable from the cycle's delay on."""
        import sqlite3

        from labctl.core.database import Database

        def fails(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        def lose(lab):
            for name in ("execute", "execute_one", "execute_insert", "execute_modify"):
                monkeypatch.setattr(Database, name, fails)

        monkeypatch.setattr("labctl.core.claim_keepalive.CONFIRM_RETRY_SECONDS", 0)
        during_delay(lose)

    def _stays_off(self, lab, offs=1):
        assert lab.events == ["off"] * offs
        assert lab.driver.write_log == []

    @pytest.mark.parametrize("tool", ["power_cycle", "enter_recovery", "exit_recovery"])
    def test_mcp_database_down(self, lab, mcp, db_down, tool):
        result = json.loads(getattr(mcp, tool)(sbc_name="board"))
        assert (result["error"], result["state"]) == ("left_off", "off")
        assert result["boards_left_off"] == ["board"]
        assert "couldn't be checked" in result["reason"]
        self._stays_off(lab)

    def test_mcp_flash_image_database_down(self, lab, mcp, card, db_down):
        result = mcp.flash_image(
            sbc_name="board", image_path=str(card.image), reboot=True
        )
        assert result.startswith("Error: left_off: "), result
        self._stays_off(lab)

    def test_mcp_sdwire_update_database_down(self, lab, mcp, card, db_down):
        result = mcp.sdwire_update(
            sbc_name="board", partition=1, deletes=["x"], reboot=True
        )
        assert result.startswith("Error: left_off: "), result
        self._stays_off(lab, 2)

    @pytest.mark.parametrize(
        "command", ["power cycle", "enter-recovery", "exit-recovery"]
    )
    def test_cli_database_down(self, lab, db_down, command):
        result = lab.run(*command.split(), "board", "--yes")
        assert result.exit_code == 4, result.output
        assert "'board' was left powered off" in result.output
        self._stays_off(lab)

    def test_cli_boot_test_database_down(self, lab, console, db_down):
        """No later run switches it on."""
        result = lab.run("boot-test", "board", "-e", "login", "--no-deploy", "-r", "3")
        assert result.exit_code == 4, result.output
        self._stays_off(lab)

    def test_mcp_boot_test_database_down(self, lab, mcp, console, db_down):
        result = mcp.boot_test(sbc_name="board", expect_pattern="login", runs=3)
        assert result.startswith("Stopped: "), result
        assert "STOPPED after 1 of 3 runs" in result
        self._stays_off(lab)
        (test,) = [t for t in mcp._BOOT_TESTS.all() if t.runs_requested == 3][-1:]
        assert test.to_dict()["runs"][0]["left_off"] is True

    def test_api_database_down(self, lab, client, db_down):
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 423
        assert resp.get_json()["error"] == "left_off"
        self._stays_off(lab)

    def test_view_database_down(self, lab, client, db_down):
        client.post("/sbc/board/power/cycle")
        with client.session_transaction() as session:
            flashed = dict(session["_flashes"])
        assert "'board' was left powered off" in flashed["error"]
        self._stays_off(lab)

    def test_view_message_outlasts_a_page_that_cant_be_shown(
        self, lab, client, db_down, monkeypatch
    ):
        """The page after the cycle needs the database too: the message
        waits for the first page that can be shown."""
        client.application.config["PROPAGATE_EXCEPTIONS"] = False
        with monkeypatch.context():
            resp = client.post("/sbc/board/power/cycle", follow_redirects=True)
            assert resp.status_code == 500
        monkeypatch.undo()
        with patch("labctl.power.base.PowerController.from_plug"):
            resp = client.get("/sbc/board")
        assert b"was left powered off" in resp.data

    @pytest.mark.parametrize("switched_on", [False, True])
    @pytest.mark.parametrize("surface", ["cli", "mcp"])
    def test_boot_test_board_lost_during_the_deploy(
        self, lab, mcp, console, card, surface, switched_on
    ):
        """No run follows: the board stays as it is, on record."""
        from labctl.actuators.runtime import power_on_with_bindings

        done = card.update_files.return_value

        def lose(*args, **kwargs):
            lab.manager.claim_sbc("board", *OTHER)
            if switched_on:
                sbc = lab.manager.get_sbc_by_name("board")
                power_on_with_bindings(
                    lab.manager, sbc, lab.controller, no_wait=True, reason="mine"
                )
            return done

        card.update_files.side_effect = lose
        if surface == "cli":
            result = lab.run(
                "boot-test", "board", "-e", "login", "-r", "2",
                "--image", str(card.image), "--dest", "kernel.img",
            )  # fmt: skip
            assert result.exit_code == 4, result.output
            text = result.output
        else:
            text = mcp.boot_test(
                sbc_name="board",
                expect_pattern="login",
                runs=2,
                image=str(card.image),
                dest="kernel.img",
            )
            assert text.startswith("Stopped: "), text
        assert "STOPPED before the first run" in text
        assert ("is left off" in text) is (not switched_on)
        assert ("has been switched on by someone else" in text) is switched_on
        assert len(lab.events) == 1 + switched_on
        *_, (_, _, outcome, details, _) = self._events(lab, "power_cycle")
        assert (outcome, details["left_off"]) == ("error", not switched_on)

    @pytest.mark.parametrize("surface", ["cli", "mcp"])
    def test_boot_test_claim_unreadable_after_the_deploy(
        self, lab, mcp, console, card, monkeypatch, surface
    ):
        """Not even the first run's power-off: the board may be someone
        else's, and running."""
        import sqlite3

        from labctl.core.manager import ResourceManager

        def fails(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        done = card.update_files.return_value

        def lose(*args, **kwargs):
            monkeypatch.setattr(ResourceManager, "check_claim", fails)
            return done

        monkeypatch.setattr("labctl.core.claim_keepalive.CONFIRM_RETRY_SECONDS", 0)
        card.update_files.side_effect = lose
        if surface == "cli":
            result = lab.run(
                "boot-test", "board", "-e", "login", "-r", "2",
                "--image", str(card.image), "--dest", "kernel.img",
            )  # fmt: skip
            assert result.exit_code == 4, result.output
        else:
            mcp.boot_test(
                sbc_name="board",
                expect_pattern="login",
                runs=2,
                image=str(card.image),
                dest="kernel.img",
            )
            (test,) = [t for t in mcp._BOOT_TESTS.all() if t.runs_requested == 2][-1:]
            assert test.to_dict()["runs"] == []
            assert test.to_dict()["left_off"] is True
        assert lab.events == ["off"]  # the deploy's

    @pytest.mark.parametrize("tool", ["power_cycle", "flash_image"])
    @pytest.mark.parametrize("seconds, state", [(30, "off"), (60, "on")])
    def test_monitor_saw_it_on_during_the_delay(
        self, lab, mcp, card, during_delay, tool, seconds, state
    ):
        """A reading just after the off may be of a probe from before it."""
        from datetime import timedelta

        from labctl.core import timeutil

        def seen_on(lab):
            lab.manager.claim_sbc("board", *OTHER)
            at = timeutil.to_db(timeutil.now() + timedelta(seconds=seconds))
            lab.manager.db.execute_modify(
                "UPDATE sbcs SET last_power_state = 'on', last_power_at = ?", (at,)
            )

        during_delay(seen_on)
        args = {}
        if tool == "flash_image":
            args = {"image_path": str(card.image), "reboot": True}
        result = getattr(mcp, tool)(sbc_name="board", **args)
        assert "left_off" in result
        assert ("was left powered off" in result) is (state == "off")
        action = "power_on" if tool == "flash_image" else "power_cycle"
        *_, (_, _, _, details, _) = self._events(lab, action)
        assert details["power_state"] == state

    def test_switched_on_while_the_card_commands_power_off_is_recorded(
        self, lab, card, monkeypatch
    ):
        """The new holder's power-on comes before the guard returns."""
        from labctl.actuators import runtime

        real = runtime.power_off_board

        def power_off_board(manager, sbc, controller, **kwargs):
            result = real(manager, sbc, controller, **kwargs)
            manager.claim_sbc("board", *OTHER)
            runtime.power_on_with_bindings(
                manager, sbc, controller, no_wait=True, reason="mine"
            )
            return result

        monkeypatch.setattr(runtime, "power_off_board", power_off_board)
        result = lab.run("sdwire", "flash", "board", str(card.image), "--yes")
        assert result.exit_code == 4, result.output
        assert "someone else has switched it on since" in result.output
        sbc = lab.manager.get_sbc_by_name("board")
        assert lab.manager.observed_state(sbc)["power"]["state"] == "on"

    @pytest.mark.parametrize("command", ["flash", "update"])
    def test_switched_on_right_after_the_card_commands_power_off(
        self, lab, card, monkeypatch, command
    ):
        """In the second the command waits after it."""
        from labctl.actuators.runtime import power_on_with_bindings

        pending = [1]

        def sleep(seconds):
            if pending and lab.events == ["off"]:
                pending.pop()
                lab.manager.claim_sbc("board", *OTHER)
                sbc = lab.manager.get_sbc_by_name("board")
                power_on_with_bindings(
                    lab.manager, sbc, lab.controller, no_wait=True, reason="mine"
                )

        monkeypatch.setattr("time.sleep", sleep)
        args = {
            "flash": ["flash", "board", str(card.image)],
            "update": ["update", "board", "-p", "1", "-d", "x", "--reboot"],
        }[command]
        result = lab.run("sdwire", *args, "--yes")
        assert result.exit_code == 4, result.output
        assert "someone else has switched it on since" in result.output
        *_, (_, _, _, details, _) = self._events(lab, "power_cycle")
        assert details["left_off"] is False

    @pytest.mark.parametrize("unreadable", ["everything", "claims"])
    @pytest.mark.parametrize("surface", ["cli", "mcp", "api"])
    def test_power_on_with_the_database_down_after_its_wait(
        self, lab, mcp, client, monkeypatch, surface, unreadable
    ):
        """Refused as before, nothing switched: not a raw database error."""
        import sqlite3

        from labctl.actuators.runtime import power_off_board
        from labctl.core.database import Database
        from labctl.core.manager import ResourceManager

        def fails(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        def sleep(seconds):
            if seconds < DELAY - 5:
                return
            if unreadable == "claims":
                monkeypatch.setattr(ResourceManager, "check_claim", fails)
                return
            for name in ("execute", "execute_one", "execute_insert", "execute_modify"):
                monkeypatch.setattr(Database, name, fails)

        sbc = lab.manager.get_sbc_by_name("board")
        power_off_board(lab.manager, sbc, lab.controller)
        monkeypatch.setattr("time.sleep", sleep)
        if surface == "cli":
            result = lab.run("power", "on", "board")
            assert result.exit_code == 1
            text = result.output
            assert not isinstance(result.exception, sqlite3.Error)
        elif surface == "mcp":
            text = mcp.power_on(sbc_name="board")
        else:
            resp = client.post("/api/sbcs/board/power", json={"action": "on"})
            assert (resp.status_code, resp.get_json()["switched"]) == (409, False)
            text = resp.get_json()["error"]
        assert "database is locked" in text
        assert lab.events == ["off"]

    def test_observed_state_reads_the_switches_once(self, lab, mcp, taken, monkeypatch):
        """A power-on between two reads would pair "on" with an old time."""
        from labctl.core.manager import ResourceManager

        mcp.power_cycle(sbc_name="board")
        reads = []
        real = ResourceManager._last_outlet_switches

        def read(self, plug):
            result = real(self, plug)
            reads.append(1)
            self.record_outlet_switch(plug, "on")
            return result

        monkeypatch.setattr(ResourceManager, "_last_outlet_switches", read)
        sbc = lab.manager.get_sbc_by_name("board")
        power = lab.manager.observed_state(sbc)["power"]
        assert (power["state"], len(reads)) == ("off", 1)
        assert power["at"]

    @pytest.mark.parametrize(
        "switched_on", [False, True, "seen by the monitor", "seen, then off"]
    )
    @pytest.mark.parametrize("tool", ["flash_image", "sdwire_update"])
    def test_mcp_board_lost_during_the_card_write(
        self, lab, mcp, card, tool, switched_on
    ):
        """The reboot is left out, on record, and the result says how the
        board is now."""
        from datetime import timedelta

        from labctl.actuators.runtime import power_on_with_bindings
        from labctl.core import timeutil

        self._claim_mcp(mcp)
        write = card.flash_image if tool == "flash_image" else card.update_files
        done = write.return_value

        def lose(*args, **kwargs):
            LOSSES["taken over"][0](lab)
            if str(switched_on).startswith("seen"):  # not through labctl
                at = timeutil.to_db(timeutil.now() + timedelta(seconds=60))
                lab.manager.db.execute_modify(
                    "UPDATE sbcs SET last_power_state = 'on', last_power_at = ?", (at,)
                )
                if switched_on == "seen, then off":  # by the new holder
                    plug = lab.manager.get_sbc_by_name("board").power_plug
                    later = timeutil.now() + timedelta(seconds=61)
                    lab.manager.record_outlet_switch(plug, "off", at=later)
            elif switched_on:
                sbc = lab.manager.get_sbc_by_name("board")
                power_on_with_bindings(
                    lab.manager, sbc, lab.controller, no_wait=True, reason="mine"
                )
            return done

        write.side_effect = lose
        now_on = switched_on in (True, "seen by the monitor")
        if tool == "flash_image":
            args, action = {"image_path": str(card.image)}, "power_on"
        else:
            args, action = {"partition": 1, "deletes": ["x"]}, "power_cycle"
        result = getattr(mcp, tool)(sbc_name="board", reboot=True, **args)
        assert result.startswith("Error: left_off: Not " if now_on else "Error: left_")
        *_, (_, _, outcome, details, _) = self._events(lab, action)
        assert (outcome, details["left_off"]) == ("error", not now_on)
        assert ("is left off" in result) is (not now_on)
        assert ("someone else has switched board on" in result) is now_on
        assert lab.events[0] == "off"  # and nothing but the holder's power-on
        assert len(lab.events) == 1 + (switched_on is True)
        sbc = lab.manager.get_sbc_by_name("board")
        state = lab.manager.observed_state(sbc)["power"]["state"]
        assert state == ("on" if now_on else "off")

    @pytest.mark.parametrize("earlier_on", [False, True])
    def test_power_off_that_couldnt_be_recorded_is_still_off(
        self, lab, mcp, taken, monkeypatch, earlier_on
    ):
        """No record of the off isn't a power-on by someone else."""
        from labctl.core.manager import ResourceManager

        sbc = lab.manager.get_sbc_by_name("board")
        if earlier_on:
            lab.manager.record_outlet_switch(sbc.power_plug, "on")

        def fails(*args, **kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(ResourceManager, "record_outlet_switch", fails)
        result = json.loads(mcp.power_cycle(sbc_name="board"))
        assert (result["error"], result["state"]) == ("left_off", "off")
        assert result["boards_left_off"] == ["board"]
        assert lab.manager.observed_state(sbc)["power"]["state"] == "off"

    def test_mcp_flash_image_new_holder_switches_it_off_again(
        self, lab, mcp, card, during_delay
    ):
        """The wait ends in a refusal of its own; the lost claim is why."""
        from labctl.actuators.runtime import power_off_board

        other = lab.manager.create_sbc(name="mate", project="test")
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 1)

        def take_over(lab):
            lab.manager.claim_sbc("board", *OTHER)
            sbc = lab.manager.get_sbc_by_name("board")
            power_off_board(lab.manager, sbc, lab.controller)

        during_delay(take_over)
        result = mcp.flash_image(
            sbc_name="board", image_path=str(card.image), reboot=True
        )
        assert result.startswith("Error: left_off: "), result
        assert "'board' is now claimed by 'other-agent'" in result
        rows = self._events(lab, "power_on")
        assert {name for _, name, *_ in rows} == {"board", "mate"}
        assert all(details["left_off"] is True for *_, details, _ in rows)

    def test_mcp_flash_image_is_recorded_on_the_sharing_board(
        self, lab, mcp, card, taken
    ):
        other = lab.manager.create_sbc(name="mate", project="test")
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 1)
        result = mcp.flash_image(
            sbc_name="board", image_path=str(card.image), reboot=True
        )
        assert result.startswith("Error: left_off: "), result
        rows = self._events(lab, "power_on")
        assert {name for _, name, *_ in rows} == {"board", "mate"}
        assert all(details["left_off"] is True for *_, details, _ in rows)

    @pytest.mark.parametrize("url", ["/api/sbcs/board/power", "/sbc/board/power/cycle"])
    def test_web_override_covers_only_the_claim_it_was_for(
        self, lab, client, monkeypatch, url
    ):
        """One that replaces it while the override is being checked is new."""
        from labctl.core.manager import ResourceManager

        lab.manager.claim_sbc("board", *OTHER)
        real = ResourceManager.check_claim
        replaced = []

        def check_claim(self, name, actor, **kwargs):
            result = real(self, name, actor, **kwargs)
            if kwargs.get("override") and not replaced:
                replaced.append(True)
                self.force_release_claim("board", "op", "needed")
                self.claim_sbc("board", "third", "third-session", "mcp", 600, "r")
            return result

        monkeypatch.setattr(ResourceManager, "check_claim", check_claim)
        body = {"action": "cycle", "override_claim": True}
        kwargs = {"json": body} if "api" in url else {"data": {"override_claim": "1"}}
        client.post(url, **kwargs)
        assert replaced
        assert lab.events == ["off"]


class TestCycledByAnotherProcess:
    """#38: a cycle of the outlet by another labctl process refuses this
    one's, as each surface refuses; nothing is switched."""

    MESSAGE = (
        "a power cycle of 'board''s power outlet is already in progress; "
        "nothing was switched"
    )

    @pytest.fixture(autouse=True)
    def other(self, lab):
        with outlet_lock(OUTLET):
            yield
        lab.controller.power_off.assert_not_called()
        lab.controller.power_on.assert_not_called()

    @pytest.mark.parametrize(
        "command", [("power", "cycle"), ("enter-recovery",), ("exit-recovery",)]
    )
    def test_cli(self, lab, command):
        result = lab.run(*command, "board", "-y")
        assert result.exit_code == 1
        assert f"Error: {self.MESSAGE}" in result.output

    def test_mcp(self, lab):
        from labctl import mcp_server

        with (
            patch("labctl.mcp_server._get_manager", return_value=lab.manager),
            patch("labctl.mcp_server._confirmation_required", return_value=False),
        ):
            assert mcp_server.power_cycle("board") == f"Error: {self.MESSAGE}"
            for tool in (mcp_server.enter_recovery, mcp_server.exit_recovery):
                assert tool("board") == (
                    f"Error: {tool.__name__} failed: {self.MESSAGE}"
                )

    def test_api(self, lab, client):
        from labctl.web import api

        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 429
        assert resp.get_json() == {"error": self.MESSAGE}
        assert OUTLET not in api._power_cycle_times  # it may retry at once

    def test_view(self, lab, client):
        resp = client.post("/sbc/board/power/cycle", follow_redirects=True)
        assert "already in progress" in resp.get_data(as_text=True)


class TestClaimRenewalCannotStart:
    """The thread that renews the caller's claim can't be started: the
    usual error on each surface, nothing switched."""

    @pytest.fixture(autouse=True)
    def no_thread(self, lab):
        with patch(
            "labctl.core.claim_keepalive.ClaimKeepalive.start",
            side_effect=RuntimeError("can't start new thread"),
        ):
            yield
        lab.controller.power_off.assert_not_called()
        lab.controller.power_on.assert_not_called()

    @pytest.mark.parametrize(
        "command",
        [("power", "on"), ("power", "cycle"), ("enter-recovery",), ("exit-recovery",)],
    )
    def test_cli(self, lab, command):
        yes = () if "on" in command else ("-y",)
        result = lab.run(*command, "board", *yes)
        assert result.exit_code == 1
        assert "Error: can't start new thread" in result.output

    @pytest.mark.parametrize(
        "tool,prefix",
        [
            ("power_on", "Error: "),
            ("power_cycle", "Error: "),
            ("enter_recovery", "Error: enter_recovery failed: "),
            ("exit_recovery", "Error: exit_recovery failed: "),
        ],
    )
    def test_mcp(self, lab, tool, prefix):
        from labctl import mcp_server

        with (
            patch("labctl.mcp_server._get_manager", return_value=lab.manager),
            patch("labctl.mcp_server._confirmation_required", return_value=False),
        ):
            result = getattr(mcp_server, tool)("board")
        assert result == f"{prefix}can't start new thread"

    def test_api(self, lab, client):
        resp = client.post("/api/sbcs/board/power", json={"action": "cycle"})
        assert resp.status_code == 500
        assert resp.get_json() == {"error": "can't start new thread"}
