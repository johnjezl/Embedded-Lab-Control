"""BoardPower and its PowerOutcome (#38, D036)."""

from __future__ import annotations

import sqlite3
from unittest.mock import MagicMock

import pytest

from labctl.actuators import runtime
from labctl.actuators.mock import MockRelayDriver
from labctl.core.manager import get_manager
from labctl.core.models import (
    ChannelState,
    DriverName,
    PlugType,
    SamplePhase,
    ShapeMode,
)
from labctl.power import board as board_module
from labctl.power.base import PowerController, PowerOutcomeUnknownError, PowerState
from labctl.power.board import BoardPower, reboot_left_out
from labctl.power.outlet_lock import outlet_lock


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """pi-1 and pi-2 on one outlet, pi-1 with a recovery strap; a mocked
    plug and relay, and no real sleeping."""
    runtime._clear_runtime_state()
    manager = get_manager(tmp_path / "bp.db")
    for name in ("pi-1", "pi-2"):
        sbc = manager.create_sbc(name=name)
        manager.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.5", 2)
    sbc = manager.get_sbc_by_name("pi-1")
    relay = manager.create_actuator(
        "relay-1", DriverName.LCUS1_SERIAL, device_path="/dev/relay-1"
    )
    channel = manager.add_actuator_channel(relay.id, 1, default_state=ChannelState.OPEN)
    manager.create_binding(
        sbc.id,
        "recovery_mode",
        channel.id,
        shape_mode=ShapeMode.LATCH,
        shape_active=ChannelState.CLOSED,
        sample_phase=SamplePhase.PRE_POWER,
    )
    driver = MockRelayDriver(channel_count=1)
    monkeypatch.setattr(runtime, "get_driver", lambda *a, **kw: driver)
    monkeypatch.setattr(runtime.time, "sleep", lambda s: None)
    plug = MagicMock()
    plug.power_on.return_value = plug.power_off.return_value = True
    monkeypatch.setattr(PowerController, "from_plug", lambda p: plug)
    yield type(
        "Lab",
        (),
        dict(manager=manager, sbc=sbc, plug=plug, driver=driver),
    )
    runtime._clear_runtime_state()


def summary(outcome):
    return (outcome.code, outcome.switched, outcome.state, outcome.stage)


CYCLES = ("cycle", "enter_recovery", "exit_recovery")


class TestOk:
    @pytest.mark.parametrize(
        "verb,state", [("on", "on"), ("off", "off")] + [(c, "on") for c in CYCLES]
    )
    def test_switched(self, lab, verb, state):
        outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)()
        assert outcome.ok and outcome.error is None and outcome.cause is None
        assert summary(outcome) == (None, True, state, None)
        assert outcome.raise_for_run() is None

    @pytest.mark.parametrize("verb", ("on", "off") + CYCLES)
    def test_names_the_boards_on_the_outlet(self, lab, verb):
        outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)()
        assert outcome.boards == ["pi-1", "pi-2"]

    def test_off_with_its_boards_unreadable(self, lab, monkeypatch):
        """The board was switched off: that isn't lost."""
        power = BoardPower(lab.manager, lab.sbc)

        def off():
            broken = MagicMock(side_effect=sqlite3.OperationalError("locked"))
            monkeypatch.setattr(runtime, "boards_on_plug", broken)
            return True

        lab.plug.power_off.side_effect = off
        outcome = power.off()
        assert outcome.ok and outcome.state == "off"
        assert outcome.boards == ["pi-1"]

    def test_read_state(self, lab):
        lab.plug.get_state.return_value = PowerState.OFF
        power = BoardPower(lab.manager, lab.sbc)
        assert power.read_state() is PowerState.OFF
        lab.plug.get_state.side_effect = RuntimeError("timed out")
        assert power.read_state() is PowerState.UNKNOWN

    def test_check_switches_nothing(self, lab):
        outcome = BoardPower(lab.manager, lab.sbc).check()
        assert outcome.ok and not outcome.switched
        assert not lab.plug.method_calls

    def test_on_reports_its_wait(self, lab):
        power = BoardPower(lab.manager, lab.sbc)
        power.off()
        outcome = power.on()
        assert outcome.wait.waited > 0
        assert "waited" in outcome.wait.note()


