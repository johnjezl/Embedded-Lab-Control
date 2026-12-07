"""A real ``labctl mcp --http`` process and its claims when it stops.

SIGTERM (systemd, update.sh) never runs the server's atexit hook (uvicorn
re-raises the signal), and that is intended: the claims survive the
restart and stay their users'. An interactive stop (SIGINT) does run it,
and ends the process's claims as session-lost, recorded as daemon:mcp.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest
from click.testing import CliRunner

from labctl.cli import main
from labctl.core.database import get_database
from labctl.core.manager import ResourceManager

pytest.importorskip("mcp")

_START_TIMEOUT = 20  # seconds for the server to answer initialize
_STOP_TIMEOUT = 30


@pytest.fixture
def lab(tmp_path):
    db = tmp_path / "lab.db"
    manager = ResourceManager(get_database(db))
    manager.create_sbc(name="pi")
    config = tmp_path / "config.yaml"
    config.write_text(f"database_path: {db}\n")
    return manager, config


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _post(url, body, session=None):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    if session:
        headers["Mcp-Session-Id"] = session
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers=headers
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.headers, response.read().decode()


def _rpc_result(body: str) -> dict:
    if body.lstrip().startswith("{"):
        return json.loads(body)["result"]
    for line in body.splitlines():
        if line.startswith("data:"):
            message = json.loads(line[len("data:") :])
            if "result" in message:
                return message["result"]
    raise AssertionError(f"no JSON-RPC result in {body!r}")


class HttpServer:
    """``labctl -c CONFIG mcp --http PORT`` in its own process."""

    def __init__(self, config, tmp_path):
        self.config = config
        self.tmp_path = tmp_path
        self.proc = None
        self.url = None
        self._log = None

    def start(self):
        # A free port can be taken between choosing and binding it: retry.
        for _ in range(3):
            port = _free_port()
            self.url = f"http://127.0.0.1:{port}/mcp"
            self._log = open(self.tmp_path / f"server-{port}.log", "w")
            self.proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "from labctl.cli import main; main()",
                    "-c",
                    str(self.config),
                    "mcp",
                    "--http",
                    str(port),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=self._log,
                cwd=self.tmp_path,
                env=dict(os.environ),
            )
            deadline = time.monotonic() + _START_TIMEOUT
            while time.monotonic() < deadline and self.proc.poll() is None:
                try:
                    self.session()
                    return self
                except (urllib.error.URLError, ConnectionError, OSError):
                    time.sleep(0.1)
            self.stop()
        raise AssertionError(f"server did not start: {self.log()}")

    def log(self) -> str:
        logs = sorted(self.tmp_path.glob("server-*.log"))
        return logs[-1].read_text()[-2000:] if logs else ""

    def session(self) -> str:
        headers, _ = _post(
            self.url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        session = headers["Mcp-Session-Id"]
        _post(
            self.url,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            session,
        )
        return session

    def call(self, session, tool, **arguments) -> dict:
        _, body = _post(
            self.url,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            session,
        )
        return json.loads(_rpc_result(body)["content"][0]["text"])

    def signal_and_wait(self, sig) -> int:
        self.proc.send_signal(sig)
        return self.proc.wait(timeout=_STOP_TIMEOUT)

    def stop(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        self._log.close()


@pytest.fixture
def server(lab, tmp_path):
    srv = HttpServer(lab[1], tmp_path).start()
    yield srv
    srv.stop()


def _claim(server, manager):
    session = server.session()
    result = server.call(session, "claim_sbc", sbc_name="pi", agent_name="a")
    assert result["status"] == "claimed", result
    claim = manager.get_active_claim("pi")
    assert claim.session_id.startswith("mcp-http:")
    assert claim.custody_id.endswith(f"#{session}")
    return claim


def _session_lost_actors(manager) -> list:
    rows = manager.db.execute(
        "SELECT actor FROM audit_log WHERE action = 'session_lost'"
    )
    return [row["actor"] for row in rows]


def test_sigterm_leaves_the_claims_open(lab, server):
    """A deploy restart (SIGTERM) doesn't end anyone's claim."""
    manager, _ = lab
    claim = _claim(server, manager)
    server.signal_and_wait(signal.SIGTERM)
    still = manager.get_open_claim("pi")
    assert still is not None and still.id == claim.id
    assert still.released_at is None
    assert _session_lost_actors(manager) == []


def test_sigint_ends_the_claims_as_session_lost(lab, server):
    """An interactive stop runs the exit hook: session-lost, recorded as
    daemon:mcp, and the next claimant is told the state is unknown."""
    manager, config = lab
    _claim(server, manager)
    server.signal_and_wait(signal.SIGINT)
    assert manager.get_open_claim("pi") is None
    [ended] = manager.list_claim_history("pi")
    assert ended.release_reason.value == "session-lost"
    assert not ended.has_statement
    assert _session_lost_actors(manager) == ["daemon:mcp"]
    result = CliRunner().invoke(main, ["-c", str(config), "claim", "pi", "-r", "x"])
    assert result.exit_code == 0, result.output
    assert "ended without a statement (session-lost); state unknown" in (result.output)
