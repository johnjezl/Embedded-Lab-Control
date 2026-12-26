"""Wait for a console pattern, then send at once (#83, D032), against a
stand-in for ser2net."""

import json
import socket
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import anyio
import pytest
from click.testing import CliRunner

from labctl import mcp_server
from labctl.core import audit
from labctl.serial import console, expect
from labctl.serial.expect import ExpectSend, NotSentError, listen, stop_listening
from tests.integration.test_console_capture import (  # noqa: F401 (fixtures)
    HOST,
    _until,
    board,
    lab,
)
from tests.unit.test_mcp_claim_keepalive import (  # noqa: F401 (fixtures)
    _claim_as_caller,
    _claim_as_other,
    _keepalive_threads,
    keepalive_env,
)
from tests.unit.test_mcp_server import (  # noqa: F401 (fixtures)
    _skip_destructive_confirmation,
    manager,
    populated_manager,
)

F11 = b"\x1b[23~"
PROMPT = b"F11   to enter Boot Manager Menu."


@pytest.fixture(autouse=True)
def _quick_checks(monkeypatch):
    monkeypatch.setattr(console, "RECONNECT_SECONDS", 0.05)
    monkeypatch.setattr(expect, "CHECK_SECONDS", 0.05)
    monkeypatch.setattr(expect, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(expect, "TAKEN_SECONDS", 0.2)


def _in_background(fn):
    """Run ``fn`` in a thread; returns a function that gives its result."""
    out = []
    thread = threading.Thread(target=lambda: out.append(fn()), daemon=True)
    thread.start()

    def result():
        thread.join(20)
        assert out, "the call failed or didn't end"
        return out[0]

    return result


def _waiting(board):  # noqa: F811
    """Until the call listens on the console."""

    def listening():
        reader = console._CONSOLES.get((HOST, board.port)) or console._CONSOLES.get(
            ("localhost", board.port)
        )
        return reader is not None and reader._subscribers and board.client

    _until(listening)


class TestExpectSend:
    def _run(self, board, said, **kwargs):  # noqa: F811
        """The result for a board that says each of ``said`` in turn."""
        kwargs.setdefault("keys", ["F11"])
        kwargs.setdefault("expect_timeout", 10)
        hooks = {k: kwargs.pop(k) for k in ("refusal", "abandoned") if k in kwargs}
        job = ExpectSend.build(**kwargs)
        listener = listen(HOST, board.port)
        try:
            for text in said:
                board.say(text)
                time.sleep(0.05)
            return job.run(listener, **hooks)
        finally:
            stop_listening(listener)

    def test_match_then_send(self, board):  # noqa: F811
        result = self._run(
            board,
            [b"Jetson UEFI\r\n", PROMPT + b"\r\n"],
            expect="F11 +to enter Boot Manager",
            keys=["F11", "F11"],
        )
        _until(lambda: board.received == F11 * 2)
        assert result.matched_line == PROMPT.decode()
        assert result.bytes_sent == 10
        assert 0 <= result.send_delay_ms and result.gaps == 0

    def test_a_line_without_its_newline(self, board):  # noqa: F811
        """The prompt stays open while its window does."""
        job = ExpectSend.build(expect="F11 +to enter", keys=["F11"], expect_timeout=10)
        listener = listen(HOST, board.port)
        try:
            result = _in_background(lambda: job.run(listener))
            board.say(b"F11   to en")
            time.sleep(0.1)
            assert board.received == b""
            board.say(b"ter Boot")
            _until(lambda: board.received == F11)
            assert result().matched_line == "F11   to enter Boot"
        finally:
            stop_listening(listener)

    def test_the_delay_counts_from_the_arrival(self, board):  # noqa: F811
        """The time the last checks take is part of it."""

        def slow(sending):
            if sending:
                time.sleep(0.2)

        job = ExpectSend.build(expect="go", keys=["F11"], within_ms=100)
        listener = listen(HOST, board.port)
        try:
            pending = _in_background(lambda: job.run(listener, refusal=slow))
            board.say(b"go")
            result = pending()
        finally:
            stop_listening(listener)
        assert 200 <= result.send_delay_ms < 5000
        assert not result.deadline_met  # and sent all the same
        _until(lambda: board.received == F11)

    def test_timeout_sends_nothing(self, board):  # noqa: F811
        with pytest.raises(NotSentError, match="No line matched 'F11'") as e:
            self._run(
                board, [b"one\r\ntwo\r\nlogin: "], expect="F11", expect_timeout=0.3
            )
        assert e.value.code == "expect_timeout"
        assert e.value.details["last_output"] == "one\ntwo\nlogin:"
        assert board.received == b""

    def test_a_match_that_came_during_a_check_counts(self, board):  # noqa: F811
        """A slow check that ends past the deadline doesn't hide it."""

        def slow(sending):
            if not sending:
                board.say(b"F11")
                time.sleep(0.4)

        result = self._run(board, [], expect="F11", expect_timeout=0.3, refusal=slow)
        assert result.bytes_sent == 5

    def test_a_match_that_came_after_the_deadline_does_not(self, board):  # noqa: F811
        def slow(sending):
            if not sending:
                time.sleep(0.5)
                board.say(b"F11")
                time.sleep(0.2)

        with pytest.raises(NotSentError) as e:
            self._run(board, [], expect="F11", expect_timeout=0.3, refusal=slow)
        assert e.value.code == "expect_timeout"
        assert board.received == b""

    def test_a_match_read_in_time_but_come_too_late(
        self, board, monkeypatch  # noqa: F811
    ):
        """The thread may be held up between looking at the clock and
        reading."""
        real = expect.Listener.next_chunk

        def held_up(listener, seconds):
            time.sleep(0.5)
            board.say(b"F11")
            _until(lambda: listener.pending)
            return real(listener, seconds)

        monkeypatch.setattr(expect.Listener, "next_chunk", held_up)
        with pytest.raises(NotSentError) as e:
            self._run(board, [], expect="F11", expect_timeout=0.3)
        assert e.value.code == "expect_timeout"
        assert board.received == b""

    def test_output_is_sorted_by_when_it_came(self):
        listener = expect.Listener()
        listener.feed(b"before\n")
        at = time.monotonic()
        while time.monotonic() <= at:
            pass
        listener.feed(b"after\n")
        assert listener.take_until(at) == b"before\n"
        assert listener.recv_within(0) == b"after\n"
        assert listener.take_until(time.monotonic()) == b""

    def _capturing(self, board, **hooks):  # noqa: F811
        """A call that has sent and captures for up to 15 s."""
        job = ExpectSend.build(expect="F11", keys=["F11"], capture_timeout=15)
        listener = listen(HOST, board.port)

        def run():
            try:
                return job.run(listener, **hooks)
            finally:
                stop_listening(listener)

        result = _in_background(run)
        board.say(b"F11\r\n")
        _until(lambda: board.received == F11)
        return result

    @pytest.mark.parametrize("hook", ["abandoned", "lost"])
    def test_the_capture_ends_with_the_right_to_it(self, board, hook):  # noqa: F811
        why = []
        result = self._capturing(board, **{hook: lambda *_: why[0] if why else None})
        board.say(b"ours\r\n")
        time.sleep(0.2)
        start = time.monotonic()
        why.append("gone")
        done = result()
        assert time.monotonic() - start < 10
        assert done.capture.output == "ours"
        assert done.to_dict()["capture"]["ended_early"] == "gone"

    def test_another_boards_output_is_not_captured(
        self, board, monkeypatch  # noqa: F811
    ):
        """The TCP port may be another board's once the console is back."""
        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        moved = []
        result = self._capturing(
            board, lost=lambda strict: "reassigned" if moved else None
        )
        board.say(b"ours\r\n")
        time.sleep(0.2)
        moved.append(1)
        board.drop()
        _until(lambda: board.accepted == 2)
        board.say(b"theirs\r\n")
        done = result()
        assert done.capture.output == "ours"
        assert done.capture_ended == "reassigned"

    def test_a_connection_lost_during_a_check_waits_for_the_next(self):
        listener = expect.Listener()
        checks = []

        def lost(strict):
            assert strict
            checks.append(1)
            if len(checks) == 1:  # it drops once more meanwhile
                listener.lost(None)
                listener.feed(b"theirs")
                return None
            return "reassigned"

        listener.lost(None)  # since the send
        listener.read_while(lambda: None, lost, gaps=0)
        assert listener.recv_within(0) is None
        assert not checks  # nothing to check yet: it may still be reassigned
        listener.feed(b"ours")
        assert listener.recv_within(0) == b"ours\n"  # cut by the next drop
        assert listener.recv_within(0) == b""
        assert listener.ended == "reassigned"

    def test_output_is_held_back_while_the_port_cannot_be_checked(self):
        listener = expect.Listener()
        answers = [sqlite3.OperationalError("locked"), None]

        def lost(strict):
            answer = answers.pop(0)
            if answer:
                raise answer

        listener.lost(None)
        listener.feed(b"whose?")
        listener.read_while(lambda: None, lost, gaps=0)
        assert listener.recv_within(0) is None
        assert "couldn't be checked" in listener.ended
        assert listener.recv_within(0) == b"whose?"
        assert listener.ended == ""

    @pytest.mark.parametrize("answer", ["reassigned", None, "error"])
    def test_a_timeout_reports_only_this_boards_output(
        self, board, monkeypatch, answer  # noqa: F811
    ):
        """After a lost connection the port may be another board's."""
        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)

        def lost(strict):
            assert strict
            if answer == "error":
                raise sqlite3.OperationalError("locked")
            return answer

        job = ExpectSend.build(expect="F11", keys=["F11"], expect_timeout=1)
        listener = listen(HOST, board.port)
        try:
            _until(lambda: board.client is not None)
            board.drop()
            _until(lambda: board.accepted == 2)
            board.say(b"whose?\r\n")
            _until(lambda: listener.pending)
            with pytest.raises(NotSentError) as e:
                job.run(listener, lost=lost)
        finally:
            stop_listening(listener)
        if answer == "reassigned":
            assert e.value.code == "stopped" and not e.value.details
        else:
            assert e.value.code == "expect_timeout"
            said = "whose?" if answer is None else ""
            assert e.value.details["last_output"] == said

    def test_a_line_cut_by_a_lost_connection_does_not_go_on(self, board):  # noqa: F811
        listener = listen(HOST, board.port)
        job = ExpectSend.build(expect="Press F11", keys=["F11"], expect_timeout=1)
        try:
            board.say(b"Press F")
            _until(lambda: listener.pending)
            board.drop()
            _until(lambda: board.accepted == 2)
            board.say(b"11 to enter\n")
            with pytest.raises(NotSentError) as e:
                job.run(listener)
        finally:
            stop_listening(listener)
        assert e.value.details["last_output"] == "Press F\n11 to enter"
        assert board.received == b""

    def test_the_last_checks_come_after_waiting_to_write(self, board):  # noqa: F811
        """Another call may be writing to the console meanwhile."""
        cancelled = []
        job = ExpectSend.build(expect="F11", keys=["F11"], expect_timeout=15)
        listener = listen(HOST, board.port)

        def run():
            try:
                return job.run(
                    listener, abandoned=lambda: cancelled[0] if cancelled else None
                )
            except NotSentError as e:
                return e.code

        try:
            with listener.reader._write_lock:
                result = _in_background(run)
                board.say(b"F11")
                _until(lambda: listener.arrived_at)
                time.sleep(0.1)  # it now waits for the lock
                cancelled.append("cancelled")
            assert result() == "cancelled"
        finally:
            stop_listening(listener)
        assert board.received == b""

    def test_a_match_from_a_connection_since_replaced(self, board):  # noqa: F811
        """The board may be in another state: the keys aren't for it."""
        job = ExpectSend.build(expect="F11", keys=["F11"], expect_timeout=15)
        listener = listen(HOST, board.port)

        def run():
            try:
                return job.run(listener)
            except console.ConsoleError as e:
                return str(e)

        try:
            with listener.reader._write_lock:
                result = _in_background(run)
                board.say(b"F11")
                _until(lambda: listener.arrived_at)
                board.drop()
                _until(lambda: board.accepted == 2 and listener.reader.connected)
            assert "lost between the match and the send" in result()
        finally:
            stop_listening(listener)
        assert board.received == b""

    def test_output_while_the_write_is_set_up_is_no_response(self, board):  # noqa: F811
        class Target:
            def run_shared(self, action, fn, summary):
                board.say(b"UEFI SD Device\r\n")
                _until(lambda: listener.pending)
                return fn(lambda: None)

        job = ExpectSend.build(
            expect="F11", keys=["F11"], capture_timeout=0.3, capture_until="UEFI"
        )
        listener = listen(HOST, board.port)
        try:
            board.say(b"F11\r\n")
            result = job.run(listener, target=Target())
        finally:
            stop_listening(listener)
        assert result.output_before_send == "UEFI SD Device"
        assert not result.capture.pattern_matched

    def test_a_refusal_before_the_send(self, board):  # noqa: F811
        def refuse(sending):
            if sending:
                raise NotSentError("claim_lost", "gone")

        with pytest.raises(NotSentError, match="gone"):
            self._run(board, [b"F11"], expect="F11", refusal=refuse)
        assert board.received == b""

    def test_abandoned(self, board):  # noqa: F811
        """Also when the prompt and the cancellation come together."""
        with pytest.raises(NotSentError, match="cancelled"):
            self._run(board, [b"F11"], expect="F11", abandoned=lambda: "cancelled")
        assert board.received == b""

    def test_capture_takes_only_the_response(self, board):  # noqa: F811
        """What came before the send can't satisfy capture_until."""
        board.on_receive = lambda data: board.say(b"UEFI SD Device\r\n")
        result = self._run(
            board,
            [b"Press F11\r\nUEFI SD Device (old)\r\npartial"],
            expect="F11",
            capture_timeout=5,
            capture_until="UEFI SD",
        )
        assert result.matched_line == "Press F11"
        assert result.output_before_send == "UEFI SD Device (old)\npartial"
        assert result.capture.output == "UEFI SD Device"
        assert result.capture.pattern_matched

    def test_survives_a_dropped_connection(self, board):  # noqa: F811
        """A USB console powered by its board goes away in a power cycle."""
        job = ExpectSend.build(expect="F11", keys=["F11"], expect_timeout=10)
        listener = listen(HOST, board.port)
        try:
            result = _in_background(lambda: job.run(listener))
            _until(lambda: board.client is not None)
            board.drop()
            _until(lambda: board.accepted == 2)
            board.say(b"F11")
            assert result().gaps == 1
        finally:
            stop_listening(listener)

    def test_output_right_after_connecting_counts(
        self, board, monkeypatch  # noqa: F811
    ):
        """The console may print the prompt before the wait has begun."""
        real = console.ConsoleReader.start

        def start(reader, **kwargs):
            real(reader, **kwargs)
            board.say(b"F11")
            time.sleep(0.3)

        monkeypatch.setattr(console.ConsoleReader, "start", start)
        result = self._run(board, [], expect="F11")
        assert result.bytes_sent == 5
        assert result.waited_seconds == 0  # not negative

    def test_console_in_use(self, board):  # noqa: F811
        with socket.create_connection((HOST, board.port)):
            _until(lambda: board.client is not None)
            with pytest.raises(console.ConsoleInUseError, match="in use"):
                listen(HOST, board.port)

    def test_console_taken_during_the_wait(self, board):  # noqa: F811
        job = ExpectSend.build(expect="F11", keys=["F11"], expect_timeout=20)
        listener = listen(HOST, board.port)
        try:
            _until(lambda: board.client is not None)
            start = time.monotonic()
            with patch.object(
                console,
                "_connect",
                side_effect=console.ConsoleInUseError("Port already in use"),
            ):
                board.drop()
                with pytest.raises(console.ConsoleInUseError):
                    job.run(listener)
            assert time.monotonic() - start < 10
        finally:
            stop_listening(listener)

    def test_console_that_never_comes_up(self):
        with socket.create_server((HOST, 0)) as closed:
            port = closed.getsockname()[1]
        job = ExpectSend.build(expect="F11", keys=["F11"], expect_timeout=0.2)
        listener = listen(HOST, port)
        try:
            with pytest.raises(console.ConsoleError, match="Cannot connect"):
                job.run(listener)
        finally:
            stop_listening(listener)

    @pytest.mark.parametrize(
        "kwargs, message",
        [
            ({"expect": ""}, "expect can't be empty"),
            ({"expect": "("}, "expect is not a valid regex"),
            ({"capture_until": "("}, "needs capture_timeout"),
            (
                {"capture_until": "(", "capture_timeout": 1},
                "capture_until is not a valid regex",
            ),
            ({"keys": None}, "nothing to send"),
            ({"keys": []}, "nothing to send"),
            ({"keys": None, "data_hex": ""}, "nothing to send"),
            ({"keys": ["F13"]}, "unknown key"),
            ({"within_ms": 0}, "within_ms must be over 0"),
            ({"expect_timeout": float("nan")}, "expect_timeout"),
            ({"expect_timeout": 3601}, "at most 3600"),
            ({"capture_timeout": -1}, "capture_timeout"),
        ],
    )
    def test_bad_arguments(self, kwargs, message):
        with pytest.raises(ValueError, match=message):
            ExpectSend.build(**{"expect": "x", "keys": ["F11"], **kwargs})

    def test_newline_alone_is_something_to_send(self):
        assert ExpectSend.build(expect="x", newline=True).parts == [b"\r\n"]
        assert ExpectSend.build(expect="x", data="root").parts == [b"root\r\n"]