class TestRefusedBeforeSwitching:
    @pytest.mark.parametrize("verb", ("check", "on") + CYCLES)
    def test_relay_that_cannot_be_reached(self, lab, monkeypatch, verb):
        def refuse(manager, sbc):
            raise runtime.PrePowerCheckError("relay gone")

        monkeypatch.setattr(runtime, "check_power_on", refuse)
        outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)()
        assert summary(outcome) == ("refused", False, "unknown", "check")
        assert outcome.error == "relay gone"
        assert not lab.plug.method_calls

    @pytest.mark.parametrize("verb", CYCLES)
    def test_bad_delay(self, lab, verb):
        outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)(-1)
        assert summary(outcome) == ("refused", False, "unknown", "check")
        assert not lab.plug.method_calls

    @pytest.mark.parametrize("verb", CYCLES[1:])
    def test_momentary_recovery_relay(self, lab, verb):
        """It can't be held through a boot: refused with the board on, not
        found out after the power-off."""
        binding = lab.manager.get_binding_by_target(lab.sbc.id, "recovery_mode")
        lab.manager.db.execute_modify(
            "UPDATE bindings SET shape_mode = 'momentary', "
            "momentary_pulse_ms = 100, sample_phase = 'none' WHERE id = ?",
            (binding.id,),
        )
        outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)()
        assert summary(outcome) == ("refused", False, "unknown", "check")
        assert "requires a latch binding" in outcome.error
        assert not lab.plug.method_calls

    @pytest.mark.parametrize("verb", CYCLES)
    @pytest.mark.parametrize("index", [2, 0])  # its outlet, the whole strip
    def test_outlet_being_cycled(self, lab, verb, index):
        with outlet_lock(("kasa", "10.0.0.5", index)):
            outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)()
        assert summary(outcome) == ("busy", False, "unknown", "check")
        assert outcome.error == (
            "a power cycle of 'pi-1''s power outlet is already in progress; "
            "nothing was switched"
        )
        assert not lab.plug.method_calls
        assert getattr(BoardPower(lab.manager, lab.sbc), verb)().ok

    @pytest.mark.parametrize("first", CYCLES)
    def test_the_lock_is_held_for_the_whole_cycle(self, lab, first):
        """From before the power-off until after the power-on, and by one
        process too (two MCP calls, say)."""
        seen = []

        def other(*a):
            sbc = lab.manager.get_sbc_by_name("pi-2")
            seen.append(BoardPower(lab.manager, sbc).cycle().code)
            return True

        lab.plug.power_off.side_effect = lab.plug.power_on.side_effect = other
        outcome = getattr(BoardPower(lab.manager, lab.sbc), first)(claim_check=None)
        assert outcome.ok
        assert seen == ["busy", "busy"]

    def test_a_refusal_is_recorded(self, lab):
        with outlet_lock(("kasa", "10.0.0.5", 2)):
            BoardPower(lab.manager, lab.sbc).cycle()
        rows = lab.manager.db.execute(
            "SELECT entity_name, result FROM audit_log WHERE action = 'power_cycle'"
        )
        assert [tuple(r) for r in rows] == [("pi-1", "error")]

    @pytest.mark.parametrize("verb", ["on", "off"])
    def test_plain_on_and_off_take_no_lock(self, lab, verb):
        with outlet_lock(("kasa", "10.0.0.5", 2)):
            assert getattr(BoardPower(lab.manager, lab.sbc), verb)().ok

    def test_claim_lost_during_the_wait(self, lab):
        power = BoardPower(lab.manager, lab.sbc)
        power.off()

        def lost():
            raise runtime.ClaimLostDuringWait("not yours", {"who": "bob"})

        outcome = power.on(after_wait=lost)
        assert summary(outcome) == ("claim_lost", False, "unknown", "check")
        assert outcome.refusal == {"who": "bob"}
        lab.plug.power_on.assert_not_called()


class TestPlugFailures:
    @pytest.mark.parametrize("verb,step", [("on", "power_on"), ("off", "power_off")])
    def test_no_success_reported(self, lab, verb, step):
        getattr(lab.plug, step).return_value = False
        outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)()
        # It may have switched: Tasmota and Shelly report a timeout so.
        assert summary(outcome) == ("not_done", True, "unknown", step)
        assert outcome.error == f"{step} failed on 'pi-1'"

    def test_nothing_was_sent(self, lab):
        lab.plug.power_off.side_effect = RuntimeError("no such host")
        outcome = BoardPower(lab.manager, lab.sbc).off()
        assert summary(outcome) == ("failed", False, "unknown", "power_off")

    @pytest.mark.parametrize("verb", ("on", "off") + CYCLES)
    def test_reply_that_makes_no_sense(self, lab, verb):
        """The controller fails on it after the command was sent."""
        error = AttributeError("'NoneType' object has no attribute 'upper'")
        lab.plug.power_on.side_effect = lab.plug.power_off.side_effect = error
        power = BoardPower(lab.manager, lab.sbc)
        with pytest.raises(AttributeError):
            getattr(power, verb)()
        assert (power.trace.switched, power.trace.state) == (True, "unknown")

    @pytest.mark.parametrize("verb", CYCLES)
    def test_off_reports_no_success(self, lab, verb):
        lab.plug.power_off.return_value = False
        outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)()
        assert summary(outcome) == ("failed", True, "unknown", "power_off")
        lab.plug.power_on.assert_not_called()

    @pytest.mark.parametrize("verb", CYCLES)
    def test_on_cannot_be_sent_after_the_off(self, lab, verb):
        lab.plug.power_on.side_effect = RuntimeError("no such host")
        outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)()
        assert summary(outcome) == ("failed", True, "off", "power_on")

    @pytest.mark.parametrize("state", list(PowerState))
    def test_unconfirmed(self, lab, state):
        lab.plug.power_on.side_effect = PowerOutcomeUnknownError("lost", state)
        outcome = BoardPower(lab.manager, lab.sbc).on()
        assert summary(outcome) == ("unconfirmed", True, state.value, "power_on")


