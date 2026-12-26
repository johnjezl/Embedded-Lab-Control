"""Custody across a board rename (#96): what was recorded under the old
name still counts on the board, and not on a board that took the name."""

import json

import pytest

from labctl.core import audit, timeutil
from labctl.core.models import AddressType, ChannelState, PlugType, PortType
from tests.unit import test_custody
from tests.unit.test_custody import (  # noqa: F401 (manager: a fixture)
    MCP_A,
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


def _bind(m, sbc, record="r", index=1, purpose="reset"):
    return test_custody.TestSharedHardware._bind(None, m, sbc, record, index, purpose)


def _press(m, binding_id, action="press"):
    """A relay verb on the binding, recorded as the runtime does."""
    from labctl.actuators.runtime import _audit_actuator_event

    binding = m.get_binding(binding_id)
    actuator = m.get_actuator_by_name(binding.actuator_name)
    (channel,) = [c for c in actuator.channels if c.id == binding.actuator_channel_id]
    _audit_actuator_event(
        m, action, binding, actuator, channel, ChannelState.CLOSED, ok=True
    )


def _rename(m, old, new):
    m.update_sbc(m.get_sbc_by_name(old).id, name=new)


def _eve(m, sbc):
    """The counts of cli:eve's actions in "me"'s custody of ``sbc``."""
    counts = {}
    for entry in _custody(m, "me", sbc=sbc, full=True)["actions_since"]:
        if entry["actor"] == "cli:eve":
            for label, n in entry["counts"].items():
                counts[label] = counts.get(label, 0) + n
    return counts


@pytest.fixture
def released(manager, clock):  # noqa: F811
    """pi-1 with one of everything, released by "me"; then a second later."""
    sbc = manager.get_sbc_by_name("pi-1")
    manager.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.5", 1)
    manager.set_network_address(sbc.id, AddressType.WIFI, "10.0.1.1")
    manager.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/lab/c", tcp_port=4100)
    sw = manager.create_sdwire_device(name="sw", serial_number="sn")
    manager.assign_sdwire(sbc.id, sw.id)
    _bind(manager, "pi-1")
    _claim(manager, custody="me")
    clock.advance(1)
    _release(manager)
    clock.advance(1)
    return manager


class TestActivityUnderTheOldName:
    def test_the_issues_repro(self, released, clock):
        """Y presses reset and reassigns the plug; then the board is
        renamed: both count."""
        sbc = released.get_sbc_by_name("pi-1")
        (binding,) = released.list_bindings(sbc_id=sbc.id)
        with audit.activity_context("cli:eve", "cli"):
            _press(released, binding.id)
            released.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.9", 2)
        clock.advance(1)
        before = _eve(released, "pi-1")
        assert before == {"press": 1, "assign_power_plug": 1}
        _rename(released, "pi-1", "new")
        assert _eve(released, "new") == before

    def test_every_configuration_change(self, released, clock):
        """Assigned, set and removed: each counts once after a rename,
        and again after a second one."""
        m = released
        sbc = m.get_sbc_by_name("pi-1")
        sw = m.get_sdwire_device_by_name("sw")
        (binding,) = m.list_bindings(sbc_id=sbc.id)
        with audit.activity_context("cli:eve", "cli"):
            m.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.9", 2)
            m.remove_power_plug(sbc.id)
            m.set_network_address(sbc.id, AddressType.WIFI, "10.0.1.2")
            m.remove_network_address(sbc.id, AddressType.WIFI)
            m.assign_sdwire(sbc.id, sw.id)
            m.unassign_sdwire(sbc.id)
            m.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/lab/d", tcp_port=4100)
            m.remove_serial_port(sbc.id, PortType.CONSOLE)
            _press(m, binding.id)
            m.delete_binding(binding.id)
            again = _bind(m, "pi-1", purpose="boot")
            m.delete_actuator(m.get_actuator_by_name("r").id)
        assert m.get_binding(again.id) is None
        clock.advance(1)
        expected = {
            "assign_power_plug": 1,
            "remove_power_plug": 1,
            "set_network_address": 1,
            "remove_network_address": 1,
            "sdwire_assign": 1,
            "sdwire_unassign": 1,
            "assign_serial_port": 1,
            "remove_serial_port": 1,
            "press": 1,
            "bind": 1,
            "unbind": 2,
        }
        assert _eve(m, "pi-1") == expected
        for old, new in (("pi-1", "new"), ("new", "newer")):
            _rename(m, old, new)
            assert _eve(m, new) == expected

    def test_a_board_that_took_the_name_does_not_count_it(self, released, clock):
        """The rows belong to the board, not to its name."""
        m = released
        sbc = m.get_sbc_by_name("pi-1")
        (binding,) = m.list_bindings(sbc_id=sbc.id)
        _rename(m, "pi-2", "other")
        with audit.activity_context("cli:eve", "cli"):
            m.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.9", 2)
            m.remove_serial_port(sbc.id, PortType.CONSOLE)
            _press(m, binding.id)
            m.delete_binding(binding.id)
        clock.advance(1)
        _rename(m, "pi-1", "new")
        _rename(m, "other", "pi-1")
        assert sum(_eve(m, "new").values()) == 4
        assert _eve(m, "pi-1") == {}

    def test_rows_from_before_the_id_match_by_name(self, released, clock):
        """Rows logged before the board id was recorded: by name."""
        m = released
        sbc = m.get_sbc_by_name("pi-1")
        with audit.activity_context("cli:eve", "cli"):
            m.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.9", 2)
            m.set_network_address(sbc.id, AddressType.WIFI, "10.0.1.2")
            m.remove_serial_port(sbc.id, PortType.CONSOLE)
        for details in (json.dumps({"message": "old"}), "plain text", None):
            m.db.execute_modify(
                "UPDATE audit_log SET details = ? WHERE actor = 'cli:eve'", (details,)
            )
            assert _eve(m, "pi-1") == {
                "assign_power_plug": 1,
                "set_network_address": 1,
                "remove_serial_port": 1,
            }

    def test_renamed_boards_own_strap_still_does_not_count(self, released, clock):
        """A pre_power strap is part of the board's power action, also when
        recorded under the old name, or its binding is gone."""
        m = released
        sbc = m.get_sbc_by_name("pi-1")
        (binding,) = m.list_bindings(sbc_id=sbc.id)
        with audit.activity_context("cli:eve", "cli"):
            _press(m, binding.id, action="pre_power_apply")
        clock.advance(1)
        _rename(m, "pi-1", "new")
        assert _eve(m, "new") == {}
        m.delete_binding(binding.id)
        assert _eve(m, "new") == {}

    def test_sharers_strap_counts_after_the_board_took_its_name(
        self, manager, clock  # noqa: F811
    ):
        """pi-2's strap drove the shared channel. pi-2 is renamed and pi-1
        takes its name: the strap is still pi-2's, by its binding."""
        _bind(manager, "pi-1", "relay-a")
        theirs = _bind(manager, "pi-2", "relay-b")
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        with audit.activity_context("cli:eve", "cli"):
            _press(manager, theirs.id, action="pre_power_apply")
        clock.advance(1)
        assert _eve(manager, "pi-1") == {"pre_power_apply": 1}
        _rename(manager, "pi-2", "other")
        _rename(manager, "pi-1", "pi-2")
        assert _eve(manager, "pi-2") == {"pre_power_apply": 1}

    def test_renamed_sharers_relay_verb_counts_once(self, manager, clock):  # noqa: F811
        """pi-2 presses the shared channel, then is renamed: its own row
        (by the binding's id) and pi-1's echo are one action."""
        _bind(manager, "pi-1", "relay-a")
        theirs = _bind(manager, "pi-2", "relay-b")
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        with audit.activity_context("cli:eve", "cli"):
            _press(manager, theirs.id)
        clock.advance(1)
        assert _eve(manager, "pi-1") == {"press": 1}
        _rename(manager, "pi-2", "pi-2b")
        assert _eve(manager, "pi-1") == {"press": 1}
        manager.delete_binding(theirs.id)
        assert _eve(manager, "pi-1") == {"press": 1}


class TestCardPositionAfterARename:
    """The recorded card position counts only since the board got its
    SDWire, whatever the board was called then."""

    @staticmethod
    def _position(m, sbc):
        observed = m.observed_state(m.get_sbc_by_name(sbc))
        return observed["sdwire"]["position"]

    def test_the_issues_repro(self, manager, clock):  # noqa: F811
        _act(manager, "pi-1", MCP_A, "sdwire_to_dut")  # another SDWire
        clock.advance(1)
        _rename(manager, "pi-1", "new")
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        manager.assign_sdwire(manager.get_sbc_by_name("new").id, sw.id)
        assert self._position(manager, "new") is None

    @pytest.mark.parametrize("bad", [None, "x", "2026-13-45 00:00:00"])
    def test_assignment_not_on_record(self, manager, clock, bad):  # noqa: F811
        """Recording is best effort. Without the assignment's row, the
        sdwire_assignments row's creation time is the cutoff, also with a
        damaged row (#101) in the log."""
        _act(manager, "pi-1", MCP_A, "sdwire_to_dut")  # another SDWire
        clock.advance(5)
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        manager.assign_sdwire(manager.get_sbc_by_name("pi-1").id, sw.id)
        manager.db.execute_modify("DELETE FROM audit_log WHERE entity_type = 'sdwire'")
        manager.db.execute_modify(
            "UPDATE sdwire_assignments SET created_at = ?",
            (timeutil.to_db_s(timeutil.now()),),
        )
        if bad:
            manager.db.execute_modify(
                "UPDATE audit_log SET logged_at = ?"
                " WHERE entity_type = 'sdwire_device'",
                (bad,),
            )
        assert self._position(manager, "pi-1") is None
        clock.advance(5)
        _act(manager, "pi-1", MCP_A, "sdwire_to_host")
        assert self._position(manager, "pi-1") == "host"

    def test_assignment_under_a_name_no_other_row_has(
        self, manager, clock  # noqa: F811
    ):
        """An idle board whose earlier rows were pruned: its assignment row
        is found by the board's id, not by a name it is known to have had,
        so a switch right after it counts, and one before it doesn't."""
        sbc = manager.get_sbc_by_name("pi-1")
        _act(manager, "pi-1", MCP_A, "sdwire_to_dut")
        manager.db.execute_modify(
            "UPDATE audit_log SET entity_name = 'x' WHERE entity_id = ?", (sbc.id,)
        )
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        manager.assign_sdwire(sbc.id, sw.id)
        _rename(manager, "pi-1", "new")
        assert self._position(manager, "new") is None
        _act(manager, "new", MCP_A, "sdwire_to_dut")
        assert self._position(manager, "new") == "dut"

    @pytest.mark.parametrize("first_on_record", [True, False])
    def test_reassignment_not_on_record(
        self, manager, clock, first_on_record  # noqa: F811
    ):
        """The board had X, and is given Y, which isn't recorded: X's
        position isn't Y's. The assignment's time is Y's; giving it Y again
        doesn't change it."""
        x, y = (
            manager.create_sdwire_device(name=n, serial_number=n) for n in ("X", "Y")
        )
        sbc = manager.get_sbc_by_name("pi-1")
        manager.assign_sdwire(sbc.id, x.id)
        old = "2020-01-01 00:00:00"
        manager.db.execute_modify(
            "UPDATE sdwire_assignments SET created_at = ?", (old,)
        )
        manager.assign_sdwire(sbc.id, x.id)

        def created():
            return manager.db.execute_one("SELECT created_at FROM sdwire_assignments")[
                0
            ]

        assert created() == old
        _act(manager, "pi-1", MCP_A, "sdwire_to_dut")
        assert self._position(manager, "pi-1") == "dut"
        last = manager.db.execute_one("SELECT MAX(id) FROM audit_log")[0]
        manager.assign_sdwire(sbc.id, y.id)
        assert created() > old
        manager.db.execute_modify(
            "DELETE FROM audit_log WHERE entity_type = 'sdwire' AND id > ?",
            (last if first_on_record else 0,),
        )
        assert self._position(manager, "pi-1") is None

    @pytest.mark.parametrize(
        "moved, to_the_second, position",
        [
            ("before", False, None),
            ("just before", False, None),  # the same millisecond
            ("after", False, "dut"),
            ("before", True, None),
        ],
    )
    def test_moved_in_the_second_of_the_assignment(
        self, manager, clock, moved, to_the_second, position  # noqa: F811
    ):
        """A move earlier in it, of the old card, isn't taken for the new
        card's position; a later one is the new card's. A creation time from
        before #96 is to the second, and can't tell: unknown."""
        clock.advance(1 - clock.now.microsecond / 1e6 + 0.1)  # hh:mm:ss.1
        if moved != "after":
            _act(manager, "pi-1", MCP_A, "sdwire_to_dut")
            clock.advance(0.6 if moved == "before" else 0)
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        manager.assign_sdwire(manager.get_sbc_by_name("pi-1").id, sw.id)
        if moved == "after":
            clock.advance(0.6)
            _act(manager, "pi-1", MCP_A, "sdwire_to_dut")
        manager.db.execute_modify("DELETE FROM audit_log WHERE entity_type = 'sdwire'")
        if to_the_second:
            manager.db.execute_modify(
                "UPDATE sdwire_assignments SET created_at = ?",
                (timeutil.to_db_s(timeutil.now()),),
            )
        assert self._position(manager, "pi-1") == position
