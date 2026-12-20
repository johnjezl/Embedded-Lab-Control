"""A capture that stops on a pattern ends with a whole line (#137).

Both ways to capture (capture_serial_output, and send_serial_data with a
capture) run against a fake ser2net that sends its output in steps.
"""

import socket
import threading
import time

import pytest

from labctl.serial import capture
from labctl.serial.capture import (
    LINE_GRACE_SECONDS,
    capture_serial_output,
    send_serial_data,
)


class ScriptedServer:
    """Accepts one client, then runs ``steps``: bytes are sent, numbers are
    slept. The connection stays open until the client closes it, unless
    ``close`` is given. With ``greeting`` that is sent on connect, and the
    steps wait for the client's data."""

    def __init__(self, steps, wait_for_data=False, greeting=b"", close=False):
        self.steps, self.close = steps, close
        self.wait_for_data, self.greeting = wait_for_data, greeting
        self.greeted = threading.Event()
        self.sock = socket.create_server(("localhost", 0))
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.sock.close()
        self.thread.join(timeout=5)

    def _serve(self):
        try:
            client, _ = self.sock.accept()
            with client:
                client.settimeout(10)
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if self.greeting:
                    client.sendall(self.greeting)
                    self.greeted.set()
                if self.wait_for_data:
                    client.recv(4096)
                for step in self.steps:
                    if isinstance(step, bytes):
                        client.sendall(step)
                    else:
                        time.sleep(step)
                if not self.close:
                    while client.recv(4096):
                        pass
        except OSError:
            pass  # the client has what it wanted


@pytest.fixture(params=["capture", "send"])
def run(request):
    """run(steps, pattern, timeout) -> (CaptureResult, wall seconds)"""

    def _run(steps, pattern, timeout=5.0, close=False):
        sending = request.param == "send"
        with ScriptedServer(steps, wait_for_data=sending, close=close) as server:
            start = time.monotonic()
            if sending:
                result = send_serial_data(
                    "localhost",
                    server.port,
                    "cmd",
                    capture_timeout=timeout,
                    capture_until=pattern,
                ).capture
            else:
                result = capture_serial_output(
                    "localhost", server.port, timeout=timeout, until_pattern=pattern
                )
            return result, time.monotonic() - start

    return _run


@pytest.fixture
def long_grace(monkeypatch):
    """For lines that do end: a stalled test machine doesn't cut them."""
    monkeypatch.setattr(capture, "LINE_GRACE_SECONDS", 4.0)


def test_match_on_a_partial_line_gets_the_rest(run, long_grace):
    result, wall = run(
        [b"bye\r\nPowering off. To start t", 0.05, b"he board", 0.05, b" again\r\n"],
        "Powering off",
    )
    assert result.output == "bye\nPowering off. To start the board again"
    assert result.lines == 2
    assert result.pattern_matched
    assert wall < 2


def test_what_follows_the_finished_line_is_not_started(run, long_grace):
    """No cut-off line may take the matched one's place."""
    result, _ = run([b"Powering o", b"ff. N", 0.05, b"ow\r\nnext li"], "Powering off")
    assert result.output == "Powering off. Now"


def test_prompt_without_newline_returns_promptly(run):
    result, wall = run([b"booting\r\nslmos> "], "slmos>", timeout=10.0)
    assert result.output == "booting\nslmos>"
    assert result.pattern_matched
    assert wall < 3  # the grace period, not the timeout
    # The grace period isn't part of the time to the match (the boot time)
    assert result.elapsed_seconds < wall


def test_match_on_a_full_line_does_not_wait(run, monkeypatch):
    monkeypatch.setattr(capture, "LINE_GRACE_SECONDS", 5.0)
    result, wall = run([b"one\r\ndone\r\n"], "^done$", timeout=10.0)
    assert result.output == "one\ndone"
    assert result.pattern_matched
    assert wall < 3


def test_lines_received_with_the_match_are_kept_whole(run, long_grace):
    result, _ = run([b"done\r\nafter\r\nla", 0.05, b"st\r\n"], "^done$")
    assert result.output == "done\nafter\nlast"
    assert result.lines == 3


