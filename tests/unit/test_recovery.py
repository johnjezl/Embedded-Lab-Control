"""USB recovery status (#72, D038): sysfs read from a fake tree."""

import errno
import inspect
import json
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from labctl import recovery
from labctl.core import timeutil
from labctl.core.manager import get_manager
from labctl.core.models import (
    SBC,
    ChannelState,
    DesiredState,
    DriverName,
    PlugType,
    SamplePhase,
    ShapeMode,
)
from labctl.power.base import PowerState

APX = {"idVendor": "0955", "idProduct": "7523", "product": "APX"}
RELAY = {"idVendor": "1a86", "idProduct": "7523", "product": "USB Serial"}
L4T = {"idVendor": "0955", "idProduct": "7020", "product": "Linux for Tegra"}


class FakeUsb:
    """/sys/bus/usb/devices as the kernel lays it out: one bus, 10 ports."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir()
        self.add("usb1", idVendor="1d6b", idProduct="0002", maxchild="10")
        (root / "1-0:1.0").mkdir()

    def add(self, name, **attributes) -> Path:
        device = self.root / name
        device.mkdir()
        attributes.setdefault("maxchild", "0")
        for key, value in attributes.items():
            (device / key).write_text(f"{value}\n")
        return device

    def remove(self, name) -> None:
        for f in (self.root / name).iterdir():
            f.rmdir() if f.is_dir() else f.unlink()
        (self.root / name).rmdir()

    def make_unreadable(self, name, attribute) -> None:
        """Reading it fails for root too, unlike mode 000."""
        file = self.root / name / attribute
        file.unlink()
        file.mkdir()


@pytest.fixture
def usb(tmp_path, monkeypatch):
    fake = FakeUsb(tmp_path / "devices")
    monkeypatch.setattr(recovery, "SYSFS_USB_DEVICES", fake.root)
    return fake


class FakePlug:
    state = PowerState.ON

    def __init__(self):
        self.calls = []

    def get_state(self):
        if isinstance(self.state, Exception):
            raise self.state
        return self.state

    def power_off(self):
        self.calls.append("off")
        return True

    def power_on(self):
        self.calls.append("on")
        return True


@pytest.fixture
def plug(monkeypatch):
    fake = FakePlug()
    monkeypatch.setattr(
        "labctl.power.base.PowerController.from_plug", lambda *a, **kw: fake
    )
    return fake


@pytest.fixture
def lab(tmp_path, plug):
    """jetson (port 1-5, a plug, a recovery strap) and other (nothing)."""
    manager = get_manager(tmp_path / "labctl.db")
    jetson = manager.create_sbc(name="jetson")
    manager.create_sbc(name="other")
    manager.assign_power_plug(jetson.id, PlugType.TASMOTA, "10.0.0.1")
    relay = manager.create_actuator("relay", DriverName.LCUS1_SERIAL)
    manager.add_actuator_channel(relay.id, 1, default_state=ChannelState.OPEN)
    manager.create_binding(
        jetson.id,
        "recovery_mode",
        manager.get_actuator_channel(relay.id, 1).id,
        shape_mode=ShapeMode.LATCH,
        shape_active=ChannelState.CLOSED,
        sample_phase=SamplePhase.PRE_POWER,
    )
    manager.update_sbc(jetson.id, recovery_usb_path="1-5")
    return manager


def _strap(manager, *, relay=None, desired=None, at=None) -> None:
    binding = manager.get_binding_by_target(
        manager.get_sbc_by_name("jetson").id, "recovery_mode"
    )
    if desired is not None:
        manager.update_binding_desired_state(binding.id, desired)
    if relay is not None:
        manager.db.execute_modify(
            "UPDATE actuator_channels SET last_state = ?, last_changed_at = ?"
            " WHERE id = ?",
            (
                relay,
                timeutil.to_db_s(at or timeutil.now()),
                binding.actuator_channel_id,
            ),
        )


def _status(manager, name="jetson") -> dict:
    return recovery.recovery_status(manager, manager.get_sbc_by_name(name))


def _codes(status) -> list[str]:
    return [w["code"] for w in status["warnings"]]


# ---------------------------------------------------------------------------
# The configured port and filter
# ---------------------------------------------------------------------------


class TestValidation:
    @pytest.mark.parametrize("path", ["1-5", "1-2.3", "3-10.1.3", "12-14.4.4.4"])
    def test_usb_paths(self, path):
        assert recovery.validate_usb_path(path) == path

    @pytest.mark.parametrize(
        "bad",
        [
            "/sys/bus/usb/devices/1-5",
            "/dev/bus/usb/001/045",
            "sdwire-1423623050716",
            "1423623050716",
            "0955:7523",
            "1-5:1.0",
            "usb1",
            "1-0",
            "1-5.",
            "1-5\n",
            " 1-5",
            "1.5",
            "١-٥",
            5,
        ],
    )
    def test_other_text_is_refused_showing_the_form(self, bad):
        with pytest.raises(ValueError, match=r"'1-5' .*'1-2\.3'"):
            recovery.validate_usb_path(bad)

    def test_vid_pid(self):
        assert recovery.validate_vid_pid("0955:7E19") == "0955:7e19"
        assert recovery.validate_vid_pid("0955:*") == "0955:*"
        assert recovery.validate_vid_pid("2207:350b") == "2207:350b"

    @pytest.mark.parametrize("bad", ["7523", "*:7523", "0955", "0x0955:0x7523", "a:b"])
    def test_bad_vid_pid(self, bad):
        with pytest.raises(ValueError, match="VID:PID"):
            recovery.validate_vid_pid(bad)

    def test_any_pid_is_for_nvidia_only(self):
        with pytest.raises(ValueError, match="only NVIDIA"):
            recovery.validate_vid_pid("2207:*")


class TestUpdateSbc:
    def test_set_shown_and_cleared(self, lab):
        board = lab.get_sbc_by_name("jetson")
        updated = lab.update_sbc(board.id, recovery_usb_vid_pid="0955:7E19")
        assert updated.recovery_usb_path == "1-5"  # left alone
        assert updated.to_dict()["recovery_usb_path"] == "1-5"
        assert updated.to_dict(include_ids=True)["recovery_usb_vid_pid"] == "0955:7e19"
        cleared = lab.update_sbc(
            board.id, recovery_usb_path="", recovery_usb_vid_pid=""
        )
        assert cleared.recovery_usb_path is None
        assert cleared.recovery_usb_vid_pid is None

    @pytest.mark.parametrize(
        "bad",
        [
            {"recovery_usb_path": "usb1"},
            {"recovery_usb_path": False},
            {"recovery_usb_vid_pid": "x"},
            {"recovery_usb_vid_pid": 0},
        ],
    )
    def test_a_bad_value_changes_nothing(self, lab, bad):
        board = lab.get_sbc_by_name("jetson")
        with pytest.raises(ValueError):
            lab.update_sbc(board.id, description="new", **bad)
        after = lab.get_sbc_by_name("jetson")
        assert (after.description, after.recovery_usb_path) == (None, "1-5")

    def test_another_boards_port_is_refused(self, lab):
        other = lab.get_sbc_by_name("other")
        with pytest.raises(ValueError, match="USB port 1-5 is jetson's"):
            lab.update_sbc(other.id, recovery_usb_path="1-5")

    def test_setting_ones_own_port_again(self, lab):
        board = lab.get_sbc_by_name("jetson")
        assert lab.update_sbc(board.id, recovery_usb_path="1-5")

    def test_a_port_taken_since_the_check_is_named(self, lab, monkeypatch):
        """The unique index catches what the check before it missed."""
        real = lab._check_recovery_port_free
        calls = []

        def late(*args):
            calls.append(args)
            if len(calls) > 1:
                real(*args)

        monkeypatch.setattr(lab, "_check_recovery_port_free", late)
        other = lab.get_sbc_by_name("other")
        with pytest.raises(ValueError, match="jetson's"):
            lab.update_sbc(other.id, recovery_usb_path="1-5")

    def test_a_row_from_before_v20(self, lab):
        row = lab.db.execute_one(
            "SELECT id, name, project, description, ssh_user, status,"
            " created_at, updated_at FROM sbcs"
        )
        assert SBC.from_row(row).recovery_usb_path is None


# ---------------------------------------------------------------------------
# Reading sysfs
# ---------------------------------------------------------------------------


class TestScanUsb:
    def test_devices_by_port_without_interfaces(self, usb):
        usb.add("1-5", **APX)
        usb.add("1-5:1.0")
        usb.add("1-2", idVendor="05e3", idProduct="0610", maxchild="4")
        usb.add("1-2.3", **RELAY)
        found = recovery.scan_usb(usb.root)
        assert set(found) == {"usb1", "1-5", "1-2", "1-2.3"}
        assert found["1-5"].to_dict() == {
            "usb_path": "1-5",
            "vid": "0955",
            "pid": "7523",
            "product": "APX",
        }
        assert found["1-2"].ports == 4

    def test_sysfs_entries_are_symlinks(self, usb, tmp_path):
        real = FakeUsb(tmp_path / "real").add("1-5", **APX)
        (usb.root / "1-5").symlink_to(real)
        assert recovery.scan_usb(usb.root)["1-5"].product == "APX"

    @pytest.mark.parametrize("attribute", ["idVendor", "idProduct", "product"])
    def test_an_unreadable_attribute(self, usb, attribute):
        usb.add("1-5", **APX)
        usb.make_unreadable("1-5", attribute)
        device = recovery.scan_usb(usb.root)["1-5"]
        assert [device.vid, device.pid, device.product].count(None) == 1

    @pytest.mark.parametrize("after", ["idVendor", "product"])
    def test_a_device_that_goes_mid_scan(self, usb, monkeypatch, after):
        usb.add("1-5", **APX)
        usb.add("1-6", **RELAY)
        read = recovery._attribute

        def unplug_after(entry, name):
            value = read(entry, name)
            if entry.name == "1-5" and name == after:
                usb.remove("1-5")
            return value

        monkeypatch.setattr(recovery, "_attribute", unplug_after)
        assert set(recovery.scan_usb(usb.root)) == {"usb1", "1-6"}

    @staticmethod
    def _replace_mid_read(usb, monkeypatch, *devices):
        """Each device takes the place of the one in 1-5 after its VID."""
        read, left = recovery._attribute, list(devices)

        def attribute(entry, name):
            value = read(entry, name)
            if entry.name == "1-5" and name == "idVendor" and left:
                # Kept aside, so its inode isn't used again (sysfs doesn't).
                (usb.root / "1-5").rename(usb.root / f"gone{len(left)}")
                usb.add("1-5", **left.pop(0))
            return value

        monkeypatch.setattr(recovery, "_attribute", attribute)

    def test_a_device_replaced_mid_scan(self, usb, monkeypatch):
        """One device's VID with the next one's PID is neither."""
        usb.add("1-5", **L4T)
        self._replace_mid_read(usb, monkeypatch, RELAY)
        assert recovery.scan_usb(usb.root)["1-5"].vid_pid == "1a86:7523"

    def test_the_board_enters_recovery_mid_scan(self, lab, usb, monkeypatch):
        usb.add("1-5", **L4T)
        self._replace_mid_read(usb, monkeypatch, APX)
        assert _status(lab)["in_recovery"] is True

    def test_a_device_that_keeps_being_replaced(self, lab, usb, monkeypatch):
        """Something is there: not an empty port."""
        usb.add("1-5", **L4T)
        self._replace_mid_read(usb, monkeypatch, RELAY, APX, L4T)
        status = _status(lab)
        assert (status["in_recovery"], status["state"]) == (None, "device_unreadable")

    def test_a_swap_that_cannot_be_ruled_out(self, lab, usb, monkeypatch):
        """The attributes read, the directory doesn't: the VID of one device
        with the PID of the next isn't the board in recovery."""
        lab.update_sbc(
            lab.get_sbc_by_name("jetson").id, recovery_usb_vid_pid="0955:7523"
        )
        usb.add("1-5", **L4T)
        self._replace_mid_read(usb, monkeypatch, RELAY)
        stat = Path.stat

        def failing(path, **kwargs):
            if path.name == "1-5":
                raise OSError(errno.EIO, "Input/output error")
            return stat(path, **kwargs)

        monkeypatch.setattr(Path, "stat", failing)
        status = _status(lab)
        assert (status["in_recovery"], status["state"]) == (None, "device_unreadable")
        assert recovery.scan_usb(usb.root)["1-5"] == recovery.UsbDevice("1-5")

    def test_no_sysfs(self, tmp_path):
        with pytest.raises(OSError):
            recovery.scan_usb(tmp_path / "missing")

    def test_ports_that_exist(self, usb):
        usb.add("1-2", idVendor="05e3", idProduct="0610", maxchild="4")
        usb.add("1-3", idVendor="05e3", idProduct="0610")
        usb.make_unreadable("1-3", "maxchild")
        found = recovery.scan_usb(usb.root)
        for path, there in {
            "1-5": True,
            "1-10": True,
            "1-11": False,
            "2-1": False,
            "1-2.4": True,
            "1-2.5": False,
            "1-4.1": False,
            "1-3.7": True,  # an unreadable count proves nothing
        }.items():
            assert recovery.port_exists(path, found) is there, path


