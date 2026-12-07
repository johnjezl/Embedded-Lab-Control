"""A real ``labctl mcp --http`` process and its claims when it stops.

SIGTERM (systemd, update.sh) never runs the server's atexit hook (uvicorn
re-raises the signal), and that is intended: with authentication the
claims survive the restart and stay their users' (the owner heartbeats
and releases them from the next server). Without authentication a claim
has no owner, so after the restart it refuses its own agent
(``sbc_claimed``) until it expires, unless an operator frees it with
force_release_sbc. An interactive stop (SIGINT) does run the hook, and
ends the process's claims as session-lost, recorded as daemon:mcp; the
same authenticated user's next session is told the claim lapsed.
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

ALICE_KEY = "alice-key-0123456789abcdef"
BOB_KEY = "bob-key-0123456789abcdefgh"


def _make_lab(tmp_path, auth: bool):
    db = tmp_path / "lab.db"
    manager = ResourceManager(get_database(db))
    manager.create_sbc(name="pi")
    manager.create_sbc(name="pi2")
    config = tmp_path / "config.yaml"
    text = f"database_path: {db}\n"
    if auth:
        text += (
            "auth:\n"
            "  enabled: true\n"
            "  secret_key: test-secret\n"
            "  users:\n"
            f"    - username: alice\n      api_key: {ALICE_KEY}\n"
            f"    - username: bob\n      api_key: {BOB_KEY}\n      role: agent\n"
            "claims:\n"
            "  grace_period_seconds: 0\n"
        )
    config.write_text(text)
    return manager, config


@pytest.fixture
def lab(tmp_path):
    """No authentication: one shared identity."""
    return _make_lab(tmp_path, auth=False)


@pytest.fixture
def auth_lab(tmp_path):
    """API keys for alice (operator) and bob (agent)."""
    return _make_lab(tmp_path, auth=True)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _post(url, body, token=None, session=None):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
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
    """``labctl -c CONFIG mcp --http PORT`` in its own process. ``token``
    is the API key used to check that it is up (None: no auth)."""

    def __init__(self, config, tmp_path, token=None):
        self.config = config
        self.tmp_path = tmp_path
        self.token = token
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
                    self.session(self.token)
                    return self
                except (urllib.error.URLError, ConnectionError, OSError):
                    time.sleep(0.1)
            self.stop()
        raise AssertionError(f"server did not start: {self.log()}")

    def log(self) -> str:
        logs = sorted(self.tmp_path.glob("server-*.log"))
        return logs[-1].read_text()[-2000:] if logs else ""

    def session(self, token=None) -> str:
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
            token,
        )
        session = headers["Mcp-Session-Id"]
        _post(
            self.url,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            token,
            session,
        )
        return session

    def raw(self, session, tool, token=None, **arguments) -> dict:
        _, body = _post(
            self.url,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            token,
            session,
        )
        return _rpc_result(body)

    def call(self, session, tool, token=None, **arguments) -> dict:
        result = self.raw(session, tool, token, **arguments)
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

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
def servers(tmp_path):
    """Start servers (one after another: a restart) and stop them all."""
    started = []

    def start(config, token=None):
        server = HttpServer(config, tmp_path, token).start()
        started.append(server)
        return server

    yield start
    for server in started:
        server.stop()


def _claim(server, manager, token=None, **arguments):
    session = server.session(token)
    result = server.call(
        session, "claim_sbc", token, sbc_name="pi", agent_name="a", **arguments
    )
    assert result["status"] == "claimed", result
    claim = manager.get_active_claim("pi")
    assert claim.session_id.startswith("mcp-http:")
    assert claim.custody_id.endswith(f"#{_digest(session)}")
    assert session not in claim.custody_id
    return claim


def _digest(transport_session: str) -> str:
    """The HTTP custody ID's stand-in for a transport session."""
    import hashlib

    return hashlib.sha256(transport_session.encode()).hexdigest()[:16]


def _session_lost_actors(manager) -> list:
    rows = manager.db.execute(
        "SELECT actor FROM audit_log WHERE action = 'session_lost'"
    )
    return [row["actor"] for row in rows]


# --------------------------------------------------------- no auth


def test_sigterm_leaves_the_claims_open(lab, servers):
    """A deploy restart (SIGTERM) doesn't end anyone's claim."""
    manager, config = lab
    server = servers(config)
    claim = _claim(server, manager)
    server.signal_and_wait(signal.SIGTERM)
    still = manager.get_open_claim("pi")
    assert still is not None and still.id == claim.id
    assert still.released_at is None
    assert _session_lost_actors(manager) == []


