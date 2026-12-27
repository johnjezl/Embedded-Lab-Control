"""A power-on waits out the rest of the outlet's cycle delay since its last
power-off, on every surface, unless the caller skips the wait (#141, D027)."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from labctl.cli import main
from labctl.core.config import Config, Ser2NetConfig, SerialConfig
from labctl.core.manager import get_manager
from labctl.core.models import PlugType, ShapeMode

START = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """A board on a Tasmota outlet with a stored cycle delay of 45 s, a
    fake clock that sleeping moves forward, and a plug that records each
    switch with the clock's time."""
    db_path = tmp_path / "labctl.db"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"database_path: {db_path}\n")

    manager = get_manager(db_path)
    sbc = manager.create_sbc(name="board", project="test")
    manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.5", 1)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("UPDATE sbcs SET power_cycle_delay_seconds = 45")

    now = [START]
    slept = []

    def sleep(seconds):
        slept.append(round(seconds, 6))
        now[0] += timedelta(seconds=seconds)

    monkeypatch.setattr("labctl.core.timeutil.now", lambda: now[0])
    monkeypatch.setattr("labctl.actuators.runtime.time.sleep", sleep)

    events = []
    controller = MagicMock()
    controller.power_off.side_effect = lambda: events.append(("off", now[0])) or True
    controller.power_on.side_effect = lambda: events.append(("on", now[0])) or True
    controller.get_state.return_value = MagicMock(value="on")
    monkeypatch.setattr(
        "labctl.power.base.PowerController.from_plug", lambda plug: controller
    )

    runner = CliRunner()

    class Lab:
        pass

    lab = Lab()
    lab.manager = manager
    lab.db_path = db_path
    lab.controller = controller
    lab.events = events
    lab.slept = slept
    lab.now = now
    lab.run = lambda *args: runner.invoke(main, ["-c", str(config_path), *args])

    def advance(seconds):
        now[0] += timedelta(seconds=seconds)

    def board(name="board"):
        return manager.get_sbc_by_name(name)

    def power_on_events():
        with closing(sqlite3.connect(db_path)) as db, db:
            rows = db.execute(
                "SELECT entity_name, result, details FROM audit_log"
                " WHERE action = 'power_on' ORDER BY id"
            ).fetchall()
        return [(n, r, json.loads(d) if d else {}) for n, r, d in rows]

    lab.advance = advance
    lab.board = board
    lab.power_on_events = power_on_events
    return lab


def _switch_off(lab, name="board"):
    """Switch the board off through the shared runtime path."""
    from labctl.actuators.runtime import power_off_board

    assert power_off_board(lab.manager, lab.board(name), lab.controller)


def _claimed_while_waiting(lab, monkeypatch):
    """Another agent claims the board while the power-on sleeps."""

    def sleep(seconds):
        lab.slept.append(seconds)
        lab.advance(seconds)
        lab.manager.claim_sbc(
            "board", "other-agent", "other-session", "mcp", 600, "taking over"
        )

    monkeypatch.setattr("labctl.actuators.runtime.time.sleep", sleep)


def _ons(lab):
    return [t for what, t in lab.events if what == "on"]


# --- The rule (runtime, through the CLI) ---