# ---------------------------------------------------------------------------
# recovery_status
# ---------------------------------------------------------------------------


class TestRecoveryStatus:
    def test_in_recovery(self, lab, usb):
        usb.add("1-5", **APX)
        _strap(lab, relay="closed")
        status = _status(lab)
        assert status == {
            "sbc_name": "jetson",
            "in_recovery": True,
            "state": "in_recovery",
            "message": "in recovery: 0955:7523 (APX) at 1-5",
            "usb_path": "1-5",
            "vid_pid_filter": "0955:*",
            "vid": "0955",
            "pid": "7523",
            "product": "APX",
            "strap": "asserted",
            "strap_relay": "closed",
            "power": "on",
            "warnings": [],
            "unregistered_devices": [],
        }

    def test_booted_normally(self, lab, usb):
        """After exit_recovery the port is empty: a plain no."""
        _strap(lab, relay="open")
        status = _status(lab)
        assert (status["in_recovery"], status["state"]) == (False, "no_device")
        assert status["strap"] == "released" and status["warnings"] == []

    def test_booted_l4t_gadget_is_not_recovery(self, lab, usb):
        """L4T's USB gadget has NVIDIA's VID on the same port."""
        usb.add("1-5", **L4T)
        status = _status(lab)
        assert (status["in_recovery"], status["state"]) == (False, "not_apx")
        assert status["pid"] == "7020"

    def test_a_relay_with_the_same_pid(self, lab, usb):
        usb.add("1-5", **RELAY)
        lab.update_sbc(
            lab.get_sbc_by_name("jetson").id, recovery_usb_vid_pid="0955:7523"
        )
        status = _status(lab)
        assert (status["in_recovery"], status["state"]) == (False, "other_device")
        assert "1a86:7523" in status["message"]
        assert status["unregistered_devices"] == []

    def test_a_hub_path(self, lab, usb):
        lab.update_sbc(lab.get_sbc_by_name("jetson").id, recovery_usb_path="1-2.3")
        assert _status(lab)["state"] == "path_not_present"  # no hub
        usb.add("1-2", idVendor="05e3", idProduct="0610", maxchild="4")
        assert _status(lab)["state"] == "no_device"
        usb.add("1-2.3", **APX)
        assert _status(lab)["in_recovery"] is True

    def test_not_configured(self, lab, usb):
        status = _status(lab, "other")
        assert (status["in_recovery"], status["state"]) == (None, "not_configured")
        assert status["message"].startswith("unknown")
        assert (status["strap"], status["power"]) == (None, None)
        assert status["warnings"] == []

    def test_a_port_the_host_does_not_have(self, lab, usb):
        lab.update_sbc(lab.get_sbc_by_name("jetson").id, recovery_usb_path="7-1")
        status = _status(lab)
        assert (status["in_recovery"], status["state"]) == (None, "path_not_present")
        assert "no cable / path not present" in status["message"]
        assert "not in recovery" not in status["message"]

    def test_strap_asserted_but_no_device(self, lab, usb, plug):
        _strap(lab, relay="closed")
        assert _codes(_status(lab)) == ["strap_asserted_no_apx"]
        usb.add("1-5", **L4T)
        assert _codes(_status(lab)) == ["strap_asserted_no_apx"]
        plug.state = PowerState.OFF
        assert _codes(_status(lab)) == []

    @pytest.mark.parametrize("seconds, warned", [(3, False), (11, True), (-60, True)])
    def test_a_board_just_switched_on_may_still_appear(self, lab, usb, seconds, warned):
        on_at = timeutil.now() - timedelta(seconds=seconds)
        _strap(lab, relay="closed", at=on_at - timedelta(seconds=1))
        plug = lab.get_sbc_by_name("jetson").power_plug
        lab.record_outlet_switch(plug, "on", at=on_at)
        status = _status(lab)
        assert _codes(status) == (["strap_asserted_no_apx"] if warned else [])
        assert ("may still appear" in status["message"]) is not warned
        assert status["in_recovery"] is False

    def test_strapped_after_power_on_will_not_appear(self, lab, usb):
        """The board read its strap, released then, at power-on."""
        on_at = timeutil.now() - timedelta(seconds=5)
        plug = lab.get_sbc_by_name("jetson").power_plug
        lab.record_outlet_switch(plug, "on", at=on_at)
        _strap(lab, relay="closed", at=on_at + timedelta(seconds=2))
        status = _status(lab)
        assert _codes(status) == ["strap_asserted_no_apx"]
        assert "may still appear" not in status["message"]

    def test_a_port_moved_while_the_plug_answers(self, lab, usb, plug, monkeypatch):
        """What is at the old port now is another board."""
        jetson = lab.get_sbc_by_name("jetson")

        def move():
            lab.update_sbc(jetson.id, recovery_usb_path="1-6")
            lab.update_sbc(lab.get_sbc_by_name("other").id, recovery_usb_path="1-5")
            usb.add("1-5", **APX)

        self._while_the_plug_answers(monkeypatch, plug, move)
        status = recovery.recovery_status(lab, jetson)
        assert (status["in_recovery"], status["usb_path"]) == (False, "1-6")
        assert status["unregistered_devices"] == []

    def _while_the_plug_answers(self, monkeypatch, plug, *events):
        """Run each event during the matching read of the plug."""
        left = list(events)

        def slow():
            if left:
                left.pop(0)()
            return PowerState.ON

        monkeypatch.setattr(plug, "get_state", slow)

    def _switch(self, manager, relay) -> None:
        """What enter_recovery (closed) or exit_recovery (open) records."""
        plug = manager.get_sbc_by_name("jetson").power_plug
        manager.record_outlet_switch(plug, "off")
        _strap(manager, relay=relay)
        manager.record_outlet_switch(plug, "on")

    def test_exit_recovery_while_the_plug_answers(self, lab, usb, plug, monkeypatch):
        usb.add("1-5", **APX)
        self._switch(lab, "closed")

        def exit_recovery():
            self._switch(lab, "open")
            usb.remove("1-5")

        self._while_the_plug_answers(monkeypatch, plug, exit_recovery)
        status = _status(lab)
        assert (status["in_recovery"], status["strap"]) == (False, "released")
        assert status["warnings"] == []
        assert "may still appear" not in status["message"]

    def test_enter_recovery_while_the_plug_answers(self, lab, usb, plug, monkeypatch):
        self._switch(lab, "open")

        def enter_recovery():
            self._switch(lab, "closed")
            usb.add("1-5", **APX)

        self._while_the_plug_answers(monkeypatch, plug, enter_recovery)
        status = _status(lab)
        assert (status["in_recovery"], status["strap"]) == (True, "asserted")
        assert status["warnings"] == []

    def test_the_relay_is_removed_meanwhile(self, lab, usb, monkeypatch):
        """Between reading the binding and its relay."""
        from labctl.actuators import runtime

        usb.add("1-5", **APX)
        real = runtime.binding_status

        def removed(manager, binding):
            relay = manager.get_actuator_by_name("relay")
            if relay is not None:
                manager.delete_actuator(relay.id)
            return real(manager, binding)

        monkeypatch.setattr(runtime, "binding_status", removed)
        status = _status(lab)
        assert (status["in_recovery"], status["strap"]) == (True, None)

    def test_power_is_of_the_recorded_outlet(self, lab, usb, monkeypatch):
        """Wired to another outlet and back while the plug answers."""
        jetson = lab.get_sbc_by_name("jetson")
        asked = []

        class Plug:
            def __init__(self, address):
                self.address = address

            def get_state(self):
                asked.append(self.address)
                if len(asked) == 1:
                    lab.assign_power_plug(jetson.id, PlugType.TASMOTA, "10.0.0.2")
                if len(asked) == 2:
                    lab.assign_power_plug(jetson.id, PlugType.TASMOTA, "10.0.0.1")
                on = self.address == "10.0.0.2"
                return PowerState.ON if on else PowerState.OFF

        monkeypatch.setattr(
            "labctl.power.base.PowerController.from_plug",
            lambda plug, **kw: Plug(plug.address),
        )
        assert _status(lab)["power"] == "off"
        assert asked == ["10.0.0.1", "10.0.0.2", "10.0.0.1"]

    def test_half_way_through_enter_recovery(self, lab, usb, plug, monkeypatch):
        """The plug read "on" just before the power-off: not a board that
        ignores its strap."""
        self._switch(lab, "open")

        def power_off_and_strap():
            board = lab.get_sbc_by_name("jetson")
            lab.record_outlet_switch(board.power_plug, "off")
            _strap(lab, relay="closed")
            plug.state = PowerState.OFF

        left = [power_off_and_strap]

        def slow():
            state = plug.state
            if left:
                left.pop()()
            return state

        monkeypatch.setattr(plug, "get_state", slow)
        status = _status(lab)
        assert (status["power"], status["strap"]) == ("off", "asserted")
        assert status["warnings"] == []

    def _on_scan(self, monkeypatch, *events):
        """Run each event right before the matching scan reads sysfs."""
        scan, left = recovery.scan_usb, list(events)

        def scan_after(root=None):
            if left:
                left.pop(0)()
            return scan(root)

        monkeypatch.setattr(recovery, "scan_usb", scan_after)

    def test_a_port_moved_during_the_scan(self, lab, usb, monkeypatch):
        jetson = lab.get_sbc_by_name("jetson")

        def move():
            lab.update_sbc(jetson.id, recovery_usb_path="1-6")
            lab.update_sbc(lab.get_sbc_by_name("other").id, recovery_usb_path="1-5")
            usb.add("1-5", **APX)

        self._on_scan(monkeypatch, move)
        status = recovery.recovery_status(lab, jetson)
        assert (status["in_recovery"], status["usb_path"]) == (False, "1-6")

    def test_a_port_that_keeps_moving_gets_no_answer(self, lab, usb, plug, monkeypatch):
        plug.state = RuntimeError("timed out")
        usb.add("1-5", **APX)
        jetson = lab.get_sbc_by_name("jetson")
        self._on_scan(
            monkeypatch,
            *(
                lambda port=port: lab.update_sbc(jetson.id, recovery_usb_path=port)
                for port in ("1-6", "1-5", "1-6")
            ),
        )
        status = recovery.recovery_status(lab, jetson)
        assert (status["in_recovery"], status["state"]) == (None, "changing")
        assert (status["vid"], status["power"]) == (None, "unknown")
        assert "power_error" not in status  # of the outlet it had
        # The scan is older than the ports: 1-5 was jetson's own.
        assert (status["warnings"], status["unregistered_devices"]) == ([], [])

    def test_a_board_removed_while_the_plug_answers(self, lab, usb, plug, monkeypatch):
        usb.add("1-5", **APX)
        _strap(lab, relay="closed")
        jetson = lab.get_sbc_by_name("jetson")
        self._while_the_plug_answers(
            monkeypatch, plug, lambda: lab.delete_sbc(jetson.id)
        )
        status = recovery.recovery_status(lab, jetson)
        assert (status["in_recovery"], status["strap"]) == (None, None)

    def test_in_recovery_with_the_strap_released(self, lab, usb):
        usb.add("1-5", **APX)
        _strap(lab, relay="open")
        status = _status(lab)
        assert status["in_recovery"] is True
        assert _codes(status) == ["apx_strap_released"]

    @pytest.mark.parametrize("name", ["jetson", "other"])
    def test_an_unknown_board_on_the_bus(self, lab, usb, name):
        usb.add("1-5", **APX)  # jetson's own isn't one
        usb.add("1-6", **APX)
        usb.add("1-7", **RELAY)
        usb.add("1-8", **L4T)
        _strap(lab, relay="closed")
        status = _status(lab, name)
        assert _codes(status) == ["unregistered_apx"]
        assert [d["usb_path"] for d in status["unregistered_devices"]] == ["1-6"]

    @pytest.mark.parametrize("attribute", ["idVendor", "idProduct", "product"])
    def test_unreadable_attribute(self, lab, usb, attribute):
        usb.add("1-5", **APX)
        usb.make_unreadable("1-5", attribute)
        status = _status(lab)
        if attribute == "idProduct":  # any NVIDIA PID will do
            assert status["in_recovery"] is True
        else:
            assert status["in_recovery"] is None
            assert status["state"] == "device_unreadable"

    def test_a_device_that_cannot_be_looked_at(self, lab, usb, monkeypatch):
        """Not an empty port."""
        usb.add("1-5", **APX)
        stat = Path.stat

        def refused(path, **kwargs):
            if path.name == "1-5":
                raise PermissionError(errno.EACCES, "Permission denied")
            return stat(path, **kwargs)

        monkeypatch.setattr(Path, "stat", refused)
        monkeypatch.setattr(recovery, "_attribute", lambda entry, name: None)
        status = _status(lab)
        assert (status["in_recovery"], status["state"]) == (None, "device_unreadable")

    def test_an_exact_filter_needs_no_product(self, lab, usb):
        usb.add("1-5", idVendor="0955", idProduct="7523")
        board = lab.get_sbc_by_name("jetson")
        assert _status(lab)["in_recovery"] is None
        lab.update_sbc(board.id, recovery_usb_vid_pid="0955:7523")
        assert _status(lab)["in_recovery"] is True

    def test_no_sysfs(self, lab, monkeypatch, tmp_path):
        monkeypatch.setattr(recovery, "SYSFS_USB_DEVICES", tmp_path / "missing")
        _strap(lab, relay="closed")
        status = _status(lab)
        assert (status["in_recovery"], status["state"]) == (None, "usb_unreadable")
        assert status["warnings"] == []

    def test_a_plug_that_does_not_answer(self, lab, usb, plug):
        usb.add("1-5", **APX)
        plug.state = RuntimeError("timed out")
        status = _status(lab)
        assert status["in_recovery"] is True
        assert (status["power"], status["power_error"]) == ("unknown", "timed out")

    def test_strap_is_what_the_relay_was_last_set_to(self, lab, usb):
        _strap(lab, desired=DesiredState.ASSERTED)
        assert _status(lab)["strap"] == "asserted"  # never driven
        _strap(lab, relay="open")
        assert _status(lab)["strap"] == "released"

    def test_changes_and_records_nothing(self, lab, usb, plug):
        before = lab.db.execute("SELECT * FROM audit_log")
        _status(lab)
        after = lab.db.execute("SELECT * FROM audit_log")
        assert [tuple(r) for r in after] == [tuple(r) for r in before]
        assert plug.calls == []