def test_unauthenticated_restart_locks_the_agent_out_until_forced(lab, servers):
    """Without auth a claim has no owner: after a SIGTERM restart it is
    nobody's on the new server, so it refuses its own agent until it
    expires; force_release_sbc (every unauthenticated caller is an
    operator) frees it."""
    manager, config = lab
    first = servers(config)
    claim = _claim(first, manager)
    assert claim.owner is None
    first.signal_and_wait(signal.SIGTERM)

    second = servers(config)
    session = second.session()
    refused = second.call(session, "claim_sbc", sbc_name="pi", agent_name="a")
    assert refused["error"] == "sbc_claimed", refused
    assert manager.get_active_claim("pi").id == claim.id
    plan = second.call(
        session, "force_release_sbc", sbc_name="pi", reason="server restarted"
    )
    assert plan["status"] == "confirmation_required", plan
    forced = second.call(
        session,
        "force_release_sbc",
        sbc_name="pi",
        reason="server restarted",
        confirm_token=plan["confirm_token"],
    )
    assert forced["status"] == "force_released", forced
    assert manager.get_open_claim("pi") is None
    again = second.call(session, "claim_sbc", sbc_name="pi", agent_name="a")
    assert again["status"] == "claimed", again


def test_sigint_ends_the_claims_as_session_lost(lab, servers):
    """An interactive stop runs the exit hook: session-lost, recorded as
    daemon:mcp, and the next claimant is told the state is unknown."""
    manager, config = lab
    server = servers(config)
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


# --------------------------------------------------------- API keys


def test_auth_sigterm_owner_keeps_heartbeats_and_releases(auth_lab, servers):
    """With API keys a SIGTERM restart keeps alice's session claim hers:
    her next session's calls heartbeat it, a bare re-claim finds it
    already hers, and she releases it with a statement bob then sees."""
    manager, config = auth_lab
    first = servers(config, ALICE_KEY)
    session = first.session(ALICE_KEY)
    result = first.call(
        session,
        "claim_sbc",
        ALICE_KEY,
        sbc_name="pi",
        agent_name="A",
        hold="session",
    )
    assert result["status"] == "claimed", result
    assert "server restart doesn't end it" in result["session_hold"]
    old = manager.get_active_claim("pi")
    assert old.owner == "alice"
    first.signal_and_wait(signal.SIGTERM)
    assert manager.get_open_claim("pi").released_at is None

    second = servers(config, ALICE_KEY)
    session = second.session(ALICE_KEY)
    time.sleep(0.05)  # so the heartbeat moves the deadline measurably
    second.call(session, "list_claims", ALICE_KEY)
    after = manager.get_active_claim("pi")
    assert after.id == old.id
    assert after.expires_at > old.expires_at  # heartbeated by its owner
    again = second.call(session, "claim_sbc", ALICE_KEY, sbc_name="pi")
    assert again["status"] == "already_claimed", again
    released = second.call(
        session,
        "release_sbc",
        ALICE_KEY,
        sbc_name="pi",
        summary="s",
        functional="no",
        fingerprint={"k": "v"},
    )
    assert released["status"] == "released", released
    [ended] = manager.list_claim_history("pi")
    assert ended.release_reason.value == "released"
    assert ended.release_functional == "no"
    assert _session_lost_actors(manager) == []

    bob = second.session(BOB_KEY)
    claimed = second.call(bob, "claim_sbc", BOB_KEY, sbc_name="pi", agent_name="b")
    assert claimed["custody"]["warning"] == (
        "last holder A released it as not functional"
    )


def test_auth_sigint_ends_session_lost_and_next_session_is_told(auth_lab, servers):
    """An interactive stop ends alice's claims (session and fixed) as
    session-lost by daemon:mcp; on the next server her session is told
    the claim lapsed, and bob's claim says the state is unknown."""
    manager, config = auth_lab
    first = servers(config, ALICE_KEY)
    session = first.session(ALICE_KEY)
    first.call(
        session,
        "claim_sbc",
        ALICE_KEY,
        sbc_name="pi",
        agent_name="A",
        hold="session",
    )
    first.call(session, "claim_sbc", ALICE_KEY, sbc_name="pi2", agent_name="A")
    first.signal_and_wait(signal.SIGINT)
    for board in ("pi", "pi2"):
        assert manager.get_open_claim(board) is None
        [ended] = manager.list_claim_history(board)
        assert ended.release_reason.value == "session-lost"
        assert not ended.has_statement
    assert _session_lost_actors(manager) == ["daemon:mcp", "daemon:mcp"]

    second = servers(config, ALICE_KEY)
    session = second.session(ALICE_KEY)
    result = second.raw(session, "get_claim", ALICE_KEY, sbc_name="pi")
    notices = json.loads(result["content"][1]["text"])
    entry = notices["claim_status"]["pi"]
    assert entry["lapsed"] is True
    assert "because its session ended" in entry["warning"]
    bob = second.session(BOB_KEY)
    claimed = second.call(bob, "claim_sbc", BOB_KEY, sbc_name="pi", agent_name="b")
    assert claimed["custody"]["warning"] == (
        "last holder A ended without a statement (session-lost); state unknown"
    )
