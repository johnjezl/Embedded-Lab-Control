"""The shared console reader and captures to a file (#133), against a
stand-in for ser2net that takes one connection at a time."""

import contextlib
import json
import os
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from labctl.serial import console, file_capture
from labctl.serial.boot_test import OffTime, run_boot_test
from labctl.serial.capture import capture_serial_output, send_serial_data
from labctl.serial.file_capture import FileCapture
from tests.unit.test_mcp_claim_keepalive import (  # noqa: F401 (fixtures)
    _claim_as_caller,
    keepalive_env,
)
from tests.unit.test_mcp_server import (  # noqa: F401 (fixtures)
    _skip_destructive_confirmation,
    manager,
    populated_manager,
)

HOST = "127.0.0.1"


def _until(condition, seconds=10.0):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


class FakeSer2net:
    """One console port: a second connection is told so and hung up on."""

    def __init__(self):
        self._listener = socket.create_server((HOST, 0))
        self.port = self._listener.getsockname()[1]
        self.client = None
        self.received = b""
        self.accepted = 0
        self.refused = 0
        self.on_receive = None
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            if self.client is not None:
                self.refused += 1
                sock.sendall(b"Port already in use\r\n")
                sock.close()
                continue
            self.accepted += 1
            self.client = sock
            threading.Thread(target=self._read, args=(sock,), daemon=True).start()

    def _read(self, sock):
        while True:
            try:
                data = sock.recv(4096)
            except OSError:
                data = b""
            if not data:
                if self.client is sock:
                    self.client = None
                sock.close()
                return
            self.received += data
            if self.on_receive:
                self.on_receive(data)

    def say(self, data: bytes):
        _until(lambda: self.client is not None)
        self.client.sendall(data)

    def drop(self):
        self.client.shutdown(socket.SHUT_RDWR)

    def close(self):
        self._listener.close()
        client = self.client
        if client is not None:
            with contextlib.suppress(OSError):  # it may hang up just now
                client.shutdown(socket.SHUT_RDWR)


@pytest.fixture
def board():
    server = FakeSer2net()
    yield server
    server.close()
    assert not console._CONSOLES, "a console reader was left open"


@pytest.fixture(autouse=True)
def _quick_checks(monkeypatch):
    monkeypatch.setattr(file_capture, "CHECK_SECONDS", 0.05)
    monkeypatch.setattr(console, "RECONNECT_SECONDS", 0.05)


def _capture(board, path, **kwargs):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    kwargs.setdefault("max_seconds", 60)
    return FileCapture(
        port_name="pi",
        sbc_name="pi",
        path=str(path),
        fd=fd,
        host=HOST,
        tcp_port=board.port,
        **kwargs,
    )