class TestCli:
    def test_waits_the_rest_of_the_delay(self, lab):
        _switch_off(lab)
        lab.advance(10)
        result = lab.run("power", "on", "board")
        assert result.exit_code == 0, result.output
        assert lab.slept == [35.0]
        assert "Waiting 35.0s" in result.output
        assert "SBC minimum" in result.output
        assert (
            "Power ON: board (waited 35.0s for the 45.0s cycle delay (SBC "
            "minimum) since the outlet was switched off)"
        ) in result.output
        # Switched on 45 s after the off.
        assert _ons(lab) == [START + timedelta(seconds=45)]

    def test_no_wait_once_the_delay_has_passed(self, lab):
        _switch_off(lab)
        lab.advance(45)
        result = lab.run("power", "on", "board")
        assert result.exit_code == 0, result.output
        assert lab.slept == []
        assert "Power ON: board\n" in result.output

    def test_no_wait_without_an_off(self, lab):
        result = lab.run("power", "on", "board")
        assert result.exit_code == 0, result.output
        assert lab.slept == []

    def test_a_second_power_on_does_not_wait(self, lab):
        _switch_off(lab)
        assert lab.run("power", "on", "board").exit_code == 0
        lab.slept.clear()
        result = lab.run("power", "on", "board")
        assert result.exit_code == 0, result.output
        assert lab.slept == []

    def test_cli_power_off_is_recorded(self, lab):
        assert lab.run("power", "off", "board", "--yes").exit_code == 0
        lab.advance(5)
        assert lab.run("power", "on", "board").exit_code == 0
        assert lab.slept == [40.0]

    def test_default_delay_without_a_stored_one(self, lab):
        with closing(sqlite3.connect(lab.db_path)) as db, db:
            db.execute("UPDATE sbcs SET power_cycle_delay_seconds = NULL")
        _switch_off(lab)
        lab.advance(1)
        result = lab.run("power", "on", "board")
        assert result.exit_code == 0, result.output
        assert lab.slept == [2.0]
        assert "default minimum" in result.output

    def test_no_wait_skips_and_says_how_much_was_left(self, lab):
        _switch_off(lab)
        lab.advance(10)
        result = lab.run("power", "on", "board", "--no-wait", "--reason", "bench test")
        assert result.exit_code == 0, result.output
        assert lab.slept == []
        assert (
            "skipped the last 35.0s of the 45.0s cycle delay (SBC minimum) "
            "since the outlet was switched off: bench test"
        ) in result.output
        ((name, outcome, details),) = lab.power_on_events()
        assert (name, outcome) == ("board", "ok")
        assert details["no_wait"] is True
        assert details["wait_skipped_seconds"] == 35.0
        assert details["no_wait_reason"] == "bench test"
        assert details["wait_seconds"] == 0.0

    def test_no_wait_reason_is_optional_on_the_cli(self, lab):
        _switch_off(lab)
        result = lab.run("power", "on", "board", "--no-wait")
        assert result.exit_code == 0, result.output
        assert lab.slept == []
        ((_, _, details),) = lab.power_on_events()
        assert details["no_wait"] is True
        assert "no_wait_reason" not in details

    def test_reason_without_no_wait_is_a_usage_error(self, lab):
        result = lab.run("power", "on", "board", "--reason", "x")
        assert result.exit_code == 2
        assert "--reason goes with --no-wait" in result.output
        lab.controller.power_on.assert_not_called()

    def test_the_wait_is_in_the_activity_stream(self, lab):
        _switch_off(lab)
        lab.advance(15)
        assert lab.run("power", "on", "board").exit_code == 0
        ((_, outcome, details),) = lab.power_on_events()
        assert outcome == "ok"
        assert details["wait_seconds"] == 30.0
        assert details["delay_seconds"] == 45.0
        assert details["delay_source"] == "SBC minimum"
        assert "no_wait" not in details

    def test_a_failed_power_on_still_records_its_wait(self, lab):
        _switch_off(lab)
        lab.controller.power_on.side_effect = lambda: False
        result = lab.run("power", "on", "board")
        assert result.exit_code == 1
        ((_, outcome, details),) = lab.power_on_events()
        assert outcome == "error"
        assert details["wait_seconds"] == 45.0

    def test_an_unconfirmed_power_on_leaves_the_off_pending(self, lab):
        _switch_off(lab)
        lab.controller.power_on.side_effect = lambda: False
        lab.run("power", "on", "board")
        lab.controller.power_on.side_effect = lambda: True
        lab.slept.clear()
        lab.advance(-20)  # back to 25 s after the off
        assert lab.run("power", "on", "board").exit_code == 0
        assert lab.slept == [20.0]

    @pytest.mark.parametrize("failure", ["false", "raises"])
    def test_a_failed_off_is_recorded_too(self, lab, failure):
        """It may have switched: Tasmota and Shelly report a timeout as
        False, and a raised error says nothing about the outlet."""
        from labctl.actuators.runtime import power_off_board

        if failure == "false":
            lab.controller.power_off.side_effect = lambda: False
            assert not power_off_board(lab.manager, lab.board(), lab.controller)
        else:
            lab.controller.power_off.side_effect = OSError("timed out")
            with pytest.raises(OSError):
                power_off_board(lab.manager, lab.board(), lab.controller)
        assert lab.run("power", "on", "board").exit_code == 0
        assert lab.slept == [45.0]

    def test_the_off_time_survives_a_restart(self, lab):
        """A new manager on the same database (another process, a restart)
        still sees the off."""
        _switch_off(lab)
        lab.advance(30)
        fresh = get_manager(lab.db_path)
        assert fresh.outlet_off_pending(fresh.get_sbc_by_name("board").power_plug) == (
            START
        )
        with closing(sqlite3.connect(lab.db_path)) as db, db:
            (row,) = db.execute(
                "SELECT plug_type, address, plug_index, off_at, on_at"
                " FROM outlet_switches"
            ).fetchall()
        assert row == ("tasmota", "10.0.0.5", 1, "2026-12-20 12:00:00.000000", None)
        assert lab.run("power", "on", "board").exit_code == 0
        assert lab.slept == [15.0]

    def test_a_clock_set_back_waits_the_whole_delay_not_more(self, lab):
        _switch_off(lab)
        lab.advance(-3600)
        assert lab.run("power", "on", "board").exit_code == 0
        assert lab.slept == [45.0]

    def test_an_off_during_the_wait_ends_the_power_on(self, lab, monkeypatch):
        """Someone switches the outlet off while this power-on waits: that
        off was asked for later, so the board stays off."""
        _switch_off(lab)
        calls = []

        def sleep(seconds):
            calls.append(round(seconds, 6))
            lab.advance(seconds / 2)
            lab.manager.record_outlet_switch(lab.board().power_plug, "off")
            lab.advance(seconds / 2)

        monkeypatch.setattr("labctl.actuators.runtime.time.sleep", sleep)
        result = lab.run("power", "on", "board")
        assert result.exit_code == 1
        assert "switched off again while this power-on waited" in result.output
        assert calls == [45.0]
        assert _ons(lab) == []
        ((_, outcome, details),) = lab.power_on_events()
        assert outcome == "error"
        assert details["wait_seconds"] == 45.0

    def test_cycles_during_the_wait_end_it_after_a_while(self, lab, monkeypatch):
        from labctl.actuators import runtime

        _switch_off(lab)

        def sleep(seconds):
            lab.advance(seconds)
            lab.manager.record_outlet_switch(
                lab.board().power_plug, "off", off_for=45.0
            )

        monkeypatch.setattr("labctl.actuators.runtime.time.sleep", sleep)
        result = lab.run("power", "on", "board")
        assert result.exit_code == 1
        assert (
            f"kept being power-cycled while this power-on waited "
            f"({runtime._MAX_OUTLET_WAITS} times)"
        ) in result.output
        assert _ons(lab) == []

    def test_a_cycle_started_during_the_wait_holds_it_for_its_delay(
        self, lab, monkeypatch
    ):
        """The review's case: a power-on waits, and a cycle with a 120 s
        delay switches the outlet off meanwhile. The power-on must not
        switch on partway through the cycle's off-time."""
        _switch_off(lab)
        calls = []

        def sleep(seconds):
            calls.append(round(seconds, 6))
            lab.advance(seconds / 2)
            if len(calls) == 1:
                lab.manager.record_outlet_switch(
                    lab.board().power_plug, "off", off_for=120.0
                )
            lab.advance(seconds / 2)

        monkeypatch.setattr("labctl.actuators.runtime.time.sleep", sleep)
        assert lab.run("power", "on", "board").exit_code == 0
        # 45 s, then the rest of the cycle's 120 s (22.5 s had passed).
        assert calls == [45.0, 97.5]

    def test_a_claim_taken_during_the_wait_stops_the_power_on(self, lab, monkeypatch):
        _claimed_while_waiting(lab, monkeypatch)
        _switch_off(lab)
        result = lab.run("power", "on", "board")
        assert result.exit_code == 1
        assert "claimed by 'other-agent'" in result.output
        assert _ons(lab) == []

    def test_override_claim_skips_the_check_after_the_wait(self, lab, monkeypatch):
        _claimed_while_waiting(lab, monkeypatch)
        _switch_off(lab)
        result = lab.run("power", "on", "board", "--override-claim")
        assert result.exit_code == 0, result.output
        assert len(_ons(lab)) == 1

    def test_power_all_skips_a_board_claimed_during_its_wait(self, lab, monkeypatch):
        _claimed_while_waiting(lab, monkeypatch)
        _switch_off(lab)
        result = lab.run("power-all", "on", "--yes")
        assert "board: SKIPPED - claimed by 'other-agent' while it waited" in (
            result.output
        )
        assert "(1 skipped: claimed by another user)" in result.output
        assert _ons(lab) == []

    def test_a_plug_changed_during_the_wait_stops_any_power_on(self, lab, monkeypatch):
        def sleep(seconds):
            lab.advance(seconds)
            board = lab.board()
            lab.manager.assign_power_plug(board.id, PlugType.TASMOTA, "10.0.0.9", 1)

        monkeypatch.setattr("labctl.actuators.runtime.time.sleep", sleep)
        _switch_off(lab)
        result = lab.run("power", "on", "board")
        assert result.exit_code == 1
        assert "power plug changed while this power-on waited" in result.output
        assert _ons(lab) == []

    def test_bad_stored_delay_is_left_out_not_refused(self, lab):
        """An out-of-range stored delay can't block power-on: the web page,
        power-all and flash_image's power-on have no no_wait to get past
        it. The wait uses the delays it can read and says why."""
        _switch_off(lab)
        with closing(sqlite3.connect(lab.db_path)) as db, db:
            db.execute("UPDATE sbcs SET power_cycle_delay_seconds = 1e9")
        result = lab.run("power", "on", "board")
        assert result.exit_code == 0, result.output
        assert lab.slept == [3.0]  # the default, in place of the bad value
        assert len(_ons(lab)) == 1
        assert "a stored delay was left out" in result.output
        assert "labctl edit board --cycle-delay -1" in result.output
        ((_, _, details),) = lab.power_on_events()
        assert details["delay_seconds"] == 3.0
        assert "labctl edit board --cycle-delay -1" in details["delay_unreadable"]

    def test_bad_stored_delay_of_a_sharer_is_left_out(self, lab):
        other = lab.manager.create_sbc(name="other", project="test")
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 1)
        with closing(sqlite3.connect(lab.db_path)) as db, db:
            db.execute(
                "UPDATE sbcs SET power_cycle_delay_seconds = -5 WHERE name = 'other'"
            )
        _switch_off(lab)
        result = lab.run("power", "on", "board")
        assert result.exit_code == 0, result.output
        assert lab.slept == [45.0]  # board's own delay still holds
        assert "'other' shares 'board''s power outlet" in result.output

    def test_power_all_on_gets_past_a_bad_stored_delay(self, lab):
        _switch_off(lab)
        with closing(sqlite3.connect(lab.db_path)) as db, db:
            db.execute("UPDATE sbcs SET power_cycle_delay_seconds = 1e9")
        result = lab.run("power-all", "on", "--yes")
        assert result.exit_code == 0, result.output
        assert "board: ON OK" in result.output
        assert len(_ons(lab)) == 1

    def test_bad_stored_delay_doesnt_stop_a_power_on_with_nothing_pending(self, lab):
        with closing(sqlite3.connect(lab.db_path)) as db, db:
            db.execute("UPDATE sbcs SET power_cycle_delay_seconds = 1e9")
        assert lab.run("power", "on", "board").exit_code == 0

    def test_power_all_on_waits_and_says_so(self, lab):
        _switch_off(lab)
        lab.advance(40)
        result = lab.run("power-all", "on", "--yes")
        assert result.exit_code == 0, result.output
        assert lab.slept == [5.0]
        assert "board: ON OK (waited 5.0s for the 45.0s cycle delay" in result.output


