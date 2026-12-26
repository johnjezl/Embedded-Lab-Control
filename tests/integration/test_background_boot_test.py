"""Boot tests with a handle: background=true, boot_test_status,
boot_test_stop, and what other calls may do meanwhile (#137, D030)."""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from labctl import mcp_server
from labctl.actuators.runtime import power_cycle_with_bindings as REAL_CYCLE
from labctl.core.models import ClaimActor
from labctl.serial.boot_tests import BootTests
from labctl.serial.capture import CaptureResult
from tests.unit.test_mcp_claim_keepalive import (  # noqa: F401 (fixtures)
    _claim_as_caller,
    keepalive_env,
)
from tests.unit.test_mcp_server import (  # noqa: F401 (fixtures)
    _skip_destructive_confirmation,
    manager,
    populated_manager,
)

BOARD = "test-sbc-1"


def _until(condition, seconds=10.0):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def _boot(passed=True):
    return CaptureResult(
        output="ok" if passed else "stuck",
        lines=1,
        pattern_matched=passed,
        elapsed_seconds=1.0,
    )


@pytest.fixture
def lab(keepalive_env, tmp_path, monkeypatch):  # noqa: F811
    """``lab.boots.release()`` lets one boot reach the end of its capture;
    ``lab.cycling`` holds a power cycle between off and on while set."""
    monkeypatch.setattr(mcp_server, "_BOOT_TESTS", BootTests())
    out = tmp_path / "out"
    out.mkdir()
    mcp_server._get_config().mcp.allowed_write_paths = [str(out)]
    lab = SimpleNamespace(
        manager=keepalive_env,
        out=out,
        boots=threading.Semaphore(0),
        outcomes=[],
        cycles=0,
        attempts=0,
        plug_errors=0,  # so many power cycles fail, after the power-off
        plug_error=RuntimeError("power-on failed"),
        fail_before_off=False,
        refused=0,  # so many cycles fail before that, with the board on
        off=False,
        hold_off=threading.Event(),
        problems=[],
    )

    def cycle(*args, sleep_fn, **kwargs):
        if not mcp_server._HARDWARE_LOCK.locked():
            lab.problems.append("a cycle without the hardware lock")
        lab.attempts += 1
        if lab.refused:
            lab.refused -= 1
            raise RuntimeError("the relay is busy; power was not switched")
        if lab.plug_errors:
            lab.plug_errors -= 1
            if lab.fail_before_off:
                raise RuntimeError("the relay is busy; power was not switched")
            sleep_fn(0)
            raise lab.plug_error
        lab.off = True
        while lab.hold_off.is_set():
            time.sleep(0.01)
        lab.off = False
        lab.cycles += 1
        return True

    def capture(**kwargs):
        assert lab.boots.acquire(timeout=20)
        return _boot(lab.outcomes.pop(0) if lab.outcomes else True)

    real_sleep = time.sleep
    monkeypatch.setattr(
        "labctl.serial.boot_test.time",
        SimpleNamespace(sleep=lambda s: real_sleep(0), monotonic=time.monotonic),
    )
    with (
        patch("labctl.serial.boot_test.capture_serial_output", capture),
        patch("labctl.actuators.runtime.power_cycle_with_bindings", cycle),
        patch("labctl.power.base.PowerController.from_plug"),
    ):
        yield lab
        lab.hold_off.clear()
        for test in mcp_server._BOOT_TESTS.all():
            test.request_stop("the test is over")
        lab.boots.release(50)
        _until(lambda: not any(t.running for t in mcp_server._BOOT_TESTS.all()))
    assert not lab.problems


def _no_wait(off_time, seconds):
    off_time._switched_off = True
    off_time.over()


def _no_keepalive_thread():
    """No more threads, when a claim's keepalive wants one."""
    real = threading.Thread.start

    def start(thread):
        if thread.name.startswith("claim-keepalive"):
            raise RuntimeError("no threads")
        real(thread)

    return patch.object(threading.Thread, "start", start)


def _start(runs=3, **kwargs):
    return json.loads(
        mcp_server.boot_test(
            sbc_name=BOARD, expect_pattern="ok", runs=runs, background=True, **kwargs
        )
    )


def _status(test_id="", **kwargs):
    return json.loads(mcp_server.boot_test_status(test_id=test_id, **kwargs))


