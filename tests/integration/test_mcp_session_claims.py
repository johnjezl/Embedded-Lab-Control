"""A real stdio MCP server process and its session claim (#73): when the
agent goes away the board is released.

The server is driven over its stdin/stdout with JSON-RPC, as an MCP
client would: initialize, then claim_sbc(hold="session").
"""

import json
import os
import signal
import subprocess
import sys

import pytest

from labctl.core.database import get_database
from labctl.core.manager import ResourceManager

pytest.importorskip("mcp")


@pytest.fixture
def lab(tmp_path):
    db = tmp_path / "lab.db"
    manager = ResourceManager(get_database(db))
    manager.create_sbc(name="pi-1")
    config = tmp_path / "config.yaml"
    config.write_text(f"database_path: {db}\n")
    return manager, config


class StdioServer:
    def __init__(self, config):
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
            stderr=subprocess.PIPE,
            text=True,
            env=dict(os.environ),
        )
        self._id = 0

    def request(self, method, params):
        self._id += 1
        self._send(
            {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}
        )
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise AssertionError(
                    f"server exited: {self.proc.stderr.read()[-2000:]}"
                )
            message = json.loads(line)
            if message.get("id") == self._id:
                return message

    def _send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def start(self):
        reply = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        assert reply["result"]["serverInfo"]["name"] == "labctl"
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    def call(self, tool, **arguments):
        reply = self.request("tools/call", {"name": tool, "arguments": arguments})
        return reply["result"]["content"][0]["text"]

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except Exception:
                pass


@pytest.fixture
def server(lab):
    srv = StdioServer(lab[1]).start()
    yield srv
    srv.stop()


def _claim_session(server, manager):
    result = json.loads(
        server.call("claim_sbc", sbc_name="pi-1", hold="session", agent_name="t")
    )
    assert result["status"] == "claimed", result
    claim = manager.get_active_claim("pi-1")
    assert claim.session_held and claim.session_id.startswith("mcp-stdio:")
    return claim


def test_agent_gone_releases_the_board(lab, server):
    """The agent exits (or is killed): its end of the pipe closes, the
    server ends the session and the claim with it, as session-lost: the
    holder never released it, so there is no release statement."""
    manager, _ = lab
    _claim_session(server, manager)
    server.proc.stdin.close()
    assert server.proc.wait(timeout=30) == 0
    assert manager.get_open_claim("pi-1") is None
    [released] = manager.list_claim_history("pi-1")
    assert released.release_reason.value == "session-lost"
    assert not released.has_statement


def test_killed_server_is_released_after_its_window(lab, server):
    """No clean exit at all: the claim outlives the process by its
    heartbeat window (claims.session_timeout_minutes), then a sweep
    releases it as session-lost. Not at once: a process that looks gone
    may only be in another PID namespace (a container sharing the DB)."""
    manager, _ = lab
    claim = _claim_session(server, manager)
    server.proc.send_signal(signal.SIGKILL)
    server.proc.wait(timeout=10)
    assert manager.release_dead_sessions(grace_seconds=60) == 0
    assert manager.get_active_claim("pi-1") is not None
    # Its window and the grace period pass with no heartbeat.
    manager.db.execute_modify(
        "UPDATE claims SET expires_at = '2000-01-01 00:00:00' WHERE id = ?",
        (claim.id,),
    )
    assert manager.release_dead_sessions(grace_seconds=60) == 1
    assert manager.get_open_claim("pi-1") is None
    [released] = manager.list_claim_history("pi-1")
    assert released.release_reason.value == "session-lost"


def test_sigterm_leaves_the_claim_open(lab, server):
    """SIGTERM ends the process without its exit hook: the claim stays
    open until it expires, as when the server is killed."""
    manager, _ = lab
    claim = _claim_session(server, manager)
    server.proc.send_signal(signal.SIGTERM)
    server.proc.wait(timeout=30)
    assert manager.get_open_claim("pi-1").id == claim.id
    rows = manager.db.execute("SELECT 1 FROM audit_log WHERE action = 'session_lost'")
    assert rows == []


def test_sigint_alone_does_not_stop_the_server(lab, server):
    """While its stdin is open a SIGINT doesn't stop the stdio server (the
    SDK's stdin reader keeps waiting): the claim stays held. Once the
    client closes stdin, the server exits and ends it as session-lost."""
    import time

    manager, _ = lab
    claim = _claim_session(server, manager)
    server.proc.send_signal(signal.SIGINT)
    time.sleep(1)
    assert server.proc.poll() is None
    assert manager.get_active_claim("pi-1").id == claim.id
    server.proc.stdin.close()
    server.proc.wait(timeout=30)
    assert manager.get_open_claim("pi-1") is None
    [ended] = manager.list_claim_history("pi-1")
    assert ended.release_reason.value == "session-lost"


