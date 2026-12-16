"""Custody robustness (#98, #101): the card history across SDWire
assignments, and activity rows whose stored time can't be read."""

import json

import pytest

from labctl.core import audit, timeutil
from tests.unit.test_custody import (  # noqa: F401 (manager: a fixture)
    MCP_A,
    MCP_B,
    _act,
    _claim,
    _custody,
    _release,
    manager,
)


@pytest.fixture(autouse=True)
def _reset_audit_context():
    audit.set_context("internal", "internal")
    yield
    audit.set_context("internal", "internal")


class TestCardHistoryAcrossAssignments:
    """#98: a board's card events count since it got the SDWire it has;
    assigning it the same one again doesn't hide them."""

    @pytest.fixture(params=["recorded", "old rows"])
    def step(self, request, manager, clock):  # noqa: F811
        """Assign ("pi-1", "A") or unassign ("pi-1", None), a second apart;
        with "old rows", as rows from before #98 were recorded (free text,
        no previous_device_id)."""
        devices = {
            name: manager.create_sdwire_device(name=name, serial_number=name)
            for name in ("A", "B")
        }

        def step(sbc, device):
            sbc_id = manager.get_sbc_by_name(sbc).id
            clock.advance(1)
            if device is None:
                manager.unassign_sdwire(sbc_id)
            else:
                manager.assign_sdwire(sbc_id, devices[device].id)
            if request.param == "old rows":
                manager.db.execute_modify(
                    "UPDATE audit_log SET details = ?"
                    " WHERE entity_type = 'sdwire' AND action = 'assign'",
                    (json.dumps({"message": "Assigned"}),),
                )
            clock.advance(1)

        return step

    @staticmethod
    def _observed(m, sbc="pi-1"):
        observed = m.observed_state(m.get_sbc_by_name(sbc))
        flashed = observed["image_flashed"]
        return observed["sdwire"]["position"], flashed and flashed["image"]

    def test_same_device_again_keeps_the_release_state(
        self, manager, clock, step  # noqa: F811
    ):
        step("pi-1", "A")
        _claim(manager)
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "flash_image", image="x.img")
        step("pi-1", "A")
        step("pi-1", "A")
        observed = _release(manager).release_observed
        assert observed["sdwire"]["position"] == "host"
        assert observed["sdwire"]["at"] is not None
        assert observed["image_flashed"]["image"] == "x.img"

    def test_another_device_starts_anew(self, manager, step):  # noqa: F811
        step("pi-1", "A")
        _act(manager, "pi-1", MCP_A, "flash_image", image="on-a.img")
        step("pi-1", "B")
        assert self._observed(manager) == (None, None)
        step("pi-1", "B")  # a repeat reaches back only to when B was given
        assert self._observed(manager) == (None, None)
        _act(manager, "pi-1", MCP_A, "flash_image", image="on-b.img")
        step("pi-1", "B")
        assert self._observed(manager) == ("host", "on-b.img")
        step("pi-1", "A")  # back to A: B's events are another card's
        assert self._observed(manager) == (None, None)

    def test_assignment_missing_from_the_log(self, manager, step):  # noqa: F811
        """Recording is best effort: B's assignment may not be on record.
        The repeat is then the first sign of B."""
        step("pi-1", "A")
        _act(manager, "pi-1", MCP_A, "flash_image", image="on-a.img")
        step("pi-1", "B")
        manager.db.execute_modify(
            "DELETE FROM audit_log WHERE id ="
            " (SELECT MAX(id) FROM audit_log WHERE entity_type = 'sdwire')"
        )
        step("pi-1", "B")
        assert self._observed(manager) == (None, None)
        _act(manager, "pi-1", MCP_A, "flash_image", image="on-b.img")
        step("pi-1", "B")
        assert self._observed(manager) == ("host", "on-b.img")

    def test_assign_unassign_assign(self, manager, step):  # noqa: F811
        step("pi-1", "A")
        _act(manager, "pi-1", MCP_A, "flash_image", image="x.img")
        step("pi-1", None)
        step("pi-1", "A")
        assert self._observed(manager) == (None, None)
        _act(manager, "pi-1", MCP_A, "sdwire_to_dut")
        step("pi-1", "A")
        assert self._observed(manager) == ("dut", None)

    def test_sharing_board_counts_since_it_got_the_device(
        self, manager, clock, step  # noqa: F811
    ):
        step("pi-1", "A")
        step("pi-2", "B")
        _act(manager, "pi-1", MCP_A, "flash_image", image="mine.img")
        clock.advance(1)
        _act(manager, "pi-2", MCP_B, "sdwire_to_dut")  # moves B's card
        step("pi-2", "A")
        assert self._observed(manager) == ("host", "mine.img")
        _act(manager, "pi-2", MCP_B, "flash_image", image="theirs.img")
        step("pi-2", "A")  # nor does a sharer's repeat hide its events
        assert self._observed(manager) == ("host", "theirs.img")
        assert self._observed(manager, "pi-2") == ("host", "theirs.img")

    def test_renamed_board(self, manager, step):  # noqa: F811
        """Assignments under the board's old name still count."""
        step("pi-1", "A")
        _act(manager, "pi-1", MCP_A, "flash_image", image="on-a.img")
        step("pi-1", "B")
        manager.update_sbc(manager.get_sbc_by_name("pi-1").id, name="new")
        assert self._observed(manager, "new") == (None, None)
        step("new", "B")
        assert self._observed(manager, "new") == (None, None)
        _act(manager, "new", MCP_A, "flash_image", image="on-b.img")
        manager.update_sbc(manager.get_sbc_by_name("new").id, name="newer")
        step("newer", "B")
        assert self._observed(manager, "newer") == ("host", "on-b.img")

    @pytest.mark.parametrize("old_rows", [False, True])
    def test_old_name_taken_after_a_flash(self, manager, old_rows):  # noqa: F811
        """Another board's assignment under the old name is no cutoff, also
        when its row doesn't say whose it is (before sbc_id)."""
        a, b = (
            manager.create_sdwire_device(name=n, serial_number=n) for n in ("A", "B")
        )
        sbc = manager.get_sbc_by_name("pi-1")
        manager.assign_sdwire(sbc.id, a.id)
        manager.update_sbc(sbc.id, name="new")
        _act(manager, "new", MCP_A, "flash_image", image="on-a.img")
        other = manager.create_sbc(name="pi-1")
        manager.assign_sdwire(other.id, b.id)
        if old_rows:
            manager.db.execute_modify(
                "UPDATE audit_log SET details = ? WHERE entity_type = 'sdwire'",
                (json.dumps({"message": "Assigned"}),),
            )
        assert self._observed(manager, "new") == ("host", "on-a.img")
        assert self._observed(manager, "pi-1") == (None, None)

    def test_another_board_with_the_old_name(self, manager):  # noqa: F811
        a, b = (
            manager.create_sdwire_device(name=n, serial_number=n) for n in ("A", "B")
        )
        sbc = manager.get_sbc_by_name("pi-1")
        manager.assign_sdwire(sbc.id, b.id)
        _act(manager, "pi-1", MCP_A, "flash_image", image="on-b.img")
        manager.assign_sdwire(sbc.id, a.id)
        manager.update_sbc(sbc.id, name="new")
        other = manager.create_sbc(name="pi-1")
        manager.assign_sdwire(other.id, b.id)
        manager.unassign_sdwire(other.id)
        assert self._observed(manager, "new") == (None, None)

    @pytest.mark.parametrize("bad", ["x", "9999-12-31T23:59:59-05:00"])
    def test_unreadable_assignment_time(self, manager, step, bad):  # noqa: F811
        step("pi-1", "B")
        _act(manager, "pi-1", MCP_A, "flash_image", image="on-b.img")
        step("pi-1", "A")
        manager.db.execute_modify(
            "UPDATE audit_log SET logged_at = ? WHERE entity_type = 'sdwire'", (bad,)
        )
        assert self._observed(manager) == (None, None)
        _act(manager, "pi-1", MCP_A, "flash_image", image="on-a.img")
        assert self._observed(manager) == ("host", "on-a.img")

    def test_repeat_is_recorded_with_the_previous_device(self, manager):  # noqa: F811
        """Every assignment has its row, and custody counts it."""
        sbc = manager.get_sbc_by_name("pi-1")
        sw = manager.create_sdwire_device(name="A", serial_number="A")
        for _ in range(2):
            manager.assign_sdwire(sbc.id, sw.id)
        rows = manager.db.execute(
            "SELECT entity_id, details FROM audit_log"
            " WHERE action = 'assign' AND entity_type = 'sdwire' ORDER BY id"
        )
        assert [r["entity_id"] for r in rows] == [sw.id, sw.id]
        details = [json.loads(r["details"]) for r in rows]
        assert [d["previous_device_id"] for d in details] == [None, sw.id]
        assert details[1]["message"].endswith("to pi-1 (it already had it)")
        (entry,) = _custody(manager, "me", full=True)["actions_since"]
        assert entry["counts"] == {"sdwire_assign": 2}

    def test_repeat_whose_first_assignment_was_pruned(
        self, manager, clock  # noqa: F811
    ):
        sbc = manager.get_sbc_by_name("pi-1")
        sw = manager.create_sdwire_device(name="A", serial_number="A")
        manager.assign_sdwire(sbc.id, sw.id)
        clock.advance(40 * 86400)
        _act(manager, "pi-1", MCP_A, "flash_image", image="x.img")
        assert audit.prune_old_events(manager.db) > 0
        clock.advance(1)
        manager.assign_sdwire(sbc.id, sw.id)
        assert self._observed(manager) == ("host", "x.img")