class TestWaitForRecovery:
    @pytest.fixture
    def clock(self, monkeypatch):
        """time.monotonic/sleep of the recovery module, with an event at a
        given second: ``clock.at[3] = function``."""

        class Clock:
            now = 0.0
            at: dict = {}

            def monotonic(self):
                return self.now

            def sleep(self, seconds):
                self.now += seconds
                for t in [t for t in self.at if t <= self.now]:
                    self.at.pop(t)()

        clock = Clock()
        clock.at = {}
        monkeypatch.setattr(recovery, "time", clock)
        return clock

    def test_appears(self, lab, usb, clock):
        clock.at[3] = lambda: usb.add("1-5", **APX)
        device = recovery.wait_for_recovery(lab, lab.get_sbc_by_name("jetson"))
        assert device.vid_pid == "0955:7523"
        assert clock.now == 3

    def test_never_appears(self, lab, usb, clock):
        _strap(lab, relay="closed")
        with pytest.raises(recovery.RecoveryVerifyError) as e:
            recovery.wait_for_recovery(lab, lab.get_sbc_by_name("jetson"))
        assert clock.now == 10
        assert "at 1-5 within 10 s" in str(e.value)
        assert "strap asserted (relay closed), power on" in str(e.value)

    def test_the_failure_reports_one_moment(self, lab, usb, clock, monkeypatch):
        """Strap and power come from the same look at the board."""
        status = {
            "state": "no_device",
            "strap": "asserted",
            "strap_relay": "closed",
            "power": "on",
        }
        monkeypatch.setattr(
            recovery, "recovery_status", lambda *a, **kw: {**status, "message": "m"}
        )
        _strap(lab, relay="open")
        with pytest.raises(recovery.RecoveryVerifyError) as e:
            recovery.wait_for_recovery(lab, lab.get_sbc_by_name("jetson"))
        assert "strap asserted (relay closed), power on" in str(e.value)

    @pytest.mark.parametrize("appears", [True, False])
    @pytest.mark.parametrize("change", ["moved", "filter", "removed"])
    def test_a_port_changed_meanwhile(self, lab, usb, clock, change, appears):
        """What is at the old port may be another board now."""
        jetson = lab.get_sbc_by_name("jetson")

        def event():
            if change == "moved":
                lab.update_sbc(jetson.id, recovery_usb_path="1-6")
                other = lab.get_sbc_by_name("other")
                lab.update_sbc(other.id, recovery_usb_path="1-5")
            elif change == "filter":
                lab.update_sbc(jetson.id, recovery_usb_vid_pid="0955:7323")
            else:
                lab.delete_sbc(jetson.id)
            if appears:
                usb.add("1-5", **APX)

        clock.at[2] = event
        with pytest.raises(recovery.RecoveryVerifyError, match="were changed while"):
            recovery.wait_for_recovery(lab, jetson)

    def test_another_device_is_not_it(self, lab, usb, clock):
        usb.add("1-5", **L4T)
        with pytest.raises(recovery.RecoveryVerifyError, match="Linux for Tegra"):
            recovery.wait_for_recovery(lab, lab.get_sbc_by_name("jetson"))