# --- Every off path, and the outlet rules ---


class TestOffPathsAndOutlets:
    def test_a_cycle_leaves_nothing_pending(self, lab):
        from labctl.actuators.runtime import power_cycle_with_bindings

        assert power_cycle_with_bindings(lab.manager, lab.board(), lab.controller)
        assert lab.slept == [45.0]  # the cycle's own delay
        lab.slept.clear()
        assert lab.run("power", "on", "board").exit_code == 0
        assert lab.slept == []

    def test_a_cycle_that_ended_holds_no_longer(self, lab):
        """A cycle's off-time holds a power-on only while the cycle runs:
        one whose on failed leaves the outlet's own cycle delay."""
        from labctl.actuators.runtime import power_cycle_with_bindings

        lab.controller.power_on.side_effect = lambda: False
        assert not power_cycle_with_bindings(
            lab.manager, lab.board(), lab.controller, 120, sleep_fn=lambda s: None
        )
        lab.controller.power_on.side_effect = lambda: True
        assert lab.manager.outlet_pending_off(lab.board().power_plug) == (START, None)
        lab.advance(30)
        assert lab.run("power", "on", "board").exit_code == 0
        assert lab.slept == [15.0]

    def test_an_interrupted_cycle_holds_no_longer(self, lab):
        """Ctrl-C in a one-hour cycle's sleep must not make the next
        power-on wait out the hour."""
        from labctl.actuators.runtime import power_cycle_with_bindings

        def interrupted(seconds):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            power_cycle_with_bindings(
                lab.manager, lab.board(), lab.controller, 3600, sleep_fn=interrupted
            )
        assert lab.manager.outlet_pending_off(lab.board().power_plug) == (START, None)
        assert lab.run("power", "on", "board").exit_code == 0
        assert lab.slept == [45.0]

    def test_a_cycle_holds_a_power_on_while_it_runs(self, lab):
        from labctl.actuators.runtime import power_cycle_with_bindings

        seen = []

        def sleep(seconds):
            seen.append(lab.manager.outlet_pending_off(lab.board().power_plug))

        assert power_cycle_with_bindings(
            lab.manager, lab.board(), lab.controller, 120, sleep_fn=sleep
        )
        assert seen == [(START, 120.0)]

    def test_a_cycle_holds_through_its_on(self, lab):
        """The hold ends only after the cycle's on is recorded: a waiter
        reading in between must not take the cycle's off for a plain one."""
        from labctl.actuators.runtime import power_cycle_with_bindings

        plug = lab.board().power_plug
        seen = []
        lab.controller.power_on.side_effect = lambda: (
            seen.append(lab.manager.outlet_pending_off(plug)) or True
        )
        assert power_cycle_with_bindings(
            lab.manager, lab.board(), lab.controller, 120, sleep_fn=lambda s: None
        )
        assert seen == [(START, 120.0)]
        assert lab.manager.outlet_pending_off(plug) is None

    def test_a_cycle_ends_only_its_own_hold(self, lab):
        """A newer cycle's off (another process) keeps its hold when an
        older cycle ends."""
        from labctl.actuators.runtime import power_cycle_with_bindings

        plug = lab.board().power_plug

        def newer_cycle_meanwhile(seconds):
            lab.advance(5)
            lab.manager.record_outlet_switch(plug, "off", off_for=60.0)

        lab.controller.power_on.side_effect = lambda: False  # older cycle's on lost
        power_cycle_with_bindings(
            lab.manager, lab.board(), lab.controller, 3, sleep_fn=newer_cycle_meanwhile
        )
        assert lab.manager.outlet_pending_off(plug) == (
            START + timedelta(seconds=5),
            60.0,
        )

    def test_an_unreadable_switch_record_refuses_cleanly(self, lab, monkeypatch):
        def locked(plug):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(lab.manager, "outlet_pending_off", locked)
        monkeypatch.setattr("labctl.cli.get_manager", lambda *a, **k: lab.manager)
        result = lab.run("power", "on", "board")
        assert result.exit_code == 1
        assert "can't read when 'board''s outlet was last switched off" in (
            result.output
        )
        assert "database is locked" in result.output
        assert _ons(lab) == []

    def test_a_plain_off_clears_a_cycles_off_time(self, lab):
        plug = lab.board().power_plug
        lab.manager.record_outlet_switch(plug, "off", off_for=120.0)
        assert lab.manager.outlet_pending_off(plug) == (START, 120.0)
        lab.advance(1)
        _switch_off(lab)
        assert lab.manager.outlet_pending_off(plug) == (
            START + timedelta(seconds=1),
            None,
        )

    def test_a_cycle_whose_on_failed_leaves_its_off_pending(self, lab):
        from labctl.actuators.runtime import power_cycle_with_bindings

        lab.controller.power_on.side_effect = lambda: False
        assert not power_cycle_with_bindings(
            lab.manager, lab.board(), lab.controller, sleep_fn=lambda s: None
        )
        lab.controller.power_on.side_effect = lambda: True
        lab.advance(5)
        assert lab.run("power", "on", "board").exit_code == 0
        assert lab.slept == [40.0]

    def test_recovery_records_its_off(self, lab, monkeypatch):
        """The recovery composite's off counts like any other: its on
        failed here, so the off is still pending."""
        from labctl.actuators import runtime

        # The real composite, with its relay parts stubbed.
        binding = MagicMock(shape_mode=ShapeMode.LATCH)
        monkeypatch.setattr(
            lab.manager, "get_binding_by_target", lambda *a: binding, raising=False
        )
        monkeypatch.setattr(runtime, "_resolve", lambda m, b: (MagicMock(), None))
        monkeypatch.setattr(
            runtime,
            "probe_actuator",
            lambda a: MagicMock(result=runtime.ProbeResult.OK),
        )
        monkeypatch.setattr(runtime, "actuate_binding", lambda m, b: None)
        lab.controller.power_on.side_effect = lambda: False
        with pytest.raises(runtime.ActuationError, match="power_on failed"):
            runtime.enter_recovery(
                lab.manager, lab.board(), lab.controller, sleep_fn=lambda s: None
            )
        assert lab.manager.outlet_off_pending(lab.board().power_plug) == START

    def test_sdwire_power_guard_off_is_recorded(self, lab):
        """The power-off before an SD card switch goes through
        BoardPower, so it counts."""
        from labctl.sdwire import power_guard

        source = Path(power_guard.__file__).read_text()
        assert "BoardPower(manager, sbc).off()" in source
        assert ".power_off()" not in source

    def test_a_board_sharing_the_outlet_waits_too(self, lab):
        other = lab.manager.create_sbc(name="other", project="test")
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, " 10.0.0.5 ", 1)
        _switch_off(lab)
        lab.advance(5)
        result = lab.run("power", "on", "other")
        assert result.exit_code == 0, result.output
        # other has no stored delay: board's 45 s is the outlet's floor.
        assert lab.slept == [40.0]
        assert "minimum of 'board' (on the same outlet)" in result.output

    def test_another_outlet_on_the_strip_does_not_wait(self, lab):
        other = lab.manager.create_sbc(name="other", project="test")
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.5", 2)
        _switch_off(lab)
        assert lab.run("power", "on", "other").exit_code == 0
        assert lab.slept == []

    def test_a_whole_device_off_holds_every_outlet(self, lab):
        """An index below 1 (rows saved before assignment refused it) is
        the whole device on Tasmota (Power0)."""
        plug = lab.board().power_plug
        whole = MagicMock(plug_type=plug.plug_type, address=plug.address)
        whole.plug_index = 0
        lab.manager.record_outlet_switch(whole, "off")
        assert lab.manager.outlet_off_pending(plug) == START
        # An on of outlet 1 covers outlet 1 only ...
        lab.manager.record_outlet_switch(plug, "on")
        assert lab.manager.outlet_off_pending(plug) is None
        assert lab.manager.outlet_off_pending(whole) == START
        # ... and an on of the whole device covers every outlet.
        lab.manager.record_outlet_switch(whole, "on")
        assert lab.manager.outlet_off_pending(whole) is None