def test_claim_notices_reach_the_client(lab, server):
    """Over the wire: the tool's own text first, claim notices second."""
    manager, _ = lab
    server.call("claim_sbc", sbc_name="pi-1", duration_minutes=10, agent_name="t")
    reply = server.request(
        "tools/call", {"name": "get_claim", "arguments": {"sbc_name": "pi-1"}}
    )
    first, second = reply["result"]["content"]
    assert json.loads(first["text"])["claimed"] is True
    notices = json.loads(second["text"])
    assert notices["claim_status"]["pi-1"]["held"] is True
    # Clients that read only the structured result get the notices too.
    assert reply["result"]["structuredContent"] == {
        "result": first["text"],
        "claim_notices": notices,
    }


def test_stdio_custody_id_is_the_session(lab, server):
    """Over stdio the default custody identity is the session ID (#84 §1):
    the process serves one client. A release statement and get_custody
    work over the wire."""
    manager, _ = lab
    claimed = json.loads(
        server.call("claim_sbc", sbc_name="pi-1", duration_minutes=10, agent_name="t")
    )
    claim = manager.get_active_claim("pi-1")
    assert claim.session_id.startswith("mcp-stdio:")
    assert claim.custody_id == claim.session_id
    assert claimed["custody"]["baseline"] is None
    released = json.loads(
        server.call("release_sbc", sbc_name="pi-1", summary="done", functional="yes")
    )
    assert released["statement"]["functional"] == "yes"
    custody = json.loads(server.call("get_custody", sbc_name="pi-1"))
    assert custody["activity_since_your_release"] is False
    assert custody == {
        "sbc_name": "pi-1",
        **manager.get_custody("pi-1", claim.session_id, full=True),
    }


# The probe: `labctl -c CFG mcp` in a fresh interpreter, whose fake
# transport claims a board; the server's exit ends the claim (atexit).
_ATEXIT_PROBE = """
import sys
from pathlib import Path
from unittest.mock import patch
src, db, cfg = sys.argv[1:4]
sys.path.insert(0, src)
from labctl.core.manager import get_manager
get_manager(Path(db)).create_sbc(name="a")
from labctl import mcp_server
from labctl.cli import main
def fake_run(*args, **kwargs):
    mcp_server.claim_sbc("a", duration_minutes=5, agent_name="t")
with patch.object(mcp_server.mcp, "run", fake_run), \\
     patch.object(mcp_server, "_start_expiry_thread", lambda **k: None), \\
     patch.object(mcp_server, "check_stdio_startup", lambda c: None):
    main(["-c", cfg, "mcp"], standalone_mode=False)
"""


def test_session_exit_release_recorded_as_daemon_mcp(tmp_path):
    """The claim's end at server exit runs after the CLI invocation's
    audit context has ended: it is recorded as daemon:mcp, like the
    sweep, and as session-lost (no statement), not as a release. The
    next claimant's custody names the holder and says the state is
    unknown."""
    import sqlite3
    from pathlib import Path

    import labctl

    db = tmp_path / "lab.db"
    config = tmp_path / "c.yaml"
    config.write_text(f"database_path: {db}\n")
    probe = tmp_path / "probe.py"
    probe.write_text(_ATEXIT_PROBE)
    src = Path(labctl.__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-I", str(probe), str(src), str(db), str(config)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    conn = sqlite3.connect(db)
    rows = conn.execute(
        "SELECT action, actor, source FROM audit_log"
        " WHERE action IN ('release', 'session_lost')"
    ).fetchall()
    assert rows == [("session_lost", "daemon:mcp", "daemon")]
    [(reason, released_by, summary, functional)] = conn.execute(
        "SELECT release_reason, released_by, release_summary,"
        " release_functional FROM claims"
    ).fetchall()
    assert (reason, released_by, summary, functional) == (
        "session-lost",
        "system",
        None,
        None,
    )
    conn.close()

    from labctl.core.manager import get_manager

    manager = get_manager(db)
    claim = manager.claim_sbc(
        sbc_name="a",
        agent_name="next",
        session_id="next-session",
        session_kind="cli",
        duration_seconds=300,
        reason="next",
    )
    custody = manager.get_custody("a", claim.custody_id)
    [holder] = custody["holders_since"]
    assert holder["agent_name"] == "t"
    assert holder["statement"] is None
    assert holder["ended"] == "session-lost"
    assert custody["warning"] == (
        "last holder t ended without a statement (session-lost); state unknown"
    )
