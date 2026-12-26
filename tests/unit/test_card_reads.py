"""sdwire_hash and sdwire_cat let go of the hardware lock while they read
(#91, D035): other boards' calls go on, the read board and those sharing
its SDWire or plug are refused, and the card always goes back."""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from labctl import mcp_server
from labctl.core.config import load_config
from labctl.core.manager import get_manager
from labctl.core.models import PlugType
from labctl.power.base import PowerState

LOCK = mcp_server._HARDWARE_LOCK


def _until(condition, seconds=10.0):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.005)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """``pi`` is off, with its card on the board; ``twin-plug`` and
    ``twin-card`` share its outlet and its SDWire, ``other`` nothing. A read
    of pi's card lasts until ``finish`` is set, or ``check()`` raises."""
    db, config = tmp_path / "l.db", tmp_path / "c.yaml"
    config.write_text(
        f"database_path: {db}\nclaims:\n  enabled: true\n"
        "mcp:\n  confirm_destructive: false\n"
    )
    manager = get_manager(db)
    outlets = {"pi": 1, "twin-plug": 1, "twin-card": 2, "other": 3}
    for name, outlet in outlets.items():
        sbc = manager.create_sbc(name=name, project="t")
        manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.9", outlet)
    device = manager.create_sdwire_device(name="sdw", serial_number="sn")
    for name in ("pi", "twin-card"):
        manager.assign_sdwire(manager.get_sbc_by_name(name).id, device.id)

    lab = SimpleNamespace(
        manager=manager,
        steps=[],
        reading=threading.Event(),
        finish=threading.Event(),
        error=None,
        unlocked=[],
        ctrl=MagicMock(),
    )

    def switch(side):
        lab.steps.append(side)
        lab.unlocked += [] if LOCK.locked() else [side]

    def read(check=lambda: None, **kwargs):
        lab.reading.set()
        while not lab.finish.is_set():
            check()
            time.sleep(0.005)
        if lab.error:
            raise lab.error
        return {"digest": "00"}

    lab.ctrl.card_on_host.return_value = False
    lab.ctrl.switch_to_host.side_effect = lambda: switch("host")
    lab.ctrl.switch_to_dut.side_effect = lambda: switch("dut")
    lab.ctrl.hash_file.side_effect = lab.ctrl.read_file.side_effect = read
    lab.plug = MagicMock()
    lab.plug.get_state.return_value = PowerState.OFF
    lab.plug.power_off.return_value = lab.plug.power_on.return_value = True
    monkeypatch.setattr(mcp_server, "_get_manager", lambda: manager)
    monkeypatch.setattr(mcp_server, "_get_config", lambda: load_config(config))
    threads = []

    def start(call, *args):
        result = SimpleNamespace(text=None)

        def run():
            result.text = call(*args)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        threads.append(thread)

        def join():
            thread.join(10)
            assert not thread.is_alive()
            return json.loads(result.text)

        return join

    lab.start = start
    with (
        patch("labctl.sdwire.SDWireController", return_value=lab.ctrl),
        patch("labctl.power.base.PowerController.from_plug", return_value=lab.plug),
    ):
        yield lab
        lab.finish.set()
        for thread in threads:
            thread.join(10)
    assert not LOCK.locked() and not mcp_server._CARD_READS.running()


READS = {
    "hash": (mcp_server.sdwire_hash, "pi", 1, "/f"),
    "cat": (mcp_server.sdwire_cat, "pi", 1, "/f"),
}


@pytest.fixture(params=sorted(READS))
def reading(request, lab):
    """A read in progress; call it for its result."""
    join = lab.start(*READS[request.param])
    assert lab.reading.wait(10)
    return join


def test_other_boards_go_on(lab, reading):
    assert "OFF" in mcp_server.power_off(sbc_name="other")
    assert lab.steps == ["host"]  # still reading
    lab.finish.set()
    assert reading()["digest"] == "00"
    assert lab.steps == ["host", "dut"]
    assert lab.unlocked == []  # both switches under the lock