def _call(**kwargs):
    kwargs.setdefault("expect", "F11")
    kwargs.setdefault("keys", ["F11"])
    kwargs.setdefault("expect_timeout", 15)
    return json.loads(mcp_server.serial_expect_send(port_name="test-sbc-1", **kwargs))


def _sends(manager):  # noqa: F811
    return [e for e in audit.query_events(manager.db) if e["action"] == "serial_send"]


@pytest.fixture
def waiting(lab, board, _skip_destructive_confirmation):  # noqa: F811
    """Start a call; returns its result function once it listens."""

    def start(**kwargs):
        result = _in_background(lambda: _call(**kwargs))
        _waiting(board)
        return result

    yield start
    assert not _keepalive_threads()


class TestTool:
    def test_sends_and_records_it(self, lab, board, waiting):  # noqa: F811
        _claim_as_caller()
        board.on_receive = lambda data: board.say(b"Boot Manager\r\n")
        result = waiting(
            within_ms=20000, capture_timeout=5, capture_until="Boot Manager"
        )
        board.say(PROMPT)
        answer = result()
        assert answer["sent"] and answer["deadline_met"]
        assert 0 <= answer["send_delay_ms"] <= answer["within_ms"] == 20000
        assert answer["capture"]["pattern_matched"]
        assert board.received == F11
        (event,) = _sends(lab.manager)
        assert (event["entity_name"], event["result"]) == ("test-sbc-1", "ok")
        details = event["details"]
        assert (details if isinstance(details, dict) else json.loads(details))[
            "bytes_sent"
        ] == 5

    def test_timeout_is_not_recorded_as_a_send(self, lab, board):  # noqa: F811
        answer = _call(expect_timeout=0.2)
        assert (answer["sent"], answer["error"]) == (False, "expect_timeout")
        assert "Nothing was sent" in answer["message"]
        assert board.received == b"" and _sends(lab.manager) == []

    def test_the_lock_is_free_during_the_wait(
        self, lab, board, waiting, monkeypatch  # noqa: F811
    ):
        """Also for the send: another board's flash may hold the lock."""
        result = waiting()
        assert mcp_server._HARDWARE_LOCK.acquire(timeout=5)
        try:
            board.say(b"F11")
            assert result()["sent"]
        finally:
            mcp_server._HARDWARE_LOCK.release()

    def test_other_calls_share_the_console(self, board, waiting):  # noqa: F811
        result = waiting()
        sent = mcp_server.serial_send(port_name="test-sbc-1", data="hi")
        assert sent.startswith("Sent 4 bytes")
        _until(lambda: board.received == b"hi\r\n")
        board.say(b"F11")
        assert result()["sent"]
        assert (board.accepted, board.refused) == (1, 0)

    def test_claim_released_during_the_wait(self, lab, board, waiting):  # noqa: F811
        """It ends by itself, so the next holder finds the console free."""
        _claim_as_caller()
        result = waiting()
        lab.manager.force_release_claim("test-sbc-1", reason="r")
        answer = result()
        assert (answer["sent"], answer["error"]) == (False, "claim_lost")
        assert board.received == b""

    @pytest.mark.parametrize("during", ["wait", "send"])
    def test_claimed_by_another(
        self, lab, board, waiting, monkeypatch, during  # noqa: F811
    ):
        if during == "send":  # no check comes before the match
            monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        result = waiting()
        _claim_as_other(lab.manager)
        if during == "send":
            board.say(b"F11")
        answer = result()
        assert (answer["sent"], answer["error"]) == (False, "sbc_claimed")
        assert answer["claim"]["agent_name"] == "other-agent"
        assert board.received == b"" and _sends(lab.manager) == []

    def test_claimed_before_the_call(self, lab, board):  # noqa: F811
        _claim_as_other(lab.manager)
        answer = _call()
        assert (answer["sent"], answer["error"]) == (False, "sbc_claimed")
        assert board.accepted == 0

    def test_a_boot_test_took_the_board(
        self, board, waiting, monkeypatch  # noqa: F811
    ):
        result = waiting()
        busy = json.dumps({"error": "board_busy", "message": "Boot test"})
        monkeypatch.setattr(mcp_server, "_check_claim", lambda *a, **k: busy)
        board.say(b"F11")
        assert result()["error"] == "board_busy"
        assert board.received == b""

    def test_goes_on_when_the_board_is_renamed(self, lab, board, waiting):  # noqa: F811
        _claim_as_caller()
        result = waiting()
        sbc = lab.manager.get_sbc_by_name("test-sbc-1")
        lab.manager.update_sbc(sbc.id, name="renamed")
        time.sleep(0.2)  # some checks go by
        board.say(b"F11")
        assert result()["sent"]
        (event,) = _sends(lab.manager)
        assert event["entity_name"] == "renamed"

    @pytest.mark.parametrize("claims_on", [True, False])
    def test_a_boot_test_on_the_renamed_board(
        self, lab, board, waiting, monkeypatch, claims_on  # noqa: F811
    ):
        """The last check is of the board, not of the name it had."""
        lab.config.claims.enabled = claims_on
        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        result = waiting()
        sbc = lab.manager.get_sbc_by_name("test-sbc-1")
        lab.manager.update_sbc(sbc.id, name="renamed")
        lab.manager.create_sbc(name="test-sbc-1", project="another board")
        busy = SimpleNamespace(id="bt-1", sbc_name="renamed", running=True)
        monkeypatch.setattr(
            mcp_server,
            "_BOOT_TESTS",
            SimpleNamespace(
                stopping=None,
                all=lambda: [busy],
                running_on=lambda sbc_id: busy if sbc_id == sbc.id else None,
            ),
        )
        board.say(b"F11")
        assert result()["error"] == "board_busy"
        assert board.received == b""

    def test_the_renamed_board_was_claimed(
        self, lab, board, waiting, monkeypatch  # noqa: F811
    ):
        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        result = waiting()
        sbc = lab.manager.get_sbc_by_name("test-sbc-1")
        _claim_as_other(lab.manager)
        lab.manager.update_sbc(sbc.id, name="renamed")
        board.say(b"F11")
        answer = result()
        assert (answer["error"], answer["sbc_name"]) == ("sbc_claimed", "renamed")
        assert board.received == b""

    def test_renamed_during_the_last_check(
        self, lab, board, waiting, monkeypatch  # noqa: F811
    ):
        """Between looking up its name and checking that name."""
        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        result = waiting()
        sbc = lab.manager.get_sbc_by_name("test-sbc-1")
        checked = []

        def check(manager, name, **kwargs):  # noqa: F811
            checked.append(name)
            if len(checked) == 1:
                manager.update_sbc(sbc.id, name="renamed")
                return None
            return json.dumps({"error": "board_busy", "message": "Boot test"})

        monkeypatch.setattr(mcp_server, "_check_claim", check)
        board.say(b"F11")
        assert result()["error"] == "board_busy"
        assert checked == ["test-sbc-1", "renamed"]
        assert board.received == b""

    def test_deleted_during_the_last_check(
        self, lab, board, waiting, monkeypatch  # noqa: F811
    ):
        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        lab.config.claims.enabled = False
        result = waiting()
        sbc = lab.manager.get_sbc_by_name("test-sbc-1")
        monkeypatch.setattr(
            mcp_server,
            "_check_claim",
            lambda m, name, **k: m.delete_sbc(sbc.id) and None,
        )
        board.say(b"F11")
        answer = result()
        assert (answer["sent"], answer["error"]) == (False, "stopped")
        assert board.received == b""

    def test_a_check_that_fails_sends_nothing(
        self, board, waiting, monkeypatch  # noqa: F811
    ):
        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        result = waiting()

        def down(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(mcp_server, "_check_claim", down)
        board.say(b"F11")
        answer = result()
        assert (answer["sent"], answer["error"]) == (False, "claim_unchecked")
        assert board.received == b""

    def test_console_in_use(self, board, lab):  # noqa: F811
        with socket.create_connection((HOST, board.port)):
            _until(lambda: board.client is not None)
            answer = _call()
        assert (answer["sent"], answer["error"]) == (False, "console_unavailable")
        assert "in use" in answer["message"]

    def test_a_console_gone_before_the_write_is_not_recorded(
        self, lab, board, waiting, monkeypatch  # noqa: F811
    ):
        def gone(reader, send):
            raise console.ConsoleError("The console is not connected")

        monkeypatch.setattr(console.ConsoleReader, "write", gone)
        result = waiting()
        board.say(b"F11")
        assert result()["error"] == "console_unavailable"
        assert _sends(lab.manager) == []

    def test_a_console_lost_during_the_last_check(
        self, lab, board, waiting, monkeypatch  # noqa: F811
    ):
        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        result = waiting()
        reader = console._CONSOLES[("localhost", board.port)]
        real = mcp_server._check_claim

        def check(*args, **kwargs):
            sock = reader._sock
            board.drop()
            _until(lambda: reader._sock is not sock)
            return real(*args, **kwargs)

        monkeypatch.setattr(mcp_server, "_check_claim", check)
        board.say(b"F11")
        answer = result()
        assert (answer["sent"], answer["error"]) == (False, "console_unavailable")
        assert _sends(lab.manager) == []

    def test_a_port_that_cannot_be_read_sends_nothing(
        self, lab, board, waiting, monkeypatch  # noqa: F811
    ):
        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        result = waiting()

        def down(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(lab.manager, "get_serial_port", down)
        board.say(b"F11")
        assert result()["error"] == "claim_unchecked"
        assert board.received == b""

    def test_the_port_was_reassigned(self, lab, board, waiting):  # noqa: F811
        result = waiting()
        lab.manager.db.execute_modify("UPDATE serial_ports SET device_path = '/x'")
        assert result()["error"] == "stopped"
        assert board.received == b""

    def test_a_write_that_fails_part_way(
        self, board, waiting, monkeypatch  # noqa: F811
    ):
        """It doesn't claim that nothing was sent."""

        def broken(sock, parts):
            raise OSError("connection reset")

        monkeypatch.setattr(expect, "_write", broken)
        result = waiting()
        board.say(b"F11")
        answer = result()
        assert (answer["sent"], answer["error"]) == (None, "send_failed")
        assert "Some of the data may have been sent" in answer["message"]

    def test_the_server_exits(self, board, waiting):  # noqa: F811
        result = waiting()
        with patch.object(mcp_server._BOOT_TESTS, "stopping", "shutting down"):
            assert result()["error"] == "cancelled"
        assert board.received == b""

    def test_unknown_port_and_bad_arguments(self, lab):  # noqa: F811
        answer = json.loads(
            mcp_server.serial_expect_send(port_name="nope", expect="x", keys=["F11"])
        )
        assert answer["error"] == "unknown_port"
        assert _call(expect="(")["error"] == "bad_arguments"

    def test_a_cancelled_call_sends_nothing(self, lab, board):  # noqa: F811
        """Through the SDK, as a client that gives up mid-wait."""
        from mcp import Client

        lab.config.mcp.confirm_destructive = False
        arguments = {
            "port_name": "test-sbc-1",
            "expect": "F11",
            "keys": ["F11"],
            "expect_timeout": 15,
        }

        async def main():
            with anyio.fail_after(20):
                async with Client(mcp_server.mcp) as client:
                    async with anyio.create_task_group() as tasks:
                        tasks.start_soon(
                            client.call_tool, "serial_expect_send", arguments
                        )
                        await anyio.to_thread.run_sync(_waiting, board)
                        tasks.cancel_scope.cancel()
                    # The wait ends by itself, not at its timeout
                    await anyio.to_thread.run_sync(
                        _until, lambda: not console._CONSOLES
                    )

        anyio.run(main)
        assert board.received == b""


class TestConfirmation:
    @pytest.fixture(autouse=True)
    def _skip_destructive_confirmation(self):  # noqa: F811
        """Leave the confirmation on."""

    def test_one_token_covers_the_wait_and_the_send(self, lab, board):  # noqa: F811
        lab.config.mcp.confirm_destructive = True
        plan = _call()
        assert plan["status"] == "confirmation_required"
        assert plan["will_do"]["bytes_hex"] == "1b 5b 32 33 7e"
        assert "'F11'" in plan["will_do"]["when"]
        assert board.accepted == 0
        result = _in_background(lambda: _call(confirm_token=plan["confirm_token"]))
        _waiting(board)
        board.say(b"F11")
        assert result()["sent"]

    def test_bad_arguments_get_no_token(self, lab):  # noqa: F811
        lab.config.mcp.confirm_destructive = True
        answer = mcp_server.serial_expect_send(port_name="test-sbc-1", expect="x")
        assert answer.startswith("Error: nothing to send")


class TestCli:
    @pytest.fixture
    def run(self, tmp_path, board):  # noqa: F811
        from labctl.cli import main
        from labctl.core.manager import get_manager
        from labctl.core.models import PortType

        config = tmp_path / "config.yaml"
        config.write_text(f"database_path: {tmp_path / 'cli.db'}\n")
        manager = get_manager(tmp_path / "cli.db")  # noqa: F811
        sbc = manager.create_sbc(name="pi", project="test")
        manager.assign_serial_port(
            sbc.id, PortType.CONSOLE, "/dev/lab/x", tcp_port=board.port
        )

        def run(*args):
            return CliRunner().invoke(
                main, ["-c", str(config), "serial", "expect-send", "pi", *args]
            )

        run.manager = manager
        return run

    def test_sends(self, run, board):  # noqa: F811
        board.on_receive = lambda data: board.say(b"Password:")
        result = _in_background(
            lambda: run("login:", "root", "-c", "5", "-u", "Password")
        )
        board.say(b"pi login: ")
        done = result()
        assert done.exit_code == 0, done.output
        assert "Password:" in done.output
        assert "sent 6 bytes" in done.output
        assert board.received == b"root\r\n"
        assert len(_sends(run.manager)) == 1

    def test_timeout_exits_1(self, run, board):  # noqa: F811
        done = run("login:", "-k", "F11", "-t", "0.2")
        assert done.exit_code == 1
        assert "Nothing was sent" in done.output
        assert board.received == b"" and _sends(run.manager) == []

    def test_claimed_during_the_wait(self, run, board):  # noqa: F811
        result = _in_background(lambda: run("login:", "root"))
        _waiting(board)
        run.manager.claim_sbc(
            sbc_name="pi",
            agent_name="other",
            session_id="s",
            session_kind="mcp-http",
            duration_seconds=600,
            reason="r",
        )
        done = result()
        assert done.exit_code == 1
        assert "now claimed by 'other'" in done.output
        assert board.received == b""

    def test_the_port_was_reassigned(self, run, board, monkeypatch):  # noqa: F811
        """The match may be another board's by then."""
        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        result = _in_background(lambda: run("login:", "root"))
        _waiting(board)
        run.manager.db.execute_modify("UPDATE serial_ports SET device_path = '/x'")
        board.say(b"login:")
        done = result()
        assert done.exit_code == 1
        assert "removed or reassigned" in done.output
        assert board.received == b"" and _sends(run.manager) == []

    @pytest.mark.parametrize("claimed", [False, True])
    def test_the_board_was_renamed(
        self, run, board, monkeypatch, claimed  # noqa: F811
    ):
        if claimed:  # only the last check is to find it
            monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        result = _in_background(lambda: run("login:", "-k", "F11"))
        _waiting(board)
        sbc = run.manager.get_sbc_by_name("pi")
        run.manager.update_sbc(sbc.id, name="renamed")
        if claimed:
            run.manager.claim_sbc(
                sbc_name="renamed",
                agent_name="other",
                session_id="s",
                session_kind="mcp-http",
                duration_seconds=600,
                reason="r",
            )
        time.sleep(0.2)
        board.say(b"login:")
        done = result()
        assert done.exit_code == int(claimed), done.output
        assert board.received == (b"" if claimed else F11)

    @pytest.mark.parametrize("read", ["get_serial_port", "check_claim"])
    def test_a_failed_last_check_sends_nothing(
        self, run, board, monkeypatch, read  # noqa: F811
    ):
        from labctl.core.manager import ResourceManager

        monkeypatch.setattr(expect, "CHECK_SECONDS", 60)
        result = _in_background(lambda: run("login:", "root"))
        _waiting(board)

        def down(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(ResourceManager, read, down)
        board.say(b"login:")
        done = result()
        assert done.exit_code == 1
        assert "couldn't be checked" in done.output
        assert board.received == b""

    def test_nothing_to_send_is_a_usage_error(self, run, board):  # noqa: F811
        done = run("login:")
        assert done.exit_code == 2
        assert "nothing to send" in done.output
        assert board.accepted == 0
