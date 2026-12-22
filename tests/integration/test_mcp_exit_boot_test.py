"""A real ``labctl mcp`` process that stops during a boot test never
leaves the board switched off (#137, D030). The plug is a fake Tasmota
and the console a fake ser2net, both on localhost."""

import json
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from labctl.core.models import PlugType, PortType
from tests.integration.test_mcp_http_process_exit import (  # noqa: F401 (fixtures)
    _STOP_TIMEOUT,
    lab,
    servers,
)


def _until(condition, seconds=20.0):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


@pytest.fixture
def board(lab):  # noqa: F811
    """``pi`` on the fake plug and console; ``switched`` lists what the
    plug was told to do."""
    manager, config = lab
    switched = []

    class Plug(BaseHTTPRequestHandler):
        def do_GET(self):
            command = parse_qs(urlparse(self.path).query)["cmnd"][0].upper()
            if command.endswith((" ON", " OFF")):
                switched.append(command.split()[-1])
            body = json.dumps({"POWER": switched[-1] if switched else "ON"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    plug = ThreadingHTTPServer(("127.0.0.1", 0), Plug)
    threading.Thread(target=plug.serve_forever, daemon=True).start()
    console = socket.create_server(("127.0.0.1", 0))
    clients = []

    def accept():
        while True:
            try:
                clients.append(console.accept()[0])
            except OSError:
                return

    threading.Thread(target=accept, daemon=True).start()
    sbc = manager.get_sbc_by_name("pi")
    manager.assign_power_plug(
        sbc.id, PlugType.TASMOTA, f"127.0.0.1:{plug.server_address[1]}"
    )
    manager.assign_serial_port(
        sbc.id, PortType.CONSOLE, "/dev/null", tcp_port=console.getsockname()[1]
    )
    yield SimpleNamespace(config=config, switched=switched)
    plug.shutdown()
    plug.server_close()
    console.shutdown(socket.SHUT_RDWR)
    console.close()
    for client in clients:
        client.close()


class StdioServer:
    def __init__(self, config, tmp_path):
        self._log = open(tmp_path / "stdio.log", "w")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from labctl.cli import main; main()",
                "-c",
                str(config),
                "mcp",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._log,
            cwd=tmp_path,
            text=True,
        )
        self.send(
            "initialize",
            id=1,
            protocolVersion="2025-06-18",
            capabilities={},
            clientInfo={"name": "test", "version": "1"},
        )
        assert json.loads(self.proc.stdout.readline())["result"]
        self.send("notifications/initialized")

    def send(self, method, id=None, **params):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if id is not None:
            message["id"] = id
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def boot_test(self, **arguments):
        """Asked for and confirmed; doesn't wait for the answer."""
        self.send("tools/call", id=2, name="boot_test", arguments=arguments)
        plan = json.loads(self.proc.stdout.readline())["result"]["content"][0]
        arguments["confirm_token"] = json.loads(plan["text"])["confirm_token"]
        self.send("tools/call", id=3, name="boot_test", arguments=arguments)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        self.proc.stdin.close()
        self.proc.stdout.close()
        self._log.close()


@pytest.fixture
def stdio(board, tmp_path):
    server = StdioServer(board.config, tmp_path)
    yield server
    server.stop()


TEST = {"sbc_name": "pi", "expect_pattern": "never", "runs": 5, "timeout": 2}


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_http_server_told_to_stop_in_the_off_time(board, servers, sig):  # noqa: F811
    server = servers(board.config)
    session = server.session()
    arguments = {"background": True, **TEST}
    plan = server.call(session, "boot_test", **arguments)
    result = server.call(
        session, "boot_test", confirm_token=plan["confirm_token"], **arguments
    )
    assert result["status"] == "running", result
    _until(lambda: board.switched == ["OFF"])
    assert server.signal_and_wait(sig) == -sig
    assert board.switched == ["OFF", "ON"]


def test_running_calls_get_a_limited_grace(monkeypatch):
    from unittest.mock import MagicMock

    from labctl import mcp_server
    from labctl.serial.boot_tests import BootTest, BootTests

    test = BootTest(
        sbc_name="pi",
        sbc_id=1,
        boards=(),
        runs=1,
        owner=None,
        output_dir=None,
        background=True,
    )
    tests, left = BootTests(), MagicMock()
    tests.add(test)
    test.safe.clear()  # its board is switched off
    monkeypatch.setattr(mcp_server, "_BOOT_TESTS", tests)
    monkeypatch.setattr(mcp_server, "_EXIT_GRACE_SECONDS", 0)
    monkeypatch.setattr(mcp_server.os, "_exit", left)
    thread = threading.Thread(target=mcp_server._exit_after_grace)
    thread.start()
    time.sleep(0.2)
    left.assert_not_called()
    test.cycle_over()
    thread.join(10)
    left.assert_called_once()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_stdio_server_told_to_stop_in_the_off_time(board, stdio, sig):
    stdio.boot_test(background=True, **TEST)
    _until(lambda: board.switched == ["OFF"])
    stdio.proc.send_signal(sig)
    assert stdio.proc.wait(timeout=_STOP_TIMEOUT) == -sig
    assert board.switched == ["OFF", "ON"]


def test_ctrl_c_in_the_off_time(board, stdio):
    stdio.boot_test(**TEST)
    _until(lambda: board.switched == ["OFF"])
    stdio.proc.send_signal(signal.SIGINT)
    time.sleep(0.5)
    stdio.proc.stdin.close()
    stdio.proc.wait(timeout=_STOP_TIMEOUT)
    assert board.switched == ["OFF", "ON"]


@pytest.mark.parametrize("background", [False, True])
def test_client_that_hangs_up_in_the_off_time(board, stdio, background):
    """No further run is made, also not by a call still running."""
    stdio.boot_test(background=background, **TEST)
    _until(lambda: board.switched == ["OFF"])
    stdio.proc.stdin.close()
    assert stdio.proc.wait(timeout=_STOP_TIMEOUT) == 0
    assert board.switched == ["OFF", "ON"]


def test_idle_stdio_server_stops_at_once(stdio):
    stdio.proc.send_signal(signal.SIGTERM)
    assert stdio.proc.wait(timeout=_STOP_TIMEOUT) == -signal.SIGTERM