@pytest.mark.parametrize("board", ["pi", "twin-plug", "twin-card"])
@pytest.mark.parametrize(
    "call",
    [
        mcp_server.power_on,
        mcp_server.power_off,
        mcp_server.power_cycle,
        mcp_server.sdwire_to_dut,
        mcp_server.sdwire_to_host,
        lambda sbc_name: mcp_server.sdwire_hash(sbc_name, 1, "/g"),
    ],
)
def test_the_board_and_its_sharers_are_refused(lab, board, call):
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    refused = json.loads(call(sbc_name=board))
    assert refused["error"] == "board_busy" and refused["sbc_name"] == board
    assert "sdwire_hash is reading the SD card of 'pi'" in refused["message"]
    assert ("shares" in refused["message"]) is (board != "pi")
    lab.plug.power_on.assert_not_called()
    lab.plug.power_off.assert_not_called()
    lab.finish.set()
    assert "error" not in join()
    assert lab.steps == ["host", "dut"]
    assert "board_busy" not in mcp_server.power_off(sbc_name=board)


def test_a_card_read_in_place_is_reserved_too(lab):
    lab.ctrl.card_on_host.return_value = True
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    assert "board_busy" in mcp_server.sdwire_to_dut(sbc_name="pi")
    lab.finish.set()
    assert join()["digest"] == "00" and lab.steps == []


def test_failed_read_hands_the_card_back(lab, reading):
    lab.error = OSError(5, "Input/output error")
    lab.finish.set()
    assert reading()["error"] == "read_failed"
    assert lab.steps == ["host", "dut"] and lab.unlocked == []


def test_server_told_to_stop_ends_the_hash_and_hands_the_card_back(lab):
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    mcp_server._end_boot_tests()  # what every way out calls; returns when safe
    assert lab.steps == ["host", "dut"]
    result = join()
    assert result["error"] == "read_failed" and "shutting down" in result["message"]


def test_exit_signal_waits_for_the_card(lab, monkeypatch):
    import signal

    killed = []
    monkeypatch.setattr(
        mcp_server.os, "kill", lambda pid, sig: killed.append(list(lab.steps))
    )
    monkeypatch.setattr(signal, "signal", MagicMock())
    lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    mcp_server._on_exit_signal(signal.SIGTERM, None)
    _until(lambda: killed)
    assert killed == [["host", "dut"]]


def test_exiting_server_starts_no_read(lab):
    mcp_server._stop_boot_tests()
    result = json.loads(mcp_server.sdwire_hash("pi", 1, "/f"))
    assert "Nothing was done" in result["message"] and lab.steps == []


def test_exiting_server_switches_the_card_back_in_its_turn(lab):
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    with LOCK:  # a flash of another board
        mcp_server._stop_boot_tests()
        time.sleep(0.1)
        assert lab.steps == ["host"]
        assert mcp_server._CARD_READS.running()  # so the exit waits for it
    join()
    assert lab.steps == ["host", "dut"] and lab.unlocked == []


def _claim(manager, session, sbc_name="pi"):
    return manager.claim_sbc(
        sbc_name=sbc_name,
        session_id=session,
        session_kind="cli",
        agent_name=session,
        reason="r",
        duration_seconds=1800,
    )


def test_board_claimed_by_someone_else_meanwhile_keeps_its_card(lab, reading):
    """They may have switched it on, or use the card: it isn't moved."""
    _claim(lab.manager, "bob")
    lab.finish.set()
    result = reading()
    assert result["error"] == "cleanup_failed"
    assert "claimed by 'bob'" in result["message"]
    assert "stays on the host" in result["message"]
    assert result["prior_response"]["digest"] == "00"
    assert lab.steps == ["host"]


def test_board_claimed_during_the_power_check_is_not_touched(lab):
    """From another process: they may switch it on right away."""

    def get_state():
        _claim(lab.manager, "bob")
        return PowerState.OFF

    lab.plug.get_state.side_effect = get_state
    lab.finish.set()  # a read that starts all the same must end
    result = json.loads(mcp_server.sdwire_hash("pi", 1, "/f"))
    assert result["error"] == "sbc_claimed", result
    assert lab.steps == []
    lab.ctrl.hash_file.assert_not_called()