class TestUnreadableActivityTime:
    """#101: an activity row whose stored time can't be read counts as
    activity at an unknown time; nothing raises."""

    @pytest.fixture(params=["not a time", "9999-12-31T23:59:59.999999-05:00"])
    def released(self, request, manager, clock):  # noqa: F811
        """pi-1 released by "me" and now held by another, with one good and
        one unreadable row since."""
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(5)
        _act(manager, "pi-1", "cli:eve", "power_off")
        clock.advance(5)
        _claim(manager, session=MCP_B, custody="other")
        clock.advance(5)
        _act(manager, "pi-1", MCP_B, "power_cycle")
        manager.db.execute_modify(
            "UPDATE audit_log SET logged_at = ? WHERE action = 'power_cycle'",
            (request.param,),
        )
        return manager

    @pytest.mark.parametrize("holding", [True, False])
    def test_counted_apart(self, released, clock, holding):
        if not holding:
            _release(released, session=MCP_B)
            clock.advance(5)
        block = _custody(released, "me", full=True)
        assert block["activity_since_your_release"] is True
        assert block["actions_since"] == [
            {"actor": "cli:eve", "counts": {"power_off": 1}},
            {"actor": MCP_B, "counts": {"power_cycle": 1}},
        ]
        gap, unknown = block["actions_by_period"]
        assert "time_unknown" not in gap
        assert gap["actions"][0]["actor"] == "cli:eve"
        assert unknown == {
            "from": block["baseline"],
            "to": None,
            "during": False,
            "time_unknown": True,
            "actions": [{"actor": MCP_B, "counts": {"power_cycle": 1}}],
        }

    def test_compact_and_bounded_blocks(self, released):
        compact = _custody(released, "me")
        assert MCP_B in [a["actor"] for a in compact["actions_since"]]
        _release(released, session=MCP_B)
        _claim(released, session=MCP_B, custody="third")
        block = released.get_custody(
            "pi-1", None, full=True, board_history=True, max_holders=1
        )
        assert block["holders_omitted"] == 2
        assert block["actions_by_period"][-1]["time_unknown"] is True

    def test_the_callers_own_row_counts_too(self, manager, clock):  # noqa: F811
        """labctl can't tell that it was under the caller's claim."""
        _claim(manager, custody="me")
        _act(manager, "pi-1", MCP_A, "power_off")
        clock.advance(5)
        _release(manager)
        clock.advance(5)
        assert _custody(manager, "me")["activity_since_your_release"] is False
        manager.db.execute_modify(
            "UPDATE audit_log SET logged_at = 'x' WHERE action = 'power_off'"
        )
        assert _custody(manager, "me")["activity_since_your_release"] is True

    def test_release_survives(self, manager):  # noqa: F811
        """No time in the log can be read: an action and a reading that
        differ can't be ordered. A damaged row hides no later action."""
        for bad in ("x", "9999-12-31T23:59:59-05:00", "2026-13-45 00:00:00"):
            _claim(manager)
            _act(manager, "pi-1", MCP_A, "power_off")
            manager.db.execute_modify("UPDATE audit_log SET logged_at = ?", (bad,))
            manager.update_power_observation(manager.get_sbc_by_name("pi-1").id, "on")
            power = _release(manager).release_observed["power"]
            assert power == {"state": "unknown", "at": None, "source": "action"}
        for bad in ("x", "2999-13-45 00:00:00"):
            _act(manager, "pi-1", MCP_A, "power_off")
            manager.db.execute_modify("UPDATE audit_log SET logged_at = ?", (bad,))
            _act(manager, "pi-1", MCP_A, "power_on")
            power = manager._observed_power(manager.get_sbc_by_name("pi-1"))
            assert power["state"] == "on" and power["at"] is not None

    @pytest.mark.parametrize("bad", ["x", "2026-13-45 00:00:00", "2099-02-31 10:00:00"])
    def test_release_state_when_the_latest_time_is_damaged(
        self, manager, clock, bad  # noqa: F811
    ):
        """The latest action still gives the state, at an unknown time; the
        older ones aren't passed off as the latest."""
        device = manager.create_sdwire_device(name="A", serial_number="A")
        sbc_id = manager.get_sbc_by_name("pi-1").id
        manager.assign_sdwire(sbc_id, device.id)
        manager.update_power_observation(sbc_id, "on")
        clock.advance(5)
        for action in ("power_on", "sdwire_to_host", "power_off", "sdwire_to_dut"):
            _act(manager, "pi-1", MCP_A, action)
            clock.advance(1)
        manager.db.execute_modify(
            "UPDATE audit_log SET logged_at = ?"
            " WHERE action IN ('power_off', 'sdwire_to_dut')",
            (bad,),
        )
        observed = manager.observed_state(manager.get_sbc_by_name("pi-1"))
        power = {"state": "off", "at": None, "source": "action"}
        assert observed["power"] == power
        assert observed["sdwire"] == {"device": "A", "position": "dut", "at": None}

        def power_with_reading_now(state):
            manager.db.execute_modify(
                "UPDATE sbcs SET last_power_state = ?, last_power_at = ?",
                (state, timeutil.to_db(clock.now)),
            )
            return manager._observed_power(manager.get_sbc_by_name("pi-1"))

        # A reading that may be from before or after the action.
        assert power_with_reading_now("off") == power
        assert power_with_reading_now("on") == {**power, "state": "unknown"}
        # Later activity shows the action was before the next reading.
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "serial_send")
        clock.advance(1)
        later = power_with_reading_now("on")
        assert (later["state"], later["source"]) == ("on", "monitor")