# --- MCP ---


class TestMcp:
    @pytest.fixture(autouse=True)
    def _manager(self, lab):
        with (
            patch("labctl.mcp_server._get_manager", return_value=lab.manager),
            patch("labctl.mcp_server._confirmation_required", return_value=False),
        ):
            yield

    def test_waits_and_says_how_long(self, lab):
        from labctl.mcp_server import power_on

        _switch_off(lab)
        lab.advance(20)
        result = power_on(sbc_name="board")
        assert result.startswith(
            "Power ON: board (waited 25.0s for the 45.0s cycle delay (SBC "
            "minimum) since the outlet was switched off)"
        ), result
        assert lab.slept == [25.0]

    def test_the_hardware_lock_is_free_while_it_waits(self, lab, monkeypatch):
        """Other boards' tools needn't queue behind a power-on's wait."""
        from labctl import mcp_server

        held = []

        def sleep(seconds):
            held.append(mcp_server._HARDWARE_LOCK.locked())
            lab.advance(seconds)

        monkeypatch.setattr("labctl.actuators.runtime.time.sleep", sleep)
        _switch_off(lab)
        result = mcp_server.power_on(sbc_name="board")
        assert result.startswith("Power ON: board (waited 45.0s"), result
        assert held == [False]
        assert not mcp_server._HARDWARE_LOCK.locked()

    def test_sleep_unlocked_outside_a_tool_call_just_sleeps(self, lab):
        from labctl import mcp_server

        mcp_server._sleep_unlocked(2)
        assert lab.slept == [2]
        assert not mcp_server._HARDWARE_LOCK.locked()

    def test_a_claim_lost_during_the_wait_stops_the_power_on(self, lab):
        """The lock is free while it waits, so the board can change hands:
        the claim is checked again before switching (#143)."""
        from labctl import mcp_server

        refusal = '{"error": "claimed_by_other"}'
        answers = iter([None, refusal])
        _switch_off(lab)
        with patch.object(
            mcp_server, "_check_claim", side_effect=lambda *a, **k: next(answers)
        ):
            result = mcp_server.power_on(sbc_name="board")
        assert result == refusal
        assert _ons(lab) == []

    def test_a_plug_changed_during_the_wait_stops_the_power_on(self, lab, monkeypatch):
        from labctl import mcp_server

        def sleep(seconds):
            lab.advance(seconds)
            board = lab.board()
            lab.manager.assign_power_plug(board.id, PlugType.TASMOTA, "10.0.0.9", 1)

        monkeypatch.setattr("labctl.actuators.runtime.time.sleep", sleep)
        _switch_off(lab)
        result = mcp_server.power_on(sbc_name="board")
        assert "power plug changed while this power-on waited" in result
        assert _ons(lab) == []

    def test_the_claim_is_kept_alive_through_the_wait(self, lab):
        from labctl import mcp_server

        keepalive = MagicMock()
        _switch_off(lab)
        with patch.object(mcp_server, "_claim_keepalive", return_value=keepalive):
            assert mcp_server.power_on(sbc_name="board").startswith("Power ON")
        keepalive.__enter__.assert_called_once()
        keepalive.__exit__.assert_called_once()

    def test_no_claim_check_again_without_a_wait(self, lab):
        from labctl import mcp_server

        with patch.object(mcp_server, "_check_claim", return_value=None) as check:
            assert mcp_server.power_on(sbc_name="board").startswith("Power ON")
        assert check.call_count == 1

    def test_no_wait_needs_a_reason(self, lab):
        from labctl.mcp_server import power_on

        for reason in ("", "   "):
            result = power_on(sbc_name="board", no_wait=True, reason=reason)
            assert result.startswith("Error: no_wait needs a reason"), result
            assert "Nothing was switched." in result
        lab.controller.power_on.assert_not_called()

    def test_reason_without_no_wait_is_refused(self, lab):
        from labctl.mcp_server import power_on

        result = power_on(sbc_name="board", reason="why not")
        assert result == "Error: reason goes with no_wait. Nothing was switched."
        lab.controller.power_on.assert_not_called()

    def test_no_wait_with_a_reason(self, lab):
        from labctl.mcp_server import power_on

        _switch_off(lab)
        result = power_on(sbc_name="board", no_wait=True, reason="  strap test  ")
        assert lab.slept == []
        assert "skipped the last 45.0s" in result
        assert result.endswith("since the outlet was switched off: strap test)")
        ((_, _, details),) = lab.power_on_events()
        assert details["no_wait_reason"] == "strap test"
        assert details["wait_skipped_seconds"] == 45.0

    def test_no_wait_with_nothing_pending_still_records_the_reason(self, lab):
        from labctl.mcp_server import power_on

        assert power_on(sbc_name="board", no_wait=True, reason="r") == (
            "Power ON: board"
        )
        ((_, _, details),) = lab.power_on_events()
        assert details == {
            "no_wait": True,
            "wait_skipped_seconds": 0.0,
            "no_wait_reason": "r",
        }

    def test_no_wait_is_strict_over_mcp(self):
        """D023: the SDK refuses a non-boolean (a test enforces the rule
        for every tool; this one is listed there)."""
        import inspect

        from pydantic import StrictBool

        from labctl.mcp_server import power_on

        params = inspect.signature(power_on).parameters
        assert params["no_wait"].annotation is StrictBool
        assert params["reason"].annotation is str