# ---------------------------------------------------------------------------
# MCP, CLI, REST
# ---------------------------------------------------------------------------


@pytest.fixture
def mcp_lab(request, lab, usb, monkeypatch):
    """The MCP tools on the lab, with a relay driver and no waiting."""
    pytest.importorskip("mcp")
    from labctl import mcp_server
    from labctl.actuators import runtime
    from labctl.actuators.mock import MockRelayDriver

    runtime._clear_runtime_state()
    relay = MockRelayDriver(channel_count=1)
    monkeypatch.setattr(runtime, "get_driver", lambda *a, **kw: relay)
    monkeypatch.setattr(runtime.time, "sleep", lambda s: None)
    monkeypatch.setattr(recovery, "VERIFY_POLL_SECONDS", 0.01)
    monkeypatch.setattr(mcp_server, "_get_manager", lambda: lab)
    if not request.node.get_closest_marker("confirmation"):
        monkeypatch.setattr(mcp_server, "_confirmation_required", lambda name: False)
    return lab


def _no_wait(monkeypatch, timeout=0.05):
    defaults = dict(recovery.wait_for_recovery.__kwdefaults__, timeout=timeout)
    monkeypatch.setattr(recovery.wait_for_recovery, "__kwdefaults__", defaults)


class TestMcp:
    def test_status(self, mcp_lab, usb):
        from labctl.mcp_server import recovery_status

        usb.add("1-5", **APX)
        assert json.loads(recovery_status(sbc_name="jetson"))["in_recovery"] is True
        assert "not found" in recovery_status(sbc_name="nope")

    def test_status_does_not_wait_for_the_hardware_lock(self, mcp_lab):
        from labctl.mcp_server import _HARDWARE_LOCK, recovery_status

        results = []
        with _HARDWARE_LOCK:
            t = threading.Thread(
                target=lambda: results.append(recovery_status(sbc_name="jetson"))
            )
            t.start()
            t.join(20)
        assert results, "recovery_status waited for the hardware lock"

    def test_status_of_a_board_claimed_by_someone_else(self, mcp_lab):
        from labctl.mcp_server import recovery_status

        mcp_lab.claim_sbc(
            sbc_name="jetson",
            agent_name="x",
            session_id="x",
            session_kind="cli",
            duration_seconds=600,
            reason="r",
        )
        assert json.loads(recovery_status(sbc_name="jetson"))["state"] == "no_device"

    def test_update_sbc(self, mcp_lab):
        from labctl.mcp_server import get_sbc_details, list_sbcs, update_sbc

        result = json.loads(update_sbc(name="other", recovery_usb_path="1-6"))
        assert result["updated"]["recovery_usb_path"] == "1-6"
        assert json.loads(get_sbc_details("other"))["recovery_usb_path"] == "1-6"
        assert [b["recovery_usb_path"] for b in json.loads(list_sbcs())] == [
            "1-5",
            "1-6",
        ]
        assert "'1-2.3'" in update_sbc(name="other", recovery_usb_path="/sys/1-6")
        update_sbc(name="other", description="d")
        assert mcp_lab.get_sbc_by_name("other").recovery_usb_path == "1-6"
        update_sbc(name="other", recovery_usb_path="")
        assert mcp_lab.get_sbc_by_name("other").recovery_usb_path is None

    def test_enter_recovery_does_not_verify_by_default(
        self, mcp_lab, plug, monkeypatch
    ):
        from labctl.mcp_server import enter_recovery

        monkeypatch.setattr(recovery, "wait_for_recovery", None)
        assert enter_recovery(sbc_name="jetson").startswith("OK: enter_recovery")
        assert plug.calls == ["off", "on"]

    def test_verify_waits_without_the_hardware_lock(self, mcp_lab, usb, monkeypatch):
        from labctl.mcp_server import _HARDWARE_LOCK, enter_recovery

        locked = []
        scan = recovery.scan_usb

        def appears_later(root=None):
            locked.append(_HARDWARE_LOCK.locked())
            if len(locked) == 3:
                usb.add("1-5", **APX)
            return scan(root)

        monkeypatch.setattr(recovery, "scan_usb", appears_later)
        result = enter_recovery(sbc_name="jetson", verify=True)
        assert result.startswith("OK: enter_recovery jetson")
        assert result.endswith("verified: 0955:7523 at USB port 1-5")
        assert locked == [False] * 3

    def test_the_switching_holds_the_hardware_lock(self, mcp_lab, plug, monkeypatch):
        from labctl.mcp_server import _HARDWARE_LOCK, enter_recovery

        locked = []
        monkeypatch.setattr(
            plug, "power_off", lambda: locked.append(_HARDWARE_LOCK.locked()) or True
        )
        enter_recovery(sbc_name="jetson")
        assert locked == [True]
        assert not _HARDWARE_LOCK.locked()

    def test_verify_fails_loudly(self, mcp_lab, plug, monkeypatch):
        from labctl.mcp_server import enter_recovery

        _no_wait(monkeypatch)
        result = enter_recovery(sbc_name="jetson", verify=True)
        assert result.startswith("Error: enter_recovery verify failed: no recovery")
        assert "strap asserted (relay closed), power on" in result
        assert plug.calls == ["off", "on"]

    def test_verify_of_a_device_it_cannot_identify(self, mcp_lab, usb, monkeypatch):
        from labctl.mcp_server import enter_recovery

        _no_wait(monkeypatch)
        usb.add("1-5", **APX)
        usb.make_unreadable("1-5", "product")
        result = enter_recovery(sbc_name="jetson", verify=True)
        assert result.startswith(
            "Error: enter_recovery verify failed: the device at 1-5 could not be "
            "identified as a recovery device (0955:*) within"
        )
        assert "Now: unknown: the device at 1-5, 0955:7523" in result
        assert "no recovery device" not in result

    def test_verify_without_a_port_switches_nothing(self, mcp_lab, plug):
        from labctl.mcp_server import enter_recovery

        board = mcp_lab.get_sbc_by_name("jetson")
        mcp_lab.update_sbc(board.id, recovery_usb_path="")
        result = enter_recovery(sbc_name="jetson", verify=True)
        assert "Nothing was switched" in result
        assert plug.calls == []

    @pytest.mark.confirmation
    def test_verify_without_a_port_gets_no_token(self, mcp_lab):
        from labctl.mcp_server import enter_recovery

        assert "confirm_token" in enter_recovery(sbc_name="jetson", verify=True)
        board = mcp_lab.get_sbc_by_name("jetson")
        mcp_lab.update_sbc(board.id, recovery_usb_path="")
        result = enter_recovery(sbc_name="jetson", verify=True)
        assert result.startswith("Error: verify needs jetson's recovery_usb_path")

    def test_status_is_not_custody_activity(self):
        from labctl.core.custody import CUSTODY_ACTIONS

        assert not [a for a in CUSTODY_ACTIONS if a[0] == "recovery_status"]