@pytest.mark.parametrize("board", ["pi", "twin-plug", "twin-card"])
def test_someone_elses_claim_waits_for_an_unclaimed_read(
    lab, reading, monkeypatch, board
):
    with monkeypatch.context() as m:
        m.setattr(mcp_server, "_SESSION_ID", "bob-session")
        refused = json.loads(mcp_server.claim_sbc(sbc_name=board, reason="r"))
        assert refused["error"] == "board_busy"
    lab.finish.set()
    assert "error" not in reading()
    assert lab.steps == ["host", "dut"]
    with monkeypatch.context() as m:
        m.setattr(mcp_server, "_SESSION_ID", "bob-session")
        assert "error" not in json.loads(
            mcp_server.claim_sbc(sbc_name=board, reason="r")
        )


def test_the_readers_own_new_claim_waits_too(lab, reading):
    """Nothing would renew it while the read goes on."""
    refused = json.loads(mcp_server.claim_sbc(sbc_name="pi", reason="r"))
    assert refused["error"] == "board_busy"
    lab.finish.set()
    assert "error" not in reading()
    assert "error" not in json.loads(mcp_server.claim_sbc(sbc_name="pi", reason="r"))


def test_a_held_claim_can_be_renewed_meanwhile(lab):
    mcp_server.claim_sbc(sbc_name="pi", reason="r")
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    again = json.loads(mcp_server.claim_sbc(sbc_name="pi", reason="r"))
    assert "error" not in again, again
    assert "error" not in json.loads(mcp_server.renew_sbc_claim(sbc_name="pi"))
    lab.finish.set()
    assert "error" not in join()


def test_claim_of_a_board_two_reads_cover_is_refused_to_either_reader(lab, monkeypatch):
    """``mid`` shares pi's outlet and other's SDWire."""
    mid = lab.manager.create_sbc(name="mid", project="t")
    lab.manager.assign_power_plug(mid.id, PlugType.TASMOTA, "10.0.0.9", 1)
    device = lab.manager.create_sdwire_device(name="sdw2", serial_number="sn2")
    for name in ("mid", "other"):
        lab.manager.assign_sdwire(lab.manager.get_sbc_by_name(name).id, device.id)
    first = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    with monkeypatch.context() as m:
        m.setattr(mcp_server, "_SESSION_ID", "bob-session")
        second = lab.start(mcp_server.sdwire_hash, "other", 1, "/f")
        _until(lambda: lab.steps == ["host", "host"])
        for session in ("bob-session", "ann-session"):
            m.setattr(mcp_server, "_SESSION_ID", session)
            refused = json.loads(mcp_server.claim_sbc(sbc_name="mid", reason="r"))
            assert refused["error"] == "board_busy"
    lab.finish.set()
    assert "error" not in first() and "error" not in second()
    assert lab.steps == ["host", "host", "dut", "dut"]


@pytest.mark.parametrize("board", ["pi", "twin-plug", "twin-card"])
def test_others_are_refused_by_the_readers_claim(lab, monkeypatch, board):
    """As during a boot test: whose board it is comes first."""
    mcp_server.claim_sbc(sbc_name="pi", reason="r")
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    with monkeypatch.context() as m:
        m.setattr(mcp_server, "_SESSION_ID", "bob-session")
        for call in (mcp_server.power_on, mcp_server.sdwire_to_dut):
            assert json.loads(call(sbc_name=board))["error"] == "sbc_claimed"
    lab.plug.power_on.assert_not_called()
    lab.finish.set()
    assert "error" not in join()
    assert lab.steps == ["host", "dut"]


def test_unreadable_claims_do_not_strand_the_card(lab, reading):
    with patch.object(
        lab.manager, "check_claims_of", side_effect=RuntimeError("database is locked")
    ):
        lab.finish.set()
        assert reading()["digest"] == "00"
    assert lab.steps == ["host", "dut"]