@pytest.mark.parametrize(
    "tail, expected",
    [
        (1, "match\na\nb\nc"),
        (2, "match\na\nb\nc"),
        (5, "old\nmatch\na\nb\nc"),
        (9, "older\nold\nmatch\na\nb\nc"),
    ],
)
@pytest.mark.parametrize("end", [b"c\r\n", b"c"])
def test_tail_keeps_the_matched_line(tail, expected, end):
    """Lines that arrived with the match don't push it out of the tail."""
    with ScriptedServer([b"older\r\nold\r\nmatch\r\na\r\nb\r\n" + end]) as server:
        result = capture_serial_output(
            "localhost", server.port, timeout=5.0, until_pattern="match", tail=tail
        )
    assert result.pattern_matched
    assert result.output == expected
    assert result.lines == len(expected.splitlines())


@pytest.mark.parametrize("tail, expected", [(0, "a\nb\nc"), (2, "b\nc")])
def test_tail_without_a_match(tail, expected):
    with ScriptedServer([b"a\r\nb\r\nc\r\n"], close=True) as server:
        result = capture_serial_output("localhost", server.port, tail=tail)
    assert result.output == expected


def test_negative_tail_is_refused():
    with pytest.raises(ValueError, match="negative"):
        capture_serial_output("localhost", 1, tail=-20)


def test_tail_with_a_match_on_the_last_line():
    with ScriptedServer([b"one\r\ntwo\r\nslmos> "]) as server:
        result = capture_serial_output(
            "localhost", server.port, timeout=5.0, until_pattern="slmos>", tail=1
        )
    assert result.output == "slmos>"


def test_finishing_the_line_stays_within_the_timeout(run, monkeypatch):
    """The line goes on for longer than the timeout."""
    monkeypatch.setattr(capture, "LINE_GRACE_SECONDS", 30.0)
    result, wall = run([b"match"] + [0.05, b"."] * 60, "match", timeout=1.0)
    assert result.pattern_matched
    assert result.output.startswith("match.")
    assert wall < 2.5


def test_a_line_that_goes_on_is_cut_at_the_grace_period(run):
    """The grace period is for the line, not for each piece of it."""
    result, wall = run([b"match"] + [0.05, b"."] * 100, "match", timeout=10.0)
    assert result.pattern_matched
    assert result.output.startswith("match.")
    assert wall < 4
    assert LINE_GRACE_SECONDS < 0.5


def test_connection_closed_after_the_match(run):
    result, wall = run([b"Powering off. To st"], "Powering off", close=True)
    assert result.pattern_matched
    assert result.output == "Powering off. To st"
    assert wall < 3


def test_connection_error_after_the_match_keeps_it(monkeypatch):
    """A reset while the line is being finished must not turn the match
    into "Cannot connect"."""
    chunks = iter([b"Powering off. To st", ConnectionResetError("reset")])

    def recv(sock, seconds):
        item = next(chunks)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(capture, "_recv_within", recv)
    with ScriptedServer([]) as server:
        result = capture_serial_output(
            "localhost", server.port, timeout=5.0, until_pattern="Powering off"
        )
    assert result.pattern_matched
    assert result.output == "Powering off. To st"


def test_timeout_without_a_match_keeps_the_partial_line(run):
    result, wall = run([b"one\r\ntwo"], "never", timeout=0.5)
    assert result.output == "one\ntwo"
    assert not result.pattern_matched
    assert 0.4 < wall < 2.5


def test_send_still_drains_stale_output_first(monkeypatch):
    with ScriptedServer(
        [b"fresh ok\r\n"], wait_for_data=True, greeting=b"stale ok\r\n"
    ) as server:

        class ConnectedOnceGreeted(socket.socket):
            """The stale output is there before the (short) drain starts."""

            def connect(self, address):
                super().connect(address)
                assert server.greeted.wait(5)

        monkeypatch.setattr(capture.socket, "socket", ConnectedOnceGreeted)
        result = send_serial_data(
            "localhost", server.port, "cmd", capture_timeout=5.0, capture_until="ok"
        )
    assert result.capture.output == "fresh ok"