class TestCli:
    @pytest.fixture
    def run(self, mcp_lab, tmp_path):
        from click.testing import CliRunner

        from labctl.cli import main

        config = tmp_path / "config.yaml"
        config.write_text(f"database_path: {tmp_path / 'labctl.db'}\n")
        return lambda *args: CliRunner().invoke(main, ["-c", str(config), *args])

    def test_status(self, run, usb):
        usb.add("1-6", **APX)
        result = run("recovery-status", "jetson")
        assert result.exit_code == 0, result.output
        assert "In recovery: no" in result.output
        assert "Strap:       released" in result.output
        assert "Power:       on" in result.output
        assert "Warning:     a recovery device, 0955:7523, is at 1-6" in result.output

    def test_status_json(self, run, usb):
        usb.add("1-5", **APX)
        result = run("recovery-status", "jetson", "--json")
        assert json.loads(result.output)["in_recovery"] is True

    def test_status_of_a_board_with_nothing(self, run):
        result = run("recovery-status", "other")
        assert result.exit_code == 0, result.output
        assert "In recovery: unknown" in result.output
        assert "no recovery_mode binding" in result.output

    def test_status_unknown_board(self, run):
        assert run("recovery-status", "nope").exit_code == 1

    def test_edit_and_info(self, run):
        assert "Recovery:    no USB port" in run("info", "other").output
        assert run("edit", "other", "--recovery-usb-path", "1-6").exit_code == 0
        assert "USB port 1-6, 0955:* (default)" in run("info", "other").output
        bad = run("edit", "other", "--recovery-usb-path", "/sys/x")
        assert bad.exit_code == 1 and "Nothing changed" in bad.output
        assert run("edit", "other", "--recovery-usb-path", "").exit_code == 0
        assert "Recovery:    no USB port" in run("info", "other").output

    def test_enter_recovery_verify(self, run, usb, monkeypatch):
        _no_wait(monkeypatch)
        failed = run("enter-recovery", "jetson", "--verify")
        assert failed.exit_code == 1
        assert "strap asserted (relay closed), power on" in failed.output
        assert "Entered recovery" not in failed.output
        usb.add("1-5", **APX)
        result = run("enter-recovery", "jetson", "--verify")
        assert result.exit_code == 0, result.output
        assert "Entered recovery: jetson (0955:7523 at USB port 1-5)" in result.output

    def test_verify_of_a_device_it_cannot_identify(self, run, usb, monkeypatch):
        _no_wait(monkeypatch)
        usb.add("1-5", **APX)
        usb.make_unreadable("1-5", "product")
        result = run("enter-recovery", "jetson", "--verify")
        assert result.exit_code == 1
        assert "the device at 1-5 could not be identified" in result.output
        assert "no recovery device" not in result.output
        assert "Entered recovery" not in result.output

    def test_verify_without_a_port_switches_nothing(self, run, plug):
        run("edit", "jetson", "--recovery-usb-path", "")
        result = run("enter-recovery", "jetson", "--verify")
        assert result.exit_code == 1
        assert "Nothing was switched" in result.output
        assert plug.calls == []


def test_rest_board_details(lab, tmp_path):
    from labctl.core.config import Config
    from labctl.web.app import create_app

    config = Config()
    config.database_path = tmp_path / "labctl.db"
    client = create_app(config=config).test_client()
    board = client.get("/api/sbcs/jetson").get_json()
    assert board["recovery_usb_path"] == "1-5"
    assert board["recovery_usb_vid_pid"] is None


def test_the_wait_is_about_ten_seconds():
    signature = inspect.signature(recovery.wait_for_recovery)
    assert signature.parameters["timeout"].default == 10