class TestFileCapture:
    def test_raw_bytes_as_they_come(self, board, tmp_path):
        out = tmp_path / "out"
        capture = _capture(board, out).start()
        board.say(b"\x1b[2J\xff\x00a\r\n")
        _until(lambda: out.stat().st_size == 9)  # before the capture ends
        capture.stop()
        assert out.read_bytes() == b"\x1b[2J\xff\x00a\r\n"
        info = capture.to_dict()
        assert (info["status"], info["bytes"]) == ("ended", 9)
        assert (info["end_reason"], info["gaps"]) == ("stopped", [])
        assert info["started_at"] < info["ended_at"]

    def test_a_lost_connection_is_a_gap(self, board, tmp_path):
        out = tmp_path / "out"
        capture = _capture(board, out).start()
        board.say(b"one ")
        _until(lambda: capture.bytes_written == 4)
        board.drop()
        _until(lambda: capture.gaps and capture.gaps[0]["back_at"])
        board.say(b"two")
        _until(lambda: capture.bytes_written == 7)
        capture.stop()
        assert out.read_bytes() == b"one two"
        (gap,) = capture.to_dict()["gaps"]
        assert gap["at_byte"] == 4 and gap["lost_at"] < gap["back_at"]

    def test_an_outage_that_never_ends_is_a_gap(self, board, tmp_path):
        capture = _capture(board, tmp_path / "out").start()
        board.close()
        _until(lambda: capture.gaps)
        assert capture.to_dict()["connected"] is False
        capture.stop()
        (gap,) = capture.to_dict()["gaps"]
        assert gap["back_at"] is None

    def test_a_server_that_keeps_hanging_up_is_not_hammered(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(console, "RECONNECT_SECONDS", 0.2)
        monkeypatch.setattr(file_capture, "LISTED_GAPS", 2)
        accepted = []
        with socket.create_server((HOST, 0)) as listener:

            def serve():
                while True:
                    try:
                        sock, _ = listener.accept()
                    except OSError:
                        return
                    accepted.append(1)
                    sock.sendall(b"banner\r\n")
                    sock.close()

            threading.Thread(target=serve, daemon=True).start()
            port = listener.getsockname()[1]
            capture = _capture(SimpleNamespace(port=port), tmp_path / "out").start()
            time.sleep(1.1)
            capture.stop()
            listener.shutdown(socket.SHUT_RDWR)
        assert 3 <= len(accepted) <= 7
        info = capture.to_dict()
        assert len(info["gaps"]) == 2 and info["gap_count"] >= 3

    def test_time_limit(self, board, tmp_path):
        capture = _capture(board, tmp_path / "out", max_seconds=0.2).start()
        _until(lambda: not capture.running)
        assert "time limit" in capture.end_reason

    def test_ends_when_its_check_says_so(self, board, tmp_path):
        why = []
        ended = MagicMock()
        capture = _capture(
            board,
            tmp_path / "out",
            check=lambda: why[0] if why else None,
            on_end=ended,
        ).start()
        why.append("claim lost")
        _until(lambda: not capture.running)
        assert capture.end_reason == "claim lost"
        ended.assert_called_once_with()

    def test_ends_before_the_disk_is_full(self, board, tmp_path, monkeypatch):
        capture = _capture(board, tmp_path / "out").start()
        monkeypatch.setattr(FileCapture, "_free_bytes", lambda self: 1000)
        _until(lambda: not capture.running)
        assert "disk space" in capture.end_reason

    def test_a_close_that_fails_still_ends_it(self, board, tmp_path, monkeypatch):
        capture = _capture(board, tmp_path / "out").start()
        real = os.close

        def close(fd):
            real(fd)
            if fd == capture._fd:
                raise OSError(5, "I/O error")

        monkeypatch.setattr(file_capture.os, "close", close)
        capture.stop()
        assert "I/O error" in capture.to_dict()["end_reason"]

    def test_not_started_on_a_full_disk(self, board, tmp_path, monkeypatch):
        monkeypatch.setattr(FileCapture, "_free_bytes", lambda self: 1000)
        with pytest.raises(RuntimeError, match="free"):
            _capture(board, tmp_path / "out").start()

    def test_ends_on_a_write_error(self, board):
        capture = _capture(board, "/dev/full")
        with patch.object(FileCapture, "_free_bytes", return_value=1 << 40):
            capture.start()
            board.say(b"x")
            _until(lambda: not capture.running)
        assert "writing the file failed" in capture.end_reason

    def test_console_in_use_elsewhere(self, board, tmp_path):
        with socket.create_connection((HOST, board.port)):
            _until(lambda: board.client is not None)
            with pytest.raises(console.ConsoleError, match="Port already in use"):
                _capture(board, tmp_path / "out").start()

    def test_a_port_just_closed_is_tried_again(self, board, tmp_path, monkeypatch):
        monkeypatch.setattr(console, "RECONNECT_SECONDS", 0.5)
        other = socket.create_connection((HOST, board.port))
        _until(lambda: board.client is not None)
        real = console._connect

        def connect(host, port):
            try:
                return real(host, port)
            finally:
                other.close()

        monkeypatch.setattr(console, "_connect", connect)
        capture = _capture(board, tmp_path / "out").start()
        capture.stop()
        assert board.refused == 1 and board.accepted == 2

    def test_output_is_not_held_back_by_the_check(self, board):
        threading.Thread(target=board.say, args=(b"no problem",)).start()
        start = time.monotonic()
        sock = console._connect(HOST, board.port)
        assert time.monotonic() - start < console.REFUSAL_WINDOW_SECONDS + 0.2
        assert sock.recv(100) == b"no problem"
        sock.close()

    def test_a_talking_console_is_not_a_refusal(self, board, tmp_path):
        """Output right after connecting stays in the stream."""
        out = tmp_path / "out"
        threading.Thread(target=board.say, args=(b"already talking",)).start()
        capture = _capture(board, out).start()
        _until(lambda: capture.bytes_written == 15)
        capture.stop()
        assert out.read_bytes() == b"already talking"


class TestSharing:
    """Other calls work on a port that is being captured."""

    @pytest.fixture
    def capture(self, board, tmp_path):
        capture = _capture(board, tmp_path / "out").start()
        yield capture
        capture.stop()
        assert (board.accepted, board.refused) == (1, 0)

    def test_serial_capture(self, board, capture):
        threading.Timer(0.2, board.say, [b"hello\r\nlogin: "]).start()
        result = capture_serial_output(HOST, board.port, 5, until_pattern="login:")
        assert result.pattern_matched
        assert result.output == "hello\nlogin:"
        _until(lambda: capture.bytes_written == 14)

    def test_an_outage_is_said(self, board, tmp_path):
        capture = _capture(board, tmp_path / "out").start()
        threading.Timer(0.2, board.drop).start()
        result = capture_serial_output(HOST, board.port, 0.8)
        capture.stop()
        assert "connection was lost 1 time(s)" in result.to_mcp_string()

    def test_serial_send(self, board, capture):
        assert send_serial_data(HOST, board.port, "reboot").bytes_sent == 8
        _until(lambda: board.received == b"reboot\r\n")

    def test_serial_send_and_capture(self, board, capture):
        board.on_receive = lambda data: board.say(b"got " + data)
        result = send_serial_data(
            HOST, board.port, "hi", capture_timeout=5, capture_until="got hi"
        )
        assert result.capture.pattern_matched
        _until(lambda: capture.bytes_written == 8)

    def test_a_port_in_use_elsewhere_is_an_error(self, board):
        """Not "sent", nor the refusal as the board's output."""
        with socket.create_connection((HOST, board.port)):
            _until(lambda: board.client is not None)
            with pytest.raises(RuntimeError, match="in use"):
                send_serial_data(HOST, board.port, "reboot")
            with pytest.raises(RuntimeError, match="in use"):
                send_serial_data(HOST, board.port, "x", capture_timeout=1)
            with pytest.raises(RuntimeError, match="in use"):
                capture_serial_output(HOST, board.port, 1)
        assert board.received == b""

    def test_send_records_only_a_write(self, board, capture):
        touching = MagicMock()
        from labctl.serial.capture import _send_serial_data

        _send_serial_data(HOST, board.port, "x", touching=touching)
        touching.assert_called_once_with()


class TestBootTest:
    def _run(self, board, cycle, off_time=None, **kwargs):
        with patch("labctl.serial.boot_test.time.sleep"):
            return run_boot_test(
                sbc_name="pi",
                expect_pattern="login:",
                tcp_host=HOST,
                tcp_port=board.port,
                power_cycle_fn=cycle,
                off_time=off_time,
                **{"runs": 1, "timeout": 5, **kwargs},
            )

    def test_output_from_power_on_is_kept(self, board, tmp_path):
        """It used to connect 1 s after power-on."""
        off_time = OffTime()

        def cycle():
            off_time(0)
            board.say(b"first line\r\nlogin: ")

        result = self._run(board, cycle, off_time, output_dir=str(tmp_path))
        assert result.passed_count == 1
        assert (tmp_path / "run_01.txt").read_text() == "first line\nlogin:"

    def test_an_old_prompt_does_not_pass_the_run(self, board):
        off_time = OffTime()

        def cycle():
            board.say(b"old login: ")
            time.sleep(0)
            _until(lambda: _buffered(board))
            off_time(0)
            board.say(b"booting\r\n")

        result = self._run(board, cycle, off_time, timeout=0.5)
        assert result.failed_count == 1
        assert result.runs[0].output == "booting"

    def test_run_file_grows_during_the_run(self, board, tmp_path):
        off_time = OffTime()
        seen = []
        path = tmp_path / "run_01.txt"
        path.write_text("an earlier test's")

        def cycle():
            off_time(0)
            board.say(b"early\r\n")
            _until(lambda: path.read_bytes() == b"early\r\n")
            seen.append(True)
            board.say(b"login: ")

        assert self._run(board, cycle, off_time, output_dir=str(tmp_path)).passed_count
        assert seen and path.read_text() == "early\nlogin:"

    def test_console_that_comes_up_with_the_board(self, board):
        """A USB console is away while the board is off."""

        def cycle():
            board.drop()
            _until(lambda: board.accepted >= 2)
            board.say(b"login: ")

        off_time = OffTime()

        def cycle_hooked():
            off_time(0)
            cycle()

        _result = self._run(board, cycle_hooked, off_time)
        assert _result.passed_count == 1
        assert _result.runs[0].console_gaps == 1
        assert "console connection lost 1 time(s)" in _result.format_summary()

    def test_output_before_the_console_is_lost_counts(self, board, tmp_path):
        off_time = OffTime()

        def cycle():
            off_time(0)
            board.say(b"first line\r\nlogin: ")
            _until(lambda: _buffered(board))
            board.close()
            _until(lambda: not console._CONSOLES[(HOST, board.port)].connected)

        result = self._run(board, cycle, off_time, output_dir=str(tmp_path))
        assert result.passed_count == 1
        assert (tmp_path / "run_01.txt").read_text() == "first line\nlogin:"

    def test_console_lost_for_good_is_said(self, board):
        off_time = OffTime()

        def cycle():
            off_time(0)
            board.say(b"half a boot\r\n")
            _until(lambda: _buffered(board))
            board.close()

        result = self._run(board, cycle, off_time, timeout=0.5)
        assert result.failed_count == 1
        assert result.runs[0].output == "half a boot"
        assert "console connection lost 1 time(s)" in result.format_summary()

    def test_console_in_use_elsewhere_leaves_the_board_alone(self, board, tmp_path):
        cycle = MagicMock()
        with socket.create_connection((HOST, board.port)):
            _until(lambda: board.client is not None)
            old = tmp_path / "run_01.txt"
            old.write_text("an earlier test's")
            with pytest.raises(console.ConsoleInUseError, match="not power-cycled"):
                self._run(board, cycle, runs=2, output_dir=str(tmp_path))
        cycle.assert_not_called()
        assert old.read_text() == "an earlier test's"

    def test_console_taken_during_the_test_ends_it(self, board):
        """The runs left would all be refused at once."""
        others = []

        def taken(number, total, run):
            if number > 1:
                return
            board.close()
            reader = console._CONSOLES[(HOST, board.port)]
            _until(lambda: not reader.connected)
            others.append(
                patch.object(
                    console,
                    "_connect",
                    side_effect=console.ConsoleInUseError("Port already in use."),
                )
            )
            others[0].start()
            _until(lambda: reader.in_use)

        off_time = OffTime()

        def boot():
            off_time(0)
            board.say(b"login: ")

        cycle = MagicMock(side_effect=boot)
        try:
            result = self._run(board, cycle, off_time, runs=10, progress_fn=taken)
        finally:
            others[0].stop()
        cycle.assert_called_once()
        assert [r.passed for r in result.runs] == [True, False]
        assert "run 2 was refused: Port already in use." in result.stopped_reason

    def test_no_deploy_while_the_console_is_in_use(self, board):
        """The deploy switches the board off, and no run would switch it
        on again."""
        deploy, cycle = MagicMock(), MagicMock()
        with socket.create_connection((HOST, board.port)):
            _until(lambda: board.client is not None)
            with pytest.raises(console.ConsoleInUseError, match="Nothing was deployed"):
                self._run(board, cycle, deploy_fn=deploy)
        deploy.assert_not_called()
        cycle.assert_not_called()

    def test_board_is_switched_on_after_the_deploy_all_the_same(self, board):
        """The console is lost to another program during the deploy."""
        others = []

        def deploy():
            board.close()
            reader = console._CONSOLES[(HOST, board.port)]
            _until(lambda: not reader.connected)
            others.append(
                patch.object(
                    console,
                    "_connect",
                    side_effect=console.ConsoleInUseError("Port already in use."),
                )
            )
            others[0].start()
            _until(lambda: reader.in_use)

        cycle = MagicMock()
        try:
            result = self._run(board, cycle, deploy_fn=deploy, runs=2, timeout=0.5)
        finally:
            others[0].stop()
        cycle.assert_called_once()  # the second run leaves the board alone
        assert [r.passed for r in result.runs] == [False, False]
        assert "was not power-cycled" in result.runs[1].error

    def test_console_that_comes_up_late(self, board, monkeypatch):
        """Within the run's timeout is soon enough."""
        from labctl.serial import capture

        monkeypatch.setattr(capture, "CONSOLE_WAIT_SECONDS", 0.05)
        real, there = console._connect, threading.Event()

        def connect(host, port):
            if not there.is_set():
                raise console.ConsoleError("no device")
            return real(host, port)

        monkeypatch.setattr(console, "_connect", connect)
        threading.Timer(0.5, there.set).start()
        threading.Timer(0.6, board.say, [b"login: "]).start()
        assert self._run(board, MagicMock()).passed_count == 1

    def test_output_is_kept_when_power_on_reports_an_error(self, board, tmp_path):
        off_time = OffTime()

        def cycle():
            off_time(0)
            board.say(b"U-Boot\r\nKernel")
            _until(lambda: _buffered(board))
            raise RuntimeError("the plug didn't answer")

        result = self._run(board, cycle, off_time, output_dir=str(tmp_path))
        run = result.runs[0]
        assert run.cycle_failed and "didn't answer" in run.error
        assert (tmp_path / "run_01.txt").read_text() == "U-Boot\nKernel"

    def test_console_that_cannot_be_opened_fails_the_run(self):
        with socket.create_server((HOST, 0)) as s:
            port = s.getsockname()[1]
        cycle = MagicMock()
        result = self._run(SimpleNamespace(port=port), cycle, timeout=0.2)
        cycle.assert_called_once_with()
        assert "Cannot connect to serial port" in result.runs[0].error
        assert not result.runs[0].cycle_failed


def _buffered(board):
    reader = console._CONSOLES[(HOST, board.port)]
    return any(getattr(s, "_chunks", None) for s in reader._subscribers)


# ---------------------------------------------------------------------------
# The MCP tools
# ---------------------------------------------------------------------------


@pytest.fixture
def lab(keepalive_env, board, tmp_path, monkeypatch):  # noqa: F811
    """test-sbc-1's console is ``board``; ``lab.out`` may be written to."""
    from labctl import mcp_server
    from labctl.core.models import PortType

    monkeypatch.setattr(mcp_server, "_CAPTURES", file_capture.Captures())
    out = tmp_path / "out"
    out.mkdir()
    config = mcp_server._get_config()
    config.mcp.allowed_write_paths = [str(out)]
    sbc = keepalive_env.get_sbc_by_name("test-sbc-1")
    keepalive_env.db.execute_modify(
        "UPDATE serial_ports SET tcp_port = ? WHERE sbc_id = ? AND port_type = ?",
        (board.port, sbc.id, PortType.CONSOLE.value),
    )
    yield SimpleNamespace(manager=keepalive_env, out=out, config=config)
    for capture in mcp_server._CAPTURES.all():
        capture.stop()


def _start(path, **kwargs):
    from labctl.mcp_server import serial_capture_start

    return json.loads(
        serial_capture_start(port_name="test-sbc-1", path=str(path), **kwargs)
    )


def _stop(capture_id):
    from labctl.mcp_server import serial_capture_stop

    return json.loads(serial_capture_stop(capture_id=capture_id))


class TestTools:
    def test_one_file_across_power_cycles(self, lab, board):
        """The required case (#133): both boots' output, nothing lost at
        the boundary, with boot_test reading the same console."""
        from labctl.mcp_server import boot_test

        _claim_as_caller()
        started = _start(lab.out / "log")
        assert started["status"] == "running" and started["connected"]
        said = []

        def say(text):
            said.append(text)
            board.say(text)

        boots = iter((1, 2))
        plug = MagicMock()

        def power_off():
            say(b"going down\r\n")
            return True

        def power_on():
            say(b"U-Boot SPL\r\n")
            n = next(boots)
            say(b"".join(b"boot %d line %d\r\n" % (n, i) for i in range(500)))
            say(b"login: ")
            return True

        plug.power_off.side_effect = power_off
        plug.power_on.side_effect = power_on
        with (
            patch("labctl.power.base.PowerController.from_plug", return_value=plug),
            patch("labctl.serial.boot_test.time.sleep"),
        ):
            result = boot_test(
                sbc_name="test-sbc-1", expect_pattern="login:", runs=2, timeout=10
            )
        assert "2/2 boots successful" in result, result
        _until(lambda: (lab.out / "log").stat().st_size == len(b"".join(said)))
        ended = _stop(started["capture_id"])
        assert (lab.out / "log").read_bytes() == b"".join(said)
        assert ended["bytes"] == len(b"".join(said)) and ended["gaps"] == []
        assert board.accepted == 1

    def test_status(self, lab):
        from labctl.mcp_server import serial_capture_status

        assert json.loads(serial_capture_status()) == {"captures": []}
        capture_id = _start(lab.out / "log")["capture_id"]
        (one,) = json.loads(serial_capture_status())["captures"]
        assert one == json.loads(serial_capture_status(capture_id=capture_id))
        assert one["status"] == "running"
        assert _stop(capture_id)["status"] == "ended"
        assert _stop(capture_id)["end_reason"] == "stopped"

    @pytest.mark.parametrize("path", ["../log", "../new/log"])
    def test_outside_the_root_refused(self, lab, path):
        target = lab.out / path
        assert _start(target)["error"] == "bad_path"
        assert not target.exists() and not target.parent.joinpath("new").exists()

    @pytest.mark.parametrize("path", ["log", "", "/"])
    def test_not_a_file_path(self, lab, path):
        assert _start(path)["error"] == "bad_path"

    def test_symlink_refused(self, lab, tmp_path):
        victim = tmp_path / "victim"
        victim.write_text("v")
        (lab.out / "log").symlink_to(victim)
        assert "error" in _start(lab.out / "log", append=True)
        assert victim.read_text() == "v"

    def test_upload_dir_refused(self, lab):
        lab.config.mcp.upload_dir = str(lab.out)
        assert _start(lab.out / "log")["error"] == "bad_path"

    def test_existing_file_needs_append(self, lab, board):
        log = lab.out / "log"
        log.write_text("before ")
        assert _start(log)["error"] == "file_exists"
        assert log.read_text() == "before "
        capture_id = _start(log, append=True)["capture_id"]
        board.say(b"after")
        _until(lambda: log.stat().st_size == 12)
        assert _stop(capture_id)["bytes"] == 5
        assert log.read_text() == "before after"

    def test_no_file_left_when_the_console_is_in_use(self, lab, board):
        with socket.create_connection((HOST, board.port)):
            _until(lambda: board.client is not None)
            result = _start(lab.out / "log")
        assert result["error"] == "not_started"
        assert "in use" in result["message"]
        assert not (lab.out / "log").exists()

    def test_one_capture_per_port(self, lab):
        first = _start(lab.out / "log")
        second = _start(lab.out / "log2")
        assert second["error"] == "already_capturing"
        assert first["capture_id"] in second["message"]
        assert not (lab.out / "log2").exists()

    @pytest.mark.parametrize("minutes", [0, 61])
    def test_max_minutes_bounds(self, lab, minutes):
        result = _start(lab.out / "log", max_minutes=minutes)
        assert result["error"] == "max_minutes_out_of_bounds"
        assert "60" in result["message"]

    def test_release_ends_it(self, lab):
        from labctl.mcp_server import release_sbc, serial_capture_status

        _claim_as_caller()
        capture_id = _start(lab.out / "log")["capture_id"]
        released = json.loads(release_sbc(sbc_name="test-sbc-1"))
        assert released["captures_ended"] == [capture_id]
        state = json.loads(serial_capture_status(capture_id=capture_id))
        assert state["status"] == "ended"
        assert "released" in state["end_reason"]

    def test_a_claim_taken_later_is_kept_too(self, lab):
        from labctl.mcp_server import _CAPTURES, release_sbc

        capture = _CAPTURES.get(_start(lab.out / "log")["capture_id"])
        _claim_as_caller()
        claim = lab.manager.get_active_claim("test-sbc-1")
        before = claim.expires_at
        _until(lambda: lab.manager.get_active_claim("test-sbc-1").expires_at > before)
        release_sbc(sbc_name="test-sbc-1")
        assert not capture.running

    def test_goes_on_when_the_board_is_renamed(self, lab, board):
        from labctl.mcp_server import _CAPTURES

        _claim_as_caller()
        capture = _CAPTURES.get(_start(lab.out / "log")["capture_id"])
        sbc = lab.manager.get_sbc_by_name("test-sbc-1")
        lab.manager.update_sbc(sbc.id, name="renamed")
        time.sleep(0.5)  # ten checks
        assert capture.running, capture.end_reason
        board.say(b"x")
        _until(lambda: capture.bytes_written == 1)

    @pytest.mark.parametrize("how", ["removed", "moved"])
    def test_ends_when_its_port_is_no_longer_the_boards(self, lab, how):
        from labctl.core.models import PortType
        from labctl.mcp_server import _CAPTURES

        capture = _CAPTURES.get(_start(lab.out / "log")["capture_id"])
        sbc = lab.manager.get_sbc_by_name("test-sbc-1")
        if how == "removed":
            lab.manager.remove_serial_port(sbc.id, PortType.CONSOLE)
        else:
            lab.manager.db.execute_modify(
                "UPDATE serial_ports SET tcp_port = 4999 WHERE sbc_id = ?", (sbc.id,)
            )
        _until(lambda: not capture.running)
        assert "removed or reassigned" in capture.end_reason

    def test_a_claim_taken_by_someone_else_ends_it(self, lab):
        from labctl.mcp_server import _CAPTURES
        from tests.unit.test_mcp_claim_keepalive import _claim_as_other

        capture = _CAPTURES.get(_start(lab.out / "log")["capture_id"])
        _claim_as_other(lab.manager)
        _until(lambda: not capture.running)
        assert "other-agent" in capture.end_reason

    def test_a_new_holder_need_not_wait_for_the_old_capture(
        self, lab, tmp_path, monkeypatch
    ):
        from labctl.core.models import ClaimActor
        from labctl.mcp_server import _CAPTURES
        from tests.unit.test_mcp_claim_keepalive import _claim_as_other

        monkeypatch.setattr(file_capture, "CHECK_SECONDS", 60)
        old = _CAPTURES.get(_start(lab.out / "log")["capture_id"])
        other = ClaimActor(session_id="other-session")
        with patch("labctl.mcp_server._caller_actor", return_value=other):
            refused = _start(lab.out / "log2")
            assert refused["error"] == "already_capturing"
            assert "log" not in refused["message"]
            _claim_as_other(lab.manager)
            assert _start(lab.out / "log2")["status"] == "running"
        assert not old.running

    def test_a_capture_whose_claim_was_lost_is_not_in_the_way(self, lab, monkeypatch):
        from labctl.mcp_server import _CAPTURES

        monkeypatch.setattr(file_capture, "CHECK_SECONDS", 60)
        _claim_as_caller()
        old = _CAPTURES.get(_start(lab.out / "log")["capture_id"])
        lab.manager.force_release_claim("test-sbc-1", "operator", "needed")
        _claim_as_caller()
        assert _start(lab.out / "log2")["status"] == "running"
        assert not old.running

    def test_refused_on_another_holders_board(self, lab):
        from tests.unit.test_mcp_claim_keepalive import _claim_as_other

        _claim_as_other(lab.manager)
        assert "error" in _start(lab.out / "log")
        assert not (lab.out / "log").exists()

    def test_someone_elses_capture(self, lab):
        from labctl.core.models import ClaimActor
        from labctl.mcp_server import serial_capture_status

        capture_id = _start(lab.out / "log")["capture_id"]
        with patch(
            "labctl.mcp_server._caller_actor",
            return_value=ClaimActor(session_id="s2", owner="bob"),
        ):
            assert _stop(capture_id)["error"] == "not_your_capture"
            assert json.loads(serial_capture_status()) == {"captures": []}
        assert _stop("cap-nope")["error"] == "unknown_capture"

    def test_recorded_with_the_caller(self, lab):
        _stop(_start(lab.out / "log")["capture_id"])
        rows = lab.manager.db.execute(
            "SELECT action, actor, source, entity_name FROM audit_log "
            "WHERE action LIKE 'serial_capture%' ORDER BY id"
        )
        assert [r["action"] for r in rows] == [
            "serial_capture_start",
            "serial_capture_end",
        ]
        assert {r["entity_name"] for r in rows} == {"test-sbc-1"}
        assert len({(r["actor"], r["source"]) for r in rows}) == 1
        assert rows[0]["source"] == "mcp"