def _stop(test_id):
    return json.loads(mcp_server.boot_test_stop(test_id=test_id))


def _ended(test_id):
    _until(lambda: _status(test_id)["status"] != "running")
    return _status(test_id)


class TestHandle:
    def test_run_by_run(self, lab):
        started = _start(runs=3)
        assert started["status"] == "running" and started["runs"] == []
        test_id = started["test_id"]
        lab.outcomes = [True, False, True]
        for n in (1, 2):
            lab.boots.release()
            now = _status(test_id, after_run=n - 1, wait_seconds=10)
            assert [r["run"] for r in now["runs"]] == [n]
            assert now["status"] == "running" and now["runs_attempted"] == n
        assert now["runs"][0]["last_line"] == "stuck"
        assert now["runs"][0]["started_at"] <= now["runs"][0]["ended_at"]
        lab.boots.release()
        done = _ended(test_id)
        assert done["status"] == "finished"
        assert (done["passed"], done["failed"]) == (2, 1)
        assert "Result: 2/3 boots successful" in done["summary"]
        assert done["ended_at"]

    def test_wait_is_bounded(self, lab):
        test_id = _start()["test_id"]
        start = time.monotonic()
        assert _status(test_id, wait_seconds=0.2)["runs"] == []
        assert 0.2 <= time.monotonic() - start < 5
        for bad in (-1, 61):
            assert _status(test_id, wait_seconds=bad)["error"] == "bad_wait_seconds"

    def test_stop_on_failure(self, lab):
        lab.outcomes = [False]
        lab.boots.release(3)
        done = _ended(_start(stop_on_failure=True)["test_id"])
        assert done["status"] == "finished" and done["stopped_early"]
        assert lab.cycles == 1

    def test_results_file(self, lab):
        lab.boots.release(2)
        test_id = _start(runs=2, output_dir=str(lab.out))["test_id"]
        _ended(test_id)
        lines = (lab.out / "results.jsonl").read_text().splitlines()
        rows = [json.loads(line) for line in lines]
        assert [(r["test_id"], r["run"], r["passed"]) for r in rows] == [
            (test_id, 1, True),
            (test_id, 2, True),
        ]
        assert (lab.out / "run_02.txt").read_text() == "ok"

    def test_a_deploy_that_fails(self, lab, tmp_path):
        with patch(
            "labctl.sdwire.power_guard.deploy_to_card",
            side_effect=RuntimeError("no card"),
        ):
            sbc = lab.manager.get_sbc_by_name(BOARD)
            sbc.sdwire = SimpleNamespace(serial_number="s", device_type="sdwire")
            with patch.object(lab.manager, "get_sbc_by_name", return_value=sbc):
                test_id = _start(image=str(tmp_path / "test.img"), dest="k")["test_id"]
                done = _ended(test_id)
        assert done["status"] == "failed" and done["error"] == "no card"
        assert lab.cycles == 0

    @pytest.mark.parametrize("background", [True, False])
    @pytest.mark.parametrize("deploys", [False, True])
    def test_recorded_on_an_sdwire_sharer_only_if_it_deployed(
        self, lab, tmp_path, background, deploys
    ):
        """#97, in the background and in the call."""
        sw = lab.manager.create_sdwire_device(name="mux", serial_number="mux-1")
        other = lab.manager.create_sbc(name="sharer")
        board = lab.manager.get_sbc_by_name(BOARD)
        for sbc in (board, other):
            lab.manager.assign_sdwire(sbc.id, sw.id)
        kwargs = {}
        if deploys:
            kwargs = {"image": str(tmp_path / "test.img"), "dest": "k"}
        lab.boots.release()
        with patch("labctl.sdwire.power_guard.deploy_to_card"):
            if background:
                _ended(_start(runs=1, **kwargs)["test_id"])
            else:
                mcp_server.boot_test(
                    sbc_name=BOARD, expect_pattern="ok", runs=1, **kwargs
                )
        rows = lab.manager.db.execute(
            "SELECT entity_name, details FROM audit_log WHERE action = 'boot_test'"
            " ORDER BY id"
        )
        touched = ["plug", "sdwire"] if deploys else ["plug"]
        assert [
            (r["entity_name"], json.loads(r["details"])["touched"]) for r in rows
        ] == [(n, touched) for n in ([BOARD, "sharer"] if deploys else [BOARD])]

    def test_a_waiting_call_can_be_found(self, lab):
        """A boot_test call the client gave up on."""
        call = threading.Thread(
            target=mcp_server.boot_test,
            kwargs={"sbc_name": BOARD, "expect_pattern": "ok", "runs": 1},
        )
        call.start()
        _until(lambda: _status()["tests"])
        (test,) = _status()["tests"]
        assert not test["background"]
        lab.boots.release()
        call.join(10)
        assert _status(test["test_id"])["status"] == "finished"

    def test_someone_elses(self, lab):
        test_id = _start()["test_id"]
        with patch(
            "labctl.mcp_server._caller_actor",
            return_value=ClaimActor(session_id="s2", owner="bob"),
        ):
            assert _stop(test_id)["error"] == "not_your_boot_test"
            assert _status() == {"tests": []}
        assert _status("bt-nope")["error"] == "unknown_boot_test"

    def test_a_bad_pattern_changes_nothing(self, lab):
        result = mcp_server.boot_test(
            sbc_name=BOARD, expect_pattern="(", runs=1, background=True
        )
        assert result.startswith("Error:") and "Nothing changed" in result
        assert lab.cycles == 0 and _status() == {"tests": []}