# --- REST ---


@pytest.fixture
def client(lab, monkeypatch):
    from labctl.web.app import create_app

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


class TestRest:
    def _on(self, client, **body):
        return client.post("/api/sbcs/board/power", json={"action": "on", **body})

    def test_waits_and_reports_it(self, lab, client):
        _switch_off(lab)
        lab.advance(30)
        resp = self._on(client)
        assert resp.status_code == 200, resp.get_json()
        body = resp.get_json()
        assert body["wait_seconds"] == 15.0
        assert body["delay_seconds"] == 45.0
        assert body["delay_source"] == "SBC minimum"
        assert "wait_skipped_seconds" not in body
        assert lab.slept == [15.0]

    def test_nothing_pending(self, lab, client):
        body = self._on(client).get_json()
        assert body["wait_seconds"] == 0.0
        assert "delay_seconds" not in body

    def test_no_wait_with_a_reason(self, lab, client):
        _switch_off(lab)
        resp = self._on(client, no_wait=True, reason="ci smoke test")
        assert resp.status_code == 200, resp.get_json()
        body = resp.get_json()
        assert body["wait_seconds"] == 0.0
        assert body["wait_skipped_seconds"] == 45.0
        assert lab.slept == []
        ((_, _, details),) = lab.power_on_events()
        assert details["no_wait_reason"] == "ci smoke test"

    @pytest.mark.parametrize(
        "body, error",
        [
            ({"no_wait": True}, "no_wait needs a reason"),
            ({"no_wait": True, "reason": "  "}, "no_wait needs a reason"),
            ({"no_wait": "yes", "reason": "r"}, "no_wait must be true or false"),
            ({"no_wait": 1, "reason": "r"}, "no_wait must be true or false"),
            ({"no_wait": True, "reason": 5}, "reason must be a string"),
            ({"reason": "r"}, "reason goes with no_wait"),
        ],
    )
    def test_refused(self, lab, client, body, error):
        resp = self._on(client, **body)
        assert resp.status_code == 400
        assert error in resp.get_json()["error"]
        lab.controller.power_on.assert_not_called()

    @pytest.mark.parametrize("action", ["off", "cycle"])
    def test_no_wait_only_goes_with_on(self, lab, client, action):
        resp = client.post(
            "/api/sbcs/board/power",
            json={"action": action, "no_wait": True, "reason": "r"},
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "no_wait and reason go with action on"
        lab.controller.power_off.assert_not_called()

    def test_a_claim_taken_during_the_wait_is_refused(self, lab, client, monkeypatch):
        _claimed_while_waiting(lab, monkeypatch)
        _switch_off(lab)
        resp = self._on(client)
        assert resp.status_code == 409, resp.get_json()
        assert "other-agent" in json.dumps(resp.get_json())
        assert _ons(lab) == []

    def test_web_view_refuses_a_claim_taken_during_the_wait(
        self, lab, client, monkeypatch
    ):
        _claimed_while_waiting(lab, monkeypatch)
        _switch_off(lab)
        client.post("/sbc/board/power/on")
        assert _ons(lab) == []

    def test_web_view_power_on_waits(self, lab, client):
        """The frozen page needs no change: it goes through the same code."""
        _switch_off(lab)
        resp = client.post("/sbc/board/power/on")
        assert resp.status_code == 302
        assert lab.slept == [45.0]