def test_callers_claim_is_renewed_and_cannot_be_released_meanwhile(lab, monkeypatch):
    from labctl.core import claim_keepalive

    monkeypatch.setattr(claim_keepalive, "MIN_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(claim_keepalive, "MAX_INTERVAL_SECONDS", 0.01)
    claimed = mcp_server.claim_sbc(sbc_name="pi", reason="r")
    assert "error" not in json.loads(claimed), claimed
    beats = []
    real = lab.manager.heartbeat_held_claim
    with patch.object(
        lab.manager,
        "heartbeat_held_claim",
        side_effect=lambda *a, **k: beats.append(1) or real(*a, **k),
    ):
        join = lab.start(*READS["hash"])
        assert lab.reading.wait(10)
        seen = len(beats)
        _until(lambda: len(beats) > seen + 2)
        assert json.loads(mcp_server.release_sbc("pi"))["error"] == "board_busy"
        lab.finish.set()
        assert "error" not in join()
    assert "error" not in json.loads(mcp_server.release_sbc("pi"))


def test_release_during_a_read_by_callers_who_are_no_operators(lab, monkeypatch):
    """Over authenticated HTTP; without auth everyone is an operator."""
    monkeypatch.setattr(mcp_server, "_caller_is_operator", lambda: False)
    claimed = json.loads(mcp_server.claim_sbc(sbc_name="pi", reason="r"))
    assert "error" not in claimed, claimed
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    assert json.loads(mcp_server.release_sbc("pi"))["error"] == "board_busy"
    with monkeypatch.context() as m:
        m.setattr(mcp_server, "_SESSION_ID", "bob-session")
        assert json.loads(mcp_server.release_sbc("pi"))["error"] == "not_claimant"
    lab.finish.set()
    assert "error" not in join()
    assert "error" not in json.loads(mcp_server.release_sbc("pi"))


def test_operators_force_release_goes_through_and_the_card_goes_back(lab):
    """The emergency override doesn't wait; a new claim still does."""
    mcp_server.claim_sbc(sbc_name="pi", reason="r")
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    assert "error" not in json.loads(mcp_server.force_release_sbc("pi", "stuck"))
    again = json.loads(mcp_server.claim_sbc(sbc_name="pi", reason="r"))
    assert again["error"] == "board_busy"
    lab.finish.set()
    assert "error" not in join()
    assert lab.steps == ["host", "dut"]


def test_boot_test_of_a_sharer_is_refused(lab):
    from labctl.core.models import PortType

    twin = lab.manager.get_sbc_by_name("twin-plug")
    lab.manager.assign_serial_port(twin.id, PortType.CONSOLE, "/dev/lab/t", 4100)
    lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    refused = json.loads(mcp_server.boot_test("twin-plug", expect_pattern="x"))
    assert refused["error"] == "board_busy"


def test_boot_test_beside_a_read_does_not_hide_it(lab, monkeypatch):
    """One on a board sharing only a console has the read board to itself
    too, but claims must still see the read."""
    from labctl.serial.boot_tests import BootTest, BootTests

    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    boards = {n: lab.manager.get_sbc_by_name(n).id for n in ("pi", "other")}
    tests = BootTests()
    tests.add(
        BootTest(
            sbc_name="other",
            sbc_id=boards["other"],
            boards=[boards["pi"]],
            runs=1,
            owner=MagicMock(),
        )
    )
    monkeypatch.setattr(mcp_server, "_BOOT_TESTS", tests)
    with monkeypatch.context() as m:
        m.setattr(mcp_server, "_SESSION_ID", "bob-session")
        refused = json.loads(mcp_server.claim_sbc(sbc_name="pi", reason="r"))
    assert refused["error"] == "board_busy" and "test_id" not in refused
    assert "test_id" not in json.loads(mcp_server.release_sbc("pi"))
    assert "test_id" in json.loads(mcp_server.power_off(sbc_name="other"))
    lab.finish.set()
    assert "error" not in join()
    assert lab.steps == ["host", "dut"]


@pytest.mark.parametrize("wired", ["plug", "sdwire"])
def test_board_wired_to_the_same_hardware_meanwhile_is_refused(lab, wired):
    """By another process, which this server's checks don't cover."""
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    other = lab.manager.get_sbc_by_name("other")
    if wired == "plug":
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.9", 1)
    else:
        (device,) = lab.manager.list_sdwire_devices()
        lab.manager.assign_sdwire(other.id, device.id)
    for call in (mcp_server.power_on, mcp_server.sdwire_to_dut):
        assert json.loads(call(sbc_name="other"))["error"] == "board_busy"
    lab.plug.power_on.assert_not_called()
    lab.finish.set()
    assert "error" not in join()
    assert lab.steps == ["host", "dut"]


@pytest.mark.parametrize("moved", ["plug", "sdwire"])
def test_hardware_of_the_read_given_to_another_board_stays_reserved(lab, moved):
    """By another process: pi gets other hardware mid-read, and ``other``
    the one the read goes on using."""
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    pi, other = (lab.manager.get_sbc_by_name(n) for n in ("pi", "other"))
    if moved == "plug":
        lab.manager.assign_power_plug(pi.id, PlugType.TASMOTA, "10.0.0.9", 8)
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.9", 1)
    else:
        new = lab.manager.create_sdwire_device(name="sdw2", serial_number="sn2")
        lab.manager.assign_sdwire(pi.id, new.id)
        lab.manager.assign_sdwire(other.id, pi.sdwire.id)
    for board in ("pi", "other"):
        for call in (mcp_server.power_on, mcp_server.sdwire_to_dut):
            assert json.loads(call(sbc_name=board))["error"] == "board_busy"
    lab.plug.power_on.assert_not_called()
    lab.finish.set()
    assert "error" not in join()
    assert lab.steps == ["host", "dut"]


def test_sdwire_registered_anew_stays_reserved(lab):
    """By another process, under a new ID, for ``other``."""
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    pi, other = (lab.manager.get_sbc_by_name(n) for n in ("pi", "other"))
    for name in ("pi", "twin-card"):
        lab.manager.unassign_sdwire(lab.manager.get_sbc_by_name(name).id)
    lab.manager.delete_sdwire_device(pi.sdwire.id)
    new = lab.manager.create_sdwire_device(name="again", serial_number="sn")
    assert new.id != pi.sdwire.id
    lab.manager.assign_sdwire(other.id, new.id)
    refused = json.loads(mcp_server.sdwire_to_dut(sbc_name="other"))
    assert refused["error"] == "board_busy"
    lab.finish.set()
    assert "error" not in join()
    assert lab.steps == ["host", "dut"]


@pytest.mark.parametrize("claimed", ["pi", "twin-plug"])
def test_board_renamed_and_claimed_during_the_power_check(lab, claimed):
    def get_state():
        board = lab.manager.get_sbc_by_name(claimed)
        lab.manager.update_sbc(board.id, name="renamed")
        _claim(lab.manager, "bob", "renamed")
        return PowerState.OFF

    lab.plug.get_state.side_effect = get_state
    lab.finish.set()  # a read that starts all the same must end
    result = json.loads(mcp_server.sdwire_hash("pi", 1, "/f"))
    assert result["error"] == "sbc_claimed", result
    assert lab.steps == []


@pytest.mark.parametrize("switch", ["host", "dut"])
def test_board_renamed_and_claimed_during_the_claim_check(lab, monkeypatch, switch):
    """Between the lookup of its name and that of its claim."""
    real = lab.manager.check_claim
    due = threading.Event()

    def check_claim(name, *args, **kwargs):
        if due.is_set() and name == "pi":
            due.clear()
            lab.manager.update_sbc(pi.id, name="renamed")
            _claim(lab.manager, "bob", "renamed")
        return real(name, *args, **kwargs)

    pi = lab.manager.get_sbc_by_name("pi")
    monkeypatch.setattr(lab.manager, "check_claim", check_claim)
    if switch == "host":
        lab.plug.get_state.side_effect = lambda: due.set() or PowerState.OFF
    join = lab.start(*READS["hash"])
    if switch == "dut":
        assert lab.reading.wait(10)
        due.set()
    lab.finish.set()
    result = join()
    if switch == "host":
        assert result["error"] == "sbc_claimed" and lab.steps == []
    else:
        assert result["error"] == "cleanup_failed" and lab.steps == ["host"]


def test_release_of_a_board_renamed_meanwhile(lab, reading, monkeypatch):
    """Renamed once the read was found: as for any unknown name."""
    real = mcp_server._board_users

    def board_users(manager, name):
        users = real(manager, name)
        manager.update_sbc(manager.get_sbc_by_name(name).id, name="renamed")
        return users

    monkeypatch.setattr(mcp_server, "_board_users", board_users)
    monkeypatch.setattr(mcp_server, "_caller_is_operator", lambda: False)
    monkeypatch.setattr(mcp_server, "_SESSION_ID", "bob-session")
    assert json.loads(mcp_server.release_sbc("pi"))["error"] == "unknown_sbc"


def test_outlet_given_away_and_claimed_during_the_power_check(lab):
    """pi's outlet is another, claimed board's by the time of the switch."""

    def get_state():
        pi, other = (lab.manager.get_sbc_by_name(n) for n in ("pi", "other"))
        lab.manager.assign_power_plug(pi.id, PlugType.TASMOTA, "10.0.0.9", 8)
        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.9", 1)
        _claim(lab.manager, "bob", "other")
        return PowerState.OFF

    lab.plug.get_state.side_effect = get_state
    lab.finish.set()  # a read that starts all the same must end
    result = json.loads(mcp_server.sdwire_hash("pi", 1, "/f"))
    assert result["error"] == "sbc_claimed", result
    assert lab.steps == []


@pytest.mark.parametrize("when", ["power check", "read"])
def test_claim_is_renewed_after_a_rename(lab, monkeypatch, when):
    from labctl.core import claim_keepalive

    monkeypatch.setattr(claim_keepalive, "MIN_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(claim_keepalive, "MAX_INTERVAL_SECONDS", 0.01)
    mcp_server.claim_sbc(sbc_name="pi", reason="r")
    pi = lab.manager.get_sbc_by_name("pi")

    def rename():
        lab.manager.update_sbc(pi.id, name="renamed")
        return PowerState.OFF

    if when == "power check":
        lab.plug.get_state.side_effect = rename
    join = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    if when == "read":
        rename()

    def heartbeat():
        return lab.manager.get_active_claim("renamed").last_activity

    renamed_at = heartbeat()
    _until(lambda: heartbeat() > renamed_at)
    lab.finish.set()
    assert "error" not in join()


def test_release_is_refused_also_when_another_read_covers_the_board(lab, monkeypatch):
    """The first read's outlet is given to the board of the second."""
    monkeypatch.setattr(mcp_server, "_caller_is_operator", lambda: False)
    other = lab.manager.get_sbc_by_name("other")
    device = lab.manager.create_sdwire_device(name="sdw2", serial_number="sn2")
    lab.manager.assign_sdwire(other.id, device.id)
    mcp_server.claim_sbc(sbc_name="other", reason="r")
    first = lab.start(*READS["hash"])
    assert lab.reading.wait(10)
    second = lab.start(mcp_server.sdwire_hash, "other", 1, "/f")
    _until(lambda: lab.steps == ["host", "host"])
    lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.9", 1)
    assert json.loads(mcp_server.release_sbc("other"))["error"] == "board_busy"
    lab.finish.set()
    assert "error" not in first() and "error" not in second()


def test_no_read_of_a_board_given_the_outlet_of_a_running_boot_test(lab, monkeypatch):
    """The test goes on switching the outlet it began with."""
    from labctl.serial.boot_tests import BootTest, BootTests

    pi, other = (lab.manager.get_sbc_by_name(n) for n in ("pi", "other"))
    tests = BootTests()
    tests.add(
        BootTest(
            sbc_name="other",
            sbc_id=other.id,
            boards=[],
            hardware=mcp_server._card_and_outlet(other),
            runs=2,
            owner=MagicMock(),
        )
    )
    monkeypatch.setattr(mcp_server, "_BOOT_TESTS", tests)
    lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "10.0.0.9", 8)
    lab.manager.assign_power_plug(pi.id, PlugType.TASMOTA, "10.0.0.9", 3)
    lab.finish.set()  # a read that starts all the same must end
    refused = json.loads(mcp_server.sdwire_hash("pi", 1, "/f"))
    assert refused["error"] == "board_busy" and "test_id" in refused
    assert lab.steps == []


def test_ls_and_info_keep_the_lock(lab):
    held = []
    lab.ctrl.list_files.side_effect = lambda **kw: held.append(LOCK.locked()) or {}
    lab.ctrl.get_disk_info.side_effect = lambda: held.append(LOCK.locked()) or {}
    mcp_server.sdwire_ls("pi", 1)
    mcp_server.sdwire_info("pi")
    assert held == [True, True]
