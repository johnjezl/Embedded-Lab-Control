"""An update under running MCP servers (#138, D026), end to end: a copy of
labctl "installed" with its RECORD, real stdio and HTTP servers started
from it by the test, and a new RECORD standing in for the reinstall.

Only servers this test started are ever signalled: `labctl mcp ps` here
reads records from the test's own runtime directory, so the host's real
servers are at most "unknown" to it, which --stop-stale leaves alone.
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from labctl.core import timeutil
from labctl.core.database import get_database
from labctl.core.manager import ResourceManager

pytest.importorskip("mcp")

SRC = Path(__file__).resolve().parents[2] / "src" / "labctl"


@pytest.fixture
def lab(tmp_path):
    db = tmp_path / "lab.db"
    manager = ResourceManager(get_database(db))
    manager.create_sbc(name="pi-1")
    config = tmp_path / "config.yaml"
    config.write_text(f"database_path: {db}\n")
    return manager, config


class Site:
    """An installed labctl."""

    def __init__(self, path):
        self.path = path
        self.record = path / "embedded_lab_control-0.3.0.dist-info" / "RECORD"
        self.record.parent.mkdir(parents=True)
        shutil.copytree(
            SRC, path / "labctl", ignore=shutil.ignore_patterns("__pycache__")
        )
        self.install()

    def install(self):
        self.record.write_text(f"labctl/__init__.py,{time.time_ns()},1\n")

    def env(self):
        return {**os.environ, "PYTHONPATH": str(self.path)}

    def labctl(self, config, *args):
        return subprocess.run(
            [sys.executable, "-m", "labctl.cli", "-c", str(config), *args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=self.env(),
            timeout=60,
        )


@pytest.fixture
def site(tmp_path):
    return Site(tmp_path / "site-packages")


@pytest.fixture
def start(site, lab):
    procs = []

    def run(*args):
        proc = subprocess.Popen(
            [sys.executable, "-m", "labctl.cli", "-c", str(lab[1]), "mcp", *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=site.env(),
        )
        procs.append(proc)
        return proc

    yield run
    for proc in procs:
        proc.kill()
        proc.wait(timeout=10)
        proc.stdin.close()
        proc.stdout.close()


class Client:
    def __init__(self, proc):
        self.proc = proc
        self._id = 0
        self.request(
            "initialize",
            protocolVersion="2025-06-18",
            capabilities={},
            clientInfo={"name": "test", "version": "1"},
        )
        self._send({"method": "notifications/initialized"})

    def _send(self, message):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.proc.stdin.flush()

    def request(self, method, **params):
        self._id += 1
        self._send({"id": self._id, "method": method, "params": params})
        while True:
            line = self.proc.stdout.readline()
            assert line, "server exited"
            message = json.loads(line)
            if message.get("id") == self._id:
                return message["result"]

    def call(self, tool, **arguments):
        return self.request("tools/call", name=tool, arguments=arguments)


def _outdated(result):
    if len(result["content"]) == 1:
        return None
    notices = json.loads(result["content"][1]["text"])
    assert result["structuredContent"]["claim_notices"] == notices
    return notices.get("server_outdated")


def _ps(site, config):
    out = site.labctl(config, "mcp", "ps", "--json")
    assert out.returncode == 0, out.stderr
    return {s["pid"]: s for s in json.loads(out.stdout)["servers"]}


def test_stdio_server_across_an_update(site, lab, start):
    manager, config = lab
    proc = start()
    client = Client(proc)
    claimed = client.call("claim_sbc", sbc_name="pi-1", hold="session", agent_name="t")
    assert _outdated(claimed) is None
    before = _ps(site, config)[proc.pid]
    assert (before["status"], before["transport"]) == ("current", "stdio")
    assert [c["sbc_name"] for c in before["claims"]] == ["pi-1"]
    assert before["session_id"].startswith(f"mcp-stdio:{proc.pid}-")

    site.install()
    deadline = time.monotonic() + 20
    while not (notice := _outdated(client.call("list_claims"))):
        assert time.monotonic() < deadline, "the server never noticed"
        time.sleep(0.5)
    assert "/mcp" in notice and "release_sbc" in notice
    assert _ps(site, config)[proc.pid]["status"] == "old"
    fresh = start()
    Client(fresh)
    assert _ps(site, config)[fresh.pid]["status"] == "current"

    # Without a terminal and without --yes, nothing is stopped.
    refused = site.labctl(config, "mcp", "ps", "--stop-stale")
    assert refused.returncode == 1 and "--yes" in refused.stderr
    assert "holds pi-1" in refused.stdout
    assert proc.poll() is None

    stopped = site.labctl(config, "mcp", "ps", "--stop-stale", "--yes")
    assert stopped.returncode == 0, stopped.stderr
    assert f"Stopped {proc.pid} (claims left to expire: pi-1)" in stopped.stdout
    assert proc.wait(timeout=10) == -signal.SIGTERM
    assert fresh.poll() is None

    # SIGTERM skips the server's own clean-up: the claim stands until its
    # deadline, then a sweep by any other server ends it.
    claim = manager.get_active_claim("pi-1")
    assert claim is not None and manager.session_server_gone(claim.session_id)
    assert manager.sweep_claims(60, 30)["dead"] == 0
    late = claim.expires_at + timedelta(seconds=61)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(timeutil, "now", lambda: late)
        swept = manager.sweep_claims(60, 30)
    assert swept["expired"] + swept["dead"] == 1
    assert manager.get_active_claim("pi-1") is None


def test_http_server_is_listed_and_never_stopped(site, lab, start):
    _, config = lab
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = start("--http", str(port))
    deadline = time.monotonic() + 40
    while True:
        server = _ps(site, config)[proc.pid]
        if server["status"] == "current":
            break
        assert time.monotonic() < deadline, server
    assert (server["transport"], server["port"]) == ("http", str(port))
    site.install()
    out = site.labctl(config, "mcp", "ps", "--stop-stale", "--yes")
    assert out.returncode == 0, out.stderr
    assert "No stdio servers of yours are known" in out.stdout
    assert "systemctl restart labctl-mcp" in out.stdout
    assert proc.poll() is None
    report = subprocess.run(
        [sys.executable, "-m", "labctl.mcp_processes"],
        capture_output=True,
        text=True,
        env=site.env(),
        timeout=60,
    )
    assert report.returncode == 0, report.stderr
    assert f"port {port} (pid {proc.pid}) runs an older build" in report.stdout


class TestNotice:
    """The notice in tool results, in process."""

    @pytest.fixture
    def srv(self, lab, monkeypatch):
        from labctl import mcp_server

        monkeypatch.setenv("LABCTL_CONFIG", str(lab[1]))
        return mcp_server

    @staticmethod
    def call(srv, tool, **arguments):
        import anyio

        return anyio.run(srv.mcp.call_tool, tool, arguments)

    @staticmethod
    def outdate(srv, monkeypatch):
        class Outdated:
            loaded = "old-build"

            def newer_build(self):
                return "new-build"

        monkeypatch.setattr(srv, "_BUILD_WATCH", Outdated())

    def test_source_tree_says_nothing(self, srv):
        assert len(self.call(srv, "list_claims").content) == 1

    def test_every_tool_has_it_also_without_claims(self, srv, monkeypatch, lab):
        self.outdate(srv, monkeypatch)
        lab[1].write_text(lab[1].read_text() + "claims:\n  enabled: false\n")
        result = self.call(srv, "bindings_list")
        assert json.loads(result.content[0].text) == []  # its own output
        notice = json.loads(result.content[1].text)["server_outdated"]
        assert "old-build" in notice and "new-build" in notice
        claim_notices = result.structured_content["claim_notices"]
        assert claim_notices["server_outdated"] == notice

    def test_tool_without_structured_output(self, srv, monkeypatch):
        self.outdate(srv, monkeypatch)
        result = self.call(srv, "sdwire_cat", sbc_name="pi-1", partition=1, path="x")
        assert result.structured_content is None
        assert "server_outdated" in json.loads(result.content[1].text)

    def test_survives_failing_claim_notices(self, srv, monkeypatch):
        self.outdate(srv, monkeypatch)

        def broken(boards):
            raise RuntimeError("locked")

        monkeypatch.setattr(srv, "_claim_notices", broken)
        result = self.call(srv, "list_claims")
        assert list(json.loads(result.content[1].text)) == ["server_outdated"]

    def test_http_asks_for_the_operator(self, srv, monkeypatch):
        self.outdate(srv, monkeypatch)
        monkeypatch.setattr(srv, "_SESSION_KIND", "mcp-http")
        notice = srv._outdated_notice()
        assert "systemctl restart labctl-mcp" in notice
        assert "/mcp" not in notice


class TestCli:
    """`labctl mcp ps` over made-up servers."""

    @pytest.fixture
    def ps(self, lab, monkeypatch):
        from labctl import cli, mcp_processes

        servers = []
        monkeypatch.setattr(mcp_processes, "list_servers", lambda: servers)
        monkeypatch.setattr(mcp_processes, "others_hidden", lambda: False)
        stopped = []
        monkeypatch.setattr(
            mcp_processes, "stop_server", lambda s: stopped.append(s.pid) or "stopped"
        )

        def run(*args, config=lab[1], **kwargs):
            return CliRunner().invoke(
                cli.main, ["-c", str(config), "mcp", "ps", *args], **kwargs
            )

        run.servers, run.stopped = servers, stopped
        return run

    @staticmethod
    def server(pid, status="old", transport="stdio", uid=None):
        from labctl.mcp_processes import McpServer

        uid = os.geteuid() if uid is None else uid
        port = "8080" if transport == "http" else None
        return McpServer(pid, uid, 1, 1797000000.0, transport, port, status=status)

    def test_none_running(self, ps):
        result = ps()
        assert result.exit_code == 0
        assert "No labctl mcp servers are running." in result.output

    def test_says_when_other_users_are_hidden(self, ps, monkeypatch):
        assert "hidden" not in ps().output
        monkeypatch.setattr("labctl.mcp_processes.others_hidden", lambda: True)
        result = ps()
        assert "sudo labctl mcp ps" in result.output
        assert "No labctl mcp servers of yours are running." in result.output
        assert "sudo labctl mcp ps" in ps("--stop-stale").output
        assert json.loads(ps("--json").output)["other_users_hidden"] is True

    def test_stops_only_own_old_stdio(self, ps):
        ps.servers += [
            self.server(1),
            self.server(2, "current"),
            self.server(3, "unknown"),
            self.server(4, "source"),
            self.server(5, transport="http"),
            self.server(6, uid=os.geteuid() + 1),
        ]
        result = ps("--stop-stale", "--yes")
        assert result.exit_code == 0, result.output
        assert ps.stopped == [1]
        assert "1 old stdio server(s) of other users" in result.output
        assert "1 stdio server(s) whose build isn't known" in result.output

    def test_asks_first(self, ps, monkeypatch):
        monkeypatch.setattr("labctl.cli._stdin_is_tty", lambda: True)
        ps.servers.append(self.server(1))
        declined = ps("--stop-stale", input="n\n")
        assert declined.exit_code == 1
        assert "can leave the board off" in declined.output
        assert ps.stopped == []
        assert ps("--stop-stale", input="y\n").exit_code == 0
        assert ps.stopped == [1]

    def test_a_failed_stop_is_an_error(self, ps, monkeypatch):
        from labctl import mcp_processes

        ps.servers.append(self.server(1))
        monkeypatch.setattr(mcp_processes, "stop_server", lambda s: "refused")
        result = ps("--stop-stale", "--yes")
        assert result.exit_code == 1 and "Not stopped: 1: refused" in result.output

    def test_claims_by_live_session_only(self, ps, lab):
        """A claim names its server's PID and start; one left by an earlier
        process with the same PID isn't this server's."""
        manager, _ = lab
        for name in ("pi-2", "pi-3"):
            manager.create_sbc(name=name)
        pid, now = os.getpid(), int(time.time())

        def claim(sbc, session, kind="mcp-stdio"):
            manager.claim_sbc(
                sbc,
                agent_name="t",
                session_id=session,
                session_kind=kind,
                duration_seconds=3600,
                reason="r",
            )

        claim("pi-1", f"mcp-stdio:{pid}-{now}")
        claim("pi-2", f"mcp-stdio:{pid}-1000")
        claim("pi-3", f"cli:{pid}", "cli")
        ps.servers.append(self.server(pid))
        result = ps()
        assert "holds pi-1 (by t, until" in result.output
        assert "pi-2" not in result.output and "pi-3" not in result.output

    def test_lists_without_a_database(self, ps, tmp_path):
        config = tmp_path / "other.yaml"
        config.write_text(f"database_path: {tmp_path / 'none.db'}\n")
        ps.servers.append(self.server(1))
        result = ps(config=config)
        assert result.exit_code == 0
        assert "Claims not shown: no database" in result.output
        assert not (tmp_path / "none.db").exists()
        config.write_text("auth: [broken\n")
        result = ps(config=config)
        assert result.exit_code == 0 and "Claims not shown" in result.output

    @staticmethod
    def files(directory):
        """What the files hold, but a read-only connection's WAL side files
        (with the database's owner and mode: SQLite makes them so)."""
        db = os.stat(directory / "lab.db")
        files = {}
        for p in directory.iterdir():
            if p.name in ("lab.db-wal", "lab.db-shm"):
                st = p.stat()
                assert (st.st_uid, st.st_mode) == (db.st_uid, db.st_mode)
                continue
            files[p.name] = p.read_bytes()
        return files

    def test_only_reads_the_database(self, ps, lab, tmp_path):
        """`sudo labctl mcp ps` must not migrate or write the lab's
        database: one on an older schema is left as it was."""
        manager, _ = lab
        manager.db.execute_modify("UPDATE schema_version SET version = version - 1")
        before = self.files(tmp_path)
        ps.servers.append(self.server(1))
        result = ps()
        assert result.exit_code == 0, result.output
        assert "Claims not shown" in result.output and "schema v" in result.output
        assert self.files(tmp_path) == before

    def test_reads_claims_read_only(self, ps, lab, tmp_path):
        manager, _ = lab
        pid = os.getpid()
        manager.claim_sbc(
            "pi-1",
            agent_name="t",
            session_id=f"mcp-stdio:{pid}-{int(time.time())}",
            session_kind="mcp-stdio",
            duration_seconds=3600,
            reason="r",
        )
        before = self.files(tmp_path)
        ps.servers.append(self.server(pid))
        assert "holds pi-1" in ps().output
        assert self.files(tmp_path) == before

    def test_as_root_reads_as_the_database_owner(self, ps, lab, monkeypatch):
        """A -wal or -shm file made by root would lock the services out."""
        from labctl.core.manager import ResourceManager

        ids = {"uid": 0, "gid": 0}
        calls = []

        def set_id(kind):
            def set_(value):
                calls.append((kind, value))
                ids[kind] = value

            return set_

        monkeypatch.setattr(os, "geteuid", lambda: ids["uid"])
        monkeypatch.setattr(os, "getegid", lambda: ids["gid"])
        monkeypatch.setattr(os, "seteuid", set_id("uid"))
        monkeypatch.setattr(os, "setegid", set_id("gid"))
        real = ResourceManager.list_active_claims
        seen = []
        monkeypatch.setattr(
            ResourceManager,
            "list_active_claims",
            lambda self: seen.append(dict(ids)) or real(self),
        )
        ps.servers.append(self.server(1))
        assert ps().exit_code == 0
        st = os.stat(lab[0].db.db_path)
        assert seen == [{"uid": st.st_uid, "gid": st.st_gid}]
        assert calls[-2:] == [("uid", 0), ("gid", 0)]

    @pytest.mark.parametrize("args", [("--yes",), ("--json", "--stop-stale")])
    def test_usage(self, ps, args):
        assert ps(*args).exit_code == 2

    def test_server_options_do_not_apply(self, lab):
        from labctl.cli import main

        args = ["-c", str(lab[1]), "mcp", "--http", "8080", "ps"]
        assert CliRunner().invoke(main, args).exit_code == 2