class TestStop:
    def test_before_the_next_cycle(self, lab):
        test_id = _start(runs=5)["test_id"]
        _until(lambda: lab.cycles == 1)
        asked = _stop(test_id)
        assert asked["status"] == "running" and asked["stop_requested"]
        lab.boots.release()  # the run in progress goes on to its end
        done = _ended(test_id)
        assert done["status"] == "stopped" and lab.cycles == 1
        assert done["runs_attempted"] == 1
        assert "boot_test_stop" in done["stopped_reason"]
        assert _stop(test_id)["status"] == "stopped"

    def test_when_the_claim_is_lost(self, lab):
        _claim_as_caller()
        test_id = _start()["test_id"]
        _until(lambda: lab.cycles == 1)
        lab.manager.force_release_claim(BOARD, "operator", "needed")
        lab.boots.release()
        done = _ended(test_id)
        assert done["status"] == "stopped" and lab.cycles == 1
        assert "no longer held" in done["stopped_reason"]

    def test_server_exit_waits_for_a_cycle_in_progress(self, lab):
        lab.hold_off.set()
        test_id = _start()["test_id"]
        _until(lambda: lab.off)
        exiting = threading.Thread(target=mcp_server._end_boot_tests)
        exiting.start()
        exiting.join(0.3)
        assert exiting.is_alive(), "it left with the board off"
        lab.hold_off.clear()
        exiting.join(10)
        assert not exiting.is_alive() and not lab.off and lab.cycles == 1
        lab.boots.release()
        done = _ended(test_id)
        assert done["status"] == "stopped" and "shutting down" in done["stopped_reason"]

    @pytest.mark.parametrize("why", ["stop", "claim"])
    def test_waiting_for_another_boards_call_can_be_ended(self, lab, monkeypatch, why):
        monkeypatch.setattr(mcp_server, "_LOCK_WAIT_CHECK_SECONDS", 0.05)
        _claim_as_caller()
        test_id = _start()["test_id"]
        _until(lambda: lab.cycles == 1)
        with mcp_server._HARDWARE_LOCK:  # e.g. a long flash of another board
            lab.boots.release()
            _status(test_id, wait_seconds=10)
            if why == "stop":
                _stop(test_id)
            else:
                lab.manager.force_release_claim(BOARD, "operator", "needed")
            done = _ended(test_id)
        assert done["status"] == "stopped" and done["runs_attempted"] == 1
        assert lab.cycles == 1

    def test_a_waiting_status_call_does_not_hold_up_the_exit(self, lab):
        test_id = _start()["test_id"]
        timer = threading.Timer(0.3, mcp_server._stop_boot_tests)
        timer.start()
        began = time.monotonic()
        assert _status(test_id, wait_seconds=60)["status"] == "running"
        assert time.monotonic() - began < 10

    def test_the_hardware_is_kept_from_the_deploy_to_the_power_on(self, lab, tmp_path):
        """A board switched off by its deploy doesn't wait for another
        board's flash."""
        order = []

        def other_board():
            with mcp_server._HARDWARE_LOCK:
                order.append(("other board", lab.cycles))

        other = threading.Thread(target=other_board)

        def deploy(*args):
            other.start()
            time.sleep(0.2)
            order.append(("deployed", lab.cycles))

        with patch("labctl.sdwire.power_guard.deploy_to_card", deploy):
            test_id = _start(runs=1, image=str(tmp_path / "test.img"), dest="k")
            other_done = lambda: len(order) == 2  # noqa: E731
            _until(other_done)
            lab.boots.release()
            assert _ended(test_id["test_id"])["status"] == "finished"
        assert order == [("deployed", 0), ("other board", 1)]

    def test_summary_has_the_release_requests(self, lab):
        with patch("labctl.mcp_server._claim_advisory", return_value="[advisory] x"):
            test_id = _start(runs=1)["test_id"]
            lab.boots.release()
            assert _ended(test_id)["summary"].endswith("[advisory] x")

    @pytest.mark.parametrize("errors", [1, 10])
    def test_a_stop_waits_for_a_failed_power_on_to_be_made_up_for(
        self, lab, tmp_path, errors
    ):
        """But not for a plug that keeps failing."""
        lab.plug_errors = errors
        deploying, ready = threading.Event(), threading.Event()

        def deploy(*args):
            deploying.set()
            assert ready.wait(10)

        with patch("labctl.sdwire.power_guard.deploy_to_card", deploy):
            started = _start(runs=8, image=str(tmp_path / "test.img"), dest="k")
            assert deploying.wait(10)
            _stop(started["test_id"])
            exiting = threading.Thread(target=mcp_server._end_boot_tests)
            exiting.start()
            ready.set()
            exiting.join(10)
            assert not exiting.is_alive()
            lab.boots.release()
            done = _ended(started["test_id"])
        assert done["status"] == "stopped"
        assert (lab.attempts, lab.cycles) == ((2, 1) if errors == 1 else (3, 0))
        assert ("may be switched off" in done["summary"]) == (errors == 10)

    def test_a_stop_does_not_cycle_a_board_that_was_not_switched_off(self, lab):
        lab.plug_errors, lab.fail_before_off = 1, True
        real = mcp_server._note_boot_run

        def first_run_over(number, total, run):
            real(number, total, run)
            for test in mcp_server._BOOT_TESTS.all():
                test.request_stop("enough")

        with patch("labctl.mcp_server._note_boot_run", first_run_over):
            done = _ended(_start()["test_id"])
        assert done["status"] == "stopped" and lab.attempts == 1
        assert done["runs"][0]["cycle_failed"]
        assert not done["runs"][0]["board_may_be_off"]
        assert "may be switched off" not in done["summary"]

    def test_refused_cycles_do_not_use_up_the_retries(self, lab):
        """Two cycles refused with the board running, then a power-on that
        fails, and a stop: the board is still switched on again."""
        lab.refused, lab.plug_errors = 2, 1
        real = mcp_server._note_boot_run
        safe = []

        def run_over(number, total, run):
            real(number, total, run)
            (test,) = mcp_server._BOOT_TESTS.all()
            safe.append(test.safe.is_set())
            if number == 3:
                test.request_stop("enough")

        with patch("labctl.mcp_server._note_boot_run", run_over):
            test_id = _start(runs=8)["test_id"]
            lab.boots.release()
            done = _ended(test_id)
        assert safe == [True, True, False, True]
        assert done["status"] == "stopped"
        assert (lab.attempts, lab.cycles) == (4, 1)
        assert "may be switched off" not in done["summary"]

    @pytest.mark.parametrize("reads", ["OFF", "ON", None])
    def test_a_power_off_that_was_not_confirmed(self, lab, reads):
        """Tasmota reports a timeout as a failure, but may have switched."""
        from labctl.power.tasmota import TasmotaController

        sent = []

        def get(url, params, timeout):
            sent.append(params["cmnd"])
            if len(sent) == 1 or (reads is None and len(sent) == 2):
                raise TimeoutError("read timed out")
            state = params["cmnd"].partition(" ")[2] or reads
            return SimpleNamespace(
                raise_for_status=lambda: None, json=lambda: {"POWER": state.upper()}
            )

        real = mcp_server._note_boot_run

        def run_over(number, total, run):
            real(number, total, run)
            _stop(mcp_server._BOOT_TESTS.all()[0].id)

        with (
            patch("labctl.actuators.runtime.power_cycle_with_bindings", REAL_CYCLE),
            patch(
                "labctl.power.base.PowerController.from_plug",
                return_value=TasmotaController("10.0.0.1", 1),
            ),
            patch("labctl.power.tasmota.requests.get", get),
            patch("labctl.mcp_server._note_boot_run", run_over),
            patch("labctl.serial.boot_test.OffTime.__call__", _no_wait),
        ):
            test_id = _start(runs=5)["test_id"]
            lab.boots.release()
            done = _ended(test_id)
        first = done["runs"][0]
        assert first["cycle_failed"] and "power_off failed" in first["error"]
        assert first["board_may_be_off"] == (reads != "ON")
        assert done["status"] == "stopped"
        off_on = ["Power1 Off", "Power1 On"]
        assert sent == ["Power1 Off", "Power1"] + ([] if reads == "ON" else off_on)

    def test_an_unexpected_error_in_a_power_cycle_is_a_failed_run(self, lab):
        import sqlite3

        lab.plug_errors = 1
        lab.plug_error = sqlite3.OperationalError("database is locked")
        test_id = _start(runs=2)["test_id"]
        lab.boots.release()
        done = _ended(test_id)
        assert done["status"] == "finished" and lab.cycles == 1
        assert [r["passed"] for r in done["runs"]] == [False, True]
        assert "database is locked" in done["runs"][0]["error"]

    def test_the_hardware_is_kept_until_a_failed_power_on_is_made_up_for(self, lab):
        order = []

        def other_board():
            with mcp_server._HARDWARE_LOCK:
                order.append(lab.cycles)

        other = threading.Thread(target=other_board)
        real = mcp_server._note_boot_run

        def run_over(number, total, run):
            real(number, total, run)
            if number == 1:
                other.start()
                time.sleep(0.2)

        lab.plug_errors = 1
        with patch("labctl.mcp_server._note_boot_run", run_over):
            test_id = _start(runs=2)["test_id"]
            _until(lambda: order)
            lab.boots.release()
            _ended(test_id)
        assert order == [1]

    def test_a_plug_that_keeps_failing_lets_go_of_the_hardware(self, lab):
        lab.plug_errors = 10
        done = _ended(_start(runs=5)["test_id"])
        assert lab.attempts == 5 and "may be switched off" in done["summary"]
        assert not mcp_server._HARDWARE_LOCK.locked()

    def test_the_tests_that_ended_last_are_kept(self, monkeypatch):
        from labctl.serial import boot_tests

        monkeypatch.setattr(boot_tests, "KEPT_ENDED", 2)
        tests, made = BootTests(), []
        for n in range(5):
            made.append(
                boot_tests.BootTest(
                    sbc_name=str(n),
                    sbc_id=n,
                    boards=(),
                    runs=1,
                    owner=None,
                    output_dir=None,
                    background=True,
                )
            )
        for test in made[:4]:
            tests.add(test)
        for test in (*made[1:4], made[0]):  # the first one started ends last
            test.end(summary="", error="x")
            time.sleep(0.002)
        tests.add(made[4])
        assert tests.get(made[0].id) and tests.get(made[3].id)
        assert not tests.get(made[1].id)

    @pytest.mark.parametrize("how", ["stop", "exit"])
    def test_during_the_deploy_the_board_is_switched_on_again(self, lab, tmp_path, how):
        deploying, go_on = threading.Event(), threading.Event()

        def deploy(*args):
            deploying.set()
            assert go_on.wait(10)

        exiting = threading.Thread(target=mcp_server._end_boot_tests)
        with patch("labctl.sdwire.power_guard.deploy_to_card", deploy):
            test_id = _start(image=str(tmp_path / "test.img"), dest="k")["test_id"]
            assert deploying.wait(10)
            if how == "stop":
                _stop(test_id)
            else:
                exiting.start()
                exiting.join(0.2)
                assert exiting.is_alive()
            go_on.set()
            if how == "exit":
                exiting.join(10)
                assert not exiting.is_alive() and lab.cycles == 1
            lab.boots.release()
            done = _ended(test_id)
        assert lab.cycles == 1
        assert done["status"] == "stopped" and done["runs_attempted"] == 1

    def test_a_thread_that_cannot_start_leaves_nothing_reserved(self, lab):
        _claim_as_caller()
        with (
            patch.object(
                threading.Thread, "start", side_effect=RuntimeError("no threads")
            ),
            patch("labctl.mcp_server._claim_keepalive"),
        ):
            result = mcp_server.boot_test(
                sbc_name=BOARD, expect_pattern="ok", background=True
            )
        assert result == "Error: no threads. Nothing changed."
        assert "board_busy" not in mcp_server.power_off(sbc_name=BOARD)

    @pytest.mark.parametrize("background", [False, True])
    def test_a_keepalive_that_cannot_start_leaves_nothing_reserved(
        self, lab, background
    ):
        _claim_as_caller()
        with _no_keepalive_thread(), pytest.raises(RuntimeError, match="no threads"):
            mcp_server.boot_test(
                sbc_name=BOARD, expect_pattern="ok", background=background
            )
        assert lab.attempts == 0
        assert "board_busy" not in mcp_server.power_off(sbc_name=BOARD)

    def test_a_claim_made_meanwhile_that_cannot_be_kept_alive_yet(self, lab):
        """The test goes on, and takes the claim on at its next check."""
        test_id = _start(runs=3)["test_id"]
        _until(lambda: lab.cycles == 1)
        _claim_as_caller()
        with _no_keepalive_thread():
            lab.boots.release()
            _until(lambda: lab.cycles == 2)
        lab.boots.release(2)
        done = _ended(test_id)
        assert done["status"] == "finished" and done["passed"] == 3

    def test_an_error_while_ending_does_not_keep_the_board_busy(self, lab):
        from labctl.core.claim_keepalive import ClaimKeepalive

        lab.boots.release()
        with patch.object(ClaimKeepalive, "stop", side_effect=RuntimeError("odd")):
            with pytest.raises(RuntimeError, match="odd"):
                mcp_server.boot_test(sbc_name=BOARD, expect_pattern="ok", runs=1)
        assert "board_busy" not in mcp_server.power_off(sbc_name=BOARD)