class TestStoppedWithTheBoardOff:
    @pytest.mark.parametrize("verb", CYCLES)
    def test_claim_lost_in_the_delay(self, lab, verb):
        outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)(
            claim_check=lambda: "bob has it"
        )
        assert summary(outcome) == ("left_off", True, "off", "power_off")
        assert outcome.left_off and outcome.reason == "bob has it"
        assert outcome.boards_left_off == ["pi-1", "pi-2"]
        lab.plug.power_on.assert_not_called()

    @pytest.mark.parametrize("verb", CYCLES)
    def test_strap_fails(self, lab, monkeypatch, verb):
        """Recovery's own strap (its step 3) as well as the pre_power ones:
        the message says the boards were left off."""

        for name in ("actuate_binding", "release_binding", "apply_pre_power_bindings"):
            monkeypatch.setattr(
                runtime, name, MagicMock(side_effect=runtime.ActuationError("stuck"))
            )
        outcome = getattr(BoardPower(lab.manager, lab.sbc), verb)()
        assert summary(outcome) == ("failed", True, "off", "straps")
        assert outcome.error == (
            "stuck; 'pi-1' and the boards sharing its outlet ('pi-2') were left "
            "powered off"
        )
        lab.plug.power_on.assert_not_called()

    def test_recovery_strap_busy(self, lab, monkeypatch):
        busy = runtime.ChannelBusyError("channel busy")
        monkeypatch.setattr(runtime, "actuate_binding", MagicMock(side_effect=busy))
        outcome = BoardPower(lab.manager, lab.sbc).enter_recovery()
        assert outcome.code == "failed" and outcome.stage == "straps"
        assert "were left powered off" in outcome.error

    def test_claim_lost_in_the_wait_of_a_caller_that_switched_it_off(self, lab):
        power = BoardPower(lab.manager, lab.sbc)
        power.off()
        outcome = power.on(claim_check=lambda: "bob has it")
        assert summary(outcome) == ("left_off", True, "off", "check")
        assert outcome.boards_left_off == ["pi-1", "pi-2"]
        lab.plug.power_on.assert_not_called()

    def test_reboot_left_out(self, lab):
        power = BoardPower(lab.manager, lab.sbc)
        power.off()
        off_at = lab.manager.outlet_pending_off(lab.sbc.power_plug)[0]
        outcome = reboot_left_out(
            lab.manager, lab.sbc, "power_on", "bob has it", off_at
        )
        assert summary(outcome) == ("left_off", True, "off", "check")
        assert outcome.boards_left_off == ["pi-1", "pi-2"]


class TestOtherErrors:
    def test_database_error_propagates(self, lab, monkeypatch):
        def broken(*a, **kw):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(runtime, "power_off_board", broken)
        with pytest.raises(sqlite3.OperationalError):
            BoardPower(lab.manager, lab.sbc).off()

    def test_plug_labctl_cannot_control(self, lab, monkeypatch):
        def unknown(plug):
            raise ValueError("Unknown plug type")

        monkeypatch.setattr(PowerController, "from_plug", unknown)
        outcome = BoardPower(lab.manager, lab.sbc).off()
        assert summary(outcome) == ("refused", False, "unknown", "check")
        assert outcome.error == "Unknown plug type"


def test_raise_for_run(lab):
    lab.plug.power_on.side_effect = error = RuntimeError("no such host")
    with pytest.raises(RuntimeError) as raised:
        BoardPower(lab.manager, lab.sbc).on().raise_for_run()
    assert raised.value is error
    lab.plug.power_on.side_effect = None
    lab.plug.power_on.return_value = False
    with pytest.raises(RuntimeError, match="power_on failed on 'pi-1'"):
        BoardPower(lab.manager, lab.sbc).on().raise_for_run()


def test_codes_are_distinct():
    codes = [
        getattr(board_module, n)
        for n in "REFUSED BUSY CLAIM_LOST LEFT_OFF UNCONFIRMED NOT_DONE FAILED".split()
    ]
    assert len(set(codes)) == len(codes)