class TestMeanwhile:
    def test_its_board_is_refused_at_once(self, lab):
        test_id = _start()["test_id"]
        for call in (
            lambda: mcp_server.power_off(sbc_name=BOARD),
            lambda: mcp_server.serial_send(port_name=BOARD, data="x"),
            lambda: mcp_server.update_sbc(name=BOARD, description="d"),
            lambda: mcp_server.boot_test(sbc_name=BOARD, expect_pattern="x"),
        ):
            refused = json.loads(call())
            assert refused["error"] == "board_busy", refused
            assert refused["test_id"] == test_id
        lab.boots.release(3)
        _ended(test_id)
        assert "board_busy" not in mcp_server.update_sbc(name=BOARD, description="d")

    def test_a_board_on_the_same_outlet_too(self, lab):
        plug = lab.manager.get_sbc_by_name(BOARD).power_plug
        other = lab.manager.get_sbc_by_name("test-sbc-2")
        lab.manager.assign_power_plug(
            other.id, plug.plug_type, plug.address, plug.plug_index
        )
        _start()
        refused = json.loads(mcp_server.power_off(sbc_name="test-sbc-2"))
        assert refused["error"] == "board_busy" and BOARD in refused["message"]

    def test_a_board_on_the_same_console_too(self, lab):
        from labctl.core.models import PortType

        other = lab.manager.get_sbc_by_name("test-sbc-2")
        lab.manager.assign_serial_port(
            other.id, PortType.CONSOLE, "/dev/lab/port-1", tcp_port=4001
        )
        _start()
        refused = json.loads(mcp_server.serial_send(port_name="test-sbc-2", data="x"))
        assert refused["error"] == "board_busy"

    def test_two_tests_cannot_share_an_output_directory(self, lab):
        _start(output_dir=str(lab.out))
        other = lab.manager.get_sbc_by_name("test-sbc-2")
        from labctl.core.models import PlugType, PortType

        lab.manager.assign_power_plug(other.id, PlugType.TASMOTA, "192.168.1.77")
        lab.manager.assign_serial_port(
            other.id, PortType.CONSOLE, "/dev/lab/other", tcp_port=4055
        )
        arguments = dict(sbc_name="test-sbc-2", expect_pattern="ok", background=True)
        result = mcp_server.boot_test(output_dir=str(lab.out), **arguments)
        assert "writes to this output_dir" in result
        assert json.loads(mcp_server.boot_test(**arguments))["status"] == "running"

    def test_a_third_board_shared_with_each_is_in_neithers_way(self):
        from labctl.serial.boot_tests import BoardBusyError, BootTest

        def test(sbc_id, *boards):
            return BootTest(
                sbc_name=str(sbc_id),
                sbc_id=sbc_id,
                boards=boards,
                runs=1,
                owner=None,
                output_dir=None,
                background=True,
            )

        tests = BootTests()
        tests.add(test(1, 2))
        tests.add(test(3, 2))
        with pytest.raises(BoardBusyError):
            tests.add(test(2, 1, 3))

    def test_after_a_rename(self, lab):
        _start()
        sbc = lab.manager.get_sbc_by_name(BOARD)
        lab.manager.update_sbc(sbc.id, name="renamed")
        refused = json.loads(mcp_server.power_off(sbc_name="renamed"))
        assert refused["error"] == "board_busy"

    def test_with_claims_off(self, lab):
        """Wiring the board's outlet to another board would cut its power."""
        mcp_server._get_config().claims.enabled = False
        _start()
        refused = json.loads(
            mcp_server.assign_power_plug(
                sbc_name="test-sbc-2", plug_type="tasmota", address="192.168.1.200"
            )
        )
        assert refused["error"] == "board_busy"

    def test_its_console_adapter_with_claims_off(self, lab):
        from labctl.core.models import PortType

        device = lab.manager.create_serial_device("adapter-x", "1-1.4")
        sbc = lab.manager.get_sbc_by_name(BOARD)
        lab.manager.assign_serial_port(
            sbc.id,
            PortType.CONSOLE,
            "/dev/lab/adapter-x",
            tcp_port=4001,
            serial_device_id=device.id,
        )
        mcp_server._get_config().claims.enabled = False
        _start()
        refused = json.loads(mcp_server.remove_serial_device(name="adapter-x"))
        assert refused["error"] == "board_busy"
        assert lab.manager.get_serial_device_by_name("adapter-x")

    def test_other_boards_are_not_held_up(self, lab):
        """While a board boots, the hardware lock is free."""
        _start()
        _until(lambda: lab.cycles == 1)
        _until(lambda: not mcp_server._HARDWARE_LOCK.locked())
        result = mcp_server.power_off(sbc_name="test-sbc-2")
        assert "board_busy" not in result

    def test_a_capture_to_a_file_may_start(self, lab):
        _start()
        result = json.loads(
            mcp_server.serial_capture_start(port_name=BOARD, path=str(lab.out / "log"))
        )
        # On the test's own reader (no real console is open in tests)
        assert result["status"] == "running" and not result["connected"]
        mcp_server.serial_capture_stop(capture_id=result["capture_id"])

    def test_release_waits_for_the_test(self, lab):
        _claim_as_caller()
        test_id = _start()["test_id"]
        refused = json.loads(mcp_server.release_sbc(sbc_name=BOARD))
        assert refused["error"] == "board_busy"
        assert lab.manager.get_active_claim(BOARD)
        lab.boots.release(3)
        _ended(test_id)
        assert json.loads(mcp_server.release_sbc(sbc_name=BOARD))["status"] == (
            "released"
        )

    def test_it_keeps_the_claim(self, lab):
        _claim_as_caller()
        _start()
        before = lab.manager.get_active_claim(BOARD).expires_at
        _until(lambda: lab.manager.get_active_claim(BOARD).expires_at > before)

    def test_the_callers_name_is_on_the_record(self, lab):
        lab.boots.release(3)
        _ended(_start()["test_id"])
        (row,) = lab.manager.db.execute(
            "SELECT source, actor FROM audit_log WHERE action = 'boot_test'"
        )
        assert row["source"] == "mcp" and row["actor"] != "internal"


def test_a_cycle_waits_for_other_calls(lab):
    """The lock still keeps a cycle and another board's call apart."""
    with mcp_server._HARDWARE_LOCK:
        done = MagicMock()
        thread = threading.Thread(target=lambda: done(_start(runs=1)))
        thread.start()
        time.sleep(0.2)
        assert lab.cycles == 0
    thread.join(10)
    lab.boots.release()
    _until(lambda: lab.cycles == 1)
