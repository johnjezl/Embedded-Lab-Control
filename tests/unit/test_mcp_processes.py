"""Finding `labctl mcp` processes and the build each runs (#138).

/proc is faked; nothing here looks at, or signals, a real process but the
ones the test started."""

import json
import os
import shutil
import signal
import subprocess
import sys
import threading

import pytest

from labctl import build_id, mcp_processes
from labctl.mcp_processes import McpServer, parse_server_command

PY = "/opt/labctl/venv/bin/python3"
LAB = "/opt/labctl/venv/bin/labctl"
OLD = "20261201T000000.000Z-aaaaaaaaaaaa"
NEW = "20261217T225031.123Z-bbbbbbbbbbbb"
ME = os.geteuid()


@pytest.mark.parametrize(
    "command,expected",
    [
        ([PY, LAB, "mcp"], ("stdio", None)),
        ([LAB, "mcp"], ("stdio", None)),
        (["labctl", "-v", "-c", "/etc/x.yaml", "mcp"], ("stdio", None)),
        (["labctl", "--config=/etc/x.yaml", "mcp"], ("stdio", None)),
        ([PY, LAB, "-c", "mcp", "mcp", "--http", "8080"], ("http", "8080")),
        ([PY, LAB, "mcp", "--host", "0.0.0.0", "--http=80"], ("http", "80")),
        ([PY, LAB, "mcp", "--http", "1", "--cert=c", "--key", "k"], ("http", "1")),
        ([PY, LAB, "mcp", "--http", "\x1b[2J"], ("http", "?")),
        (["python3.12", "-I", "-X", "dev", "-m", "labctl.cli", "mcp"], ("stdio", None)),
        (["python", "-m", "labctl.mcp_server"], ("stdio", None)),
        (["python3", "-Im", "labctl.cli", "mcp"], ("stdio", None)),
        (["python3", "-um", "labctl.mcp_server"], ("stdio", None)),
        ([LAB, "-vc", "/etc/x.yaml", "mcp"], ("stdio", None)),
        # Not servers
        ([PY, LAB, "mcp", "ps"], None),
        ([PY, LAB, "mcp", "ps", "--stop-stale"], None),
        ([PY, LAB, "mcp", "--check"], None),
        ([PY, LAB, "mcp", "--http", "8080", "--check"], None),
        ([PY, LAB, "mcp", "--help"], None),
        ([PY, LAB, "list"], None),
        ([PY, LAB, "-c", "mcp"], None),
        ([PY, LAB], None),
        (["/bin/bash", "-c", "labctl mcp"], None),
        (["sudo", "-u", "labctl", "labctl", "mcp"], None),
        (["vim", "labctl", "mcp"], None),
        ([PY, "-c", "labctl", "mcp"], None),
        ([PY, "-m", "pytest", "labctl", "mcp"], None),
        ([PY], None),
        ([], None),
    ],
)
def test_parse_command(command, expected):
    assert parse_server_command(command) == expected


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A fake host: /proc, the runtime directories and an installed labctl."""

    class Host:
        proc = tmp_path / "proc"
        users = tmp_path / "run-user"
        service = tmp_path / "run" / "labctl-mcp"
        package = tmp_path / "site-packages" / "labctl"
        installed = NEW

        def process(self, pid, *argv, ticks=1000):
            d = self.proc / str(pid)
            d.mkdir()
            argv = argv or (PY, LAB, "mcp")
            (d / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))
            rest = " ".join(["S", "1"] + ["0"] * 17 + [str(ticks)] + ["0"] * 5)
            (d / "stat").write_text(f"{pid} (lab) (ctl)) {rest}")
            return pid

        def record(self, of, directory=None, **changes):
            directory = directory or self.users / str(ME) / "labctl-mcp"
            directory.mkdir(parents=True, exist_ok=True)
            record = {
                "pid": of,
                "start_ticks": 1000,
                "boot_id": "boot-1",
                "transport": "stdio",
                "session_id": f"mcp-stdio:{of}-1797000000",
                "build": NEW,
                "package_dir": str(self.package),
                **changes,
            }
            path = directory / f"{of}.json"
            path.write_text(json.dumps(record))
            return path

    h = Host()
    (h.proc / "sys/kernel/random").mkdir(parents=True)
    (h.proc / "sys/kernel/random/boot_id").write_text("boot-1\n")
    (h.proc / "stat").write_text("cpu 1 2\nbtime 1797000000\n")
    monkeypatch.delenv("LABCTL_RUNTIME_DIR")
    monkeypatch.setattr(mcp_processes, "PROC", str(h.proc))
    monkeypatch.setattr(mcp_processes, "USER_RUNTIME", str(h.users) + "/{uid}")
    monkeypatch.setattr(mcp_processes, "SERVICE_RUNTIME", str(h.service))
    monkeypatch.setattr(build_id, "installed_build", lambda d=None: h.installed)
    return h


def only():
    (server,) = mcp_processes.list_servers()
    return server


class TestList:
    def test_current_and_old(self, host):
        host.process(11)
        host.record(11)
        host.process(12, ticks=2000)
        host.record(12, start_ticks=2000, build=OLD)
        a, b = mcp_processes.list_servers()
        assert (a.pid, a.status, a.stoppable) == (11, "current", False)
        assert (b.pid, b.status, b.stoppable) == (12, "old", True)
        assert (b.build, b.installed) == (OLD, NEW)
        assert b.session_id == "mcp-stdio:12-1797000000"
        tick = os.sysconf("SC_CLK_TCK")
        assert b.started_at == 1797000000 + 2000 / tick

    def test_service_record(self, host):
        host.process(11, PY, LAB, "mcp", "--http", "8080")
        host.record(
            11,
            host.service,
            transport="http",
            session_id="mcp-http:11-1",
            build=OLD,
        )
        s = only()
        assert (s.transport, s.port, s.status) == ("http", "8080", "old")
        assert not s.stoppable  # never the HTTP server

    def test_source_tree(self, host):
        host.process(11)
        host.record(11, build=None)
        assert only().status == "source" and not only().stoppable

    def test_started_in_the_middle_of_an_install(self, host):
        host.process(11)
        host.record(11, build=build_id.MID_INSTALL)
        assert only().status == "old" and only().stoppable
        host.installed = None  # still under way
        assert only().status == "unknown" and not only().stoppable

    def test_no_record_is_unknown_not_old(self, host):
        """Started before labctl kept records, however long ago."""
        host.process(11, ticks=1)
        s = only()
        assert (s.status, s.note) == ("unknown", "no build record")
        assert not s.stoppable

    @pytest.mark.parametrize(
        "changes",
        [
            {"start_ticks": 999},  # the PID's previous process
            {"boot_id": "boot-0"},
            {"pid": 12},
            {"build": "\x1b[31m"},
            {"build": 5},
            {"package_dir": "relative"},
            {"package_dir": "/a\0b"},
            {"package_dir": "/mnt/hung"},  # root would list it
            {"package_dir": "/srv/site-packages/other"},
            {"package_dir": "/x/site-packages/../labctl"},
            {"transport": "http"},
        ],
    )
    def test_record_that_does_not_fit_is_not_believed(self, host, changes):
        host.process(11)
        host.record(11, **{"build": OLD, **changes})
        s = only()
        assert s.status == "unknown" and s.note and not s.stoppable
        assert s.build is None

    @pytest.mark.parametrize("text", ["", "{", "[]", "null", "5", '{"pid": 11}'])
    def test_garbled_record(self, host, text):
        host.process(11)
        host.record(11).write_text(text)
        assert only().status == "unknown"

    def test_one_bad_record_does_not_hide_the_others(self, host, monkeypatch):
        host.process(11)
        host.process(12)
        host.record(11, package_dir="/bad/site-packages/labctl")
        host.record(12)

        def installed(d=None):
            if d == "/bad/site-packages/labctl":
                raise RuntimeError("anything")
            return NEW

        monkeypatch.setattr(build_id, "installed_build", installed)
        bad, good = mcp_processes.list_servers()
        assert (bad.status, bad.note) == ("unknown", "unreadable build record")
        assert good.status == "current"

    def test_others_hidden(self, host):
        """hidepid: PID 1 is missing (invisible) or unreadable (noaccess)."""
        assert mcp_processes.others_hidden()
        host.process(1, "/sbin/init")
        assert not mcp_processes.others_hidden()
        if ME != 0:
            (host.proc / "1" / "cmdline").chmod(0)
            assert mcp_processes.others_hidden()

    def test_bad_session_id_not_shown(self, host):
        host.process(11)
        host.record(11, session_id="mcp-stdio:1-1\x1b[2J")
        assert only().status == "current" and only().session_id is None

    def test_nothing_installed_there_now(self, host):
        host.process(11)
        host.record(11, build=OLD)
        host.installed = None
        assert only().status == "unknown" and "no labctl" in only().note

    def test_other_users(self, host, monkeypatch):
        """A record must belong to the process's own user; another user's
        server is listed, and never the caller's to stop."""
        host.process(11)
        path = host.record(11, build=OLD)
        real = os.stat

        def stat(p, *a, **k):
            st = real(p, *a, **k)
            if str(p) == str(host.proc / "11"):
                return os.stat_result((*st[:4], ME + 1, *st[5:]))
            return st

        monkeypatch.setattr(mcp_processes.os, "stat", stat)
        other = host.users / str(ME + 1) / "labctl-mcp"
        other.mkdir(parents=True)
        path.rename(other / "11.json")  # ours, where theirs would be
        s = only()
        assert s.uid == ME + 1 and s.user and s.status == "unknown"
        assert not s.stoppable

    @pytest.mark.skipif(ME == 0, reason="root reads everything")
    def test_unreadable_record_says_why(self, host):
        host.process(11)
        host.record(11).chmod(0)
        assert "or root can read its build" in only().note

    def test_vanished_and_unreadable_processes_skipped(self, host):
        host.process(11)
        host.record(11)
        (host.proc / "12").mkdir()  # exited: no cmdline
        half = host.process(13)
        (host.proc / str(half) / "stat").unlink()  # exited in between
        (host.proc / "14").mkdir()
        (host.proc / "14" / "cmdline").write_bytes(b"")  # kernel thread, zombie
        assert only().pid == 11


class TestWriteRecord:
    def me(self, host):
        host.process(os.getpid())

    def test_round_trip(self, host, monkeypatch):
        self.me(host)
        (host.users / str(ME)).mkdir(parents=True)
        monkeypatch.setattr(build_id, "LOADED", OLD)
        monkeypatch.setattr(build_id, "PACKAGE_DIR", str(host.package))
        pid = os.getpid()
        path = mcp_processes.write_record("stdio", f"mcp-stdio:{pid}-7")
        s = only()
        assert (s.build, s.status, s.session_id) == (OLD, "old", f"mcp-stdio:{pid}-7")
        mcp_processes.remove_record(path)
        mcp_processes.remove_record(path)
        assert only().status == "unknown"

    def test_service_directory_when_no_user_one(self, host):
        self.me(host)
        host.service.mkdir(parents=True)
        path = mcp_processes.write_record("http", "mcp-http:1-1")
        assert path == str(host.service / f"{os.getpid()}.json")

    def test_nowhere_to_write(self, host):
        self.me(host)
        assert mcp_processes.write_record("stdio", "mcp-stdio:1-1") is None

    def test_never_stops_the_server(self, host, monkeypatch, tmp_path):
        self.me(host)
        (tmp_path / "file").write_text("")
        monkeypatch.setenv("LABCTL_RUNTIME_DIR", str(tmp_path / "file" / "x"))
        assert mcp_processes.write_record("stdio", "mcp-stdio:1-1") is None

    def test_written_again_after_the_last_logout(self, host):
        """logind removes /run/user/<uid>, and makes it at the next login."""
        self.me(host)
        run = host.users / str(ME)
        run.mkdir(parents=True)
        record = mcp_processes.ServerRecord("stdio", "mcp-stdio:1-1")
        before = os.stat(record.path).st_ino
        record.refresh()
        assert os.stat(record.path).st_ino == before  # there: left alone
        shutil.rmtree(run)
        record.refresh()
        assert not run.exists() and only().status == "unknown"
        run.mkdir()
        record.refresh()
        assert only().session_id == "mcp-stdio:1-1"
        record.remove()
        record.refresh()  # the sweep thread, still running at exit
        assert only().status == "unknown"

    def test_deleted_scratch_directory_stays_deleted(self, host, monkeypatch, tmp_path):
        self.me(host)
        monkeypatch.setenv("LABCTL_RUNTIME_DIR", str(tmp_path / "scratch" / "run"))
        record = mcp_processes.ServerRecord("stdio", "mcp-stdio:1-1")
        assert os.path.exists(record.path)
        shutil.rmtree(tmp_path / "scratch")
        record.refresh()
        assert not (tmp_path / "scratch").exists()

    def test_sweep_thread_keeps_the_record(self, monkeypatch):
        from labctl import mcp_server

        refreshed, hold = threading.Event(), threading.Event()

        class Record:
            def refresh(self):
                refreshed.set()
                hold.wait()  # one pass; the daemon thread stays here

        def fails():
            raise RuntimeError("database locked")

        monkeypatch.setattr(mcp_server, "_heartbeat_process_session", fails)
        monkeypatch.setattr(mcp_server, "_sweep_claims_once", fails)
        mcp_server._start_expiry_thread(interval=0.01, record=Record())
        assert refreshed.wait(10)

    def test_drops_dead_records_only(self, host):
        self.me(host)
        host.process(11)
        alive, dead = host.record(11), host.record(99)
        other = dead.with_name("notes.txt")
        other.write_text("")
        mcp_processes.write_record("stdio", "mcp-stdio:1-1")
        assert alive.exists() and other.exists() and not dead.exists()


class TestStop:
    """Only processes these tests start are ever signalled."""

    @pytest.fixture
    def child(self, monkeypatch):
        proc = subprocess.Popen([sys.executable, "-c", "input()"], stdin=-1)
        server = McpServer(
            proc.pid, ME, 1, None, "stdio", status="old", build=OLD, installed=NEW
        )
        monkeypatch.setattr(mcp_processes, "read_server", lambda pid: server.now)
        server.now = server
        server.proc = proc
        yield server
        proc.kill()
        proc.wait()
        proc.stdin.close()

    def test_stops_with_sigterm(self, child):
        assert mcp_processes.stop_server(child) == "stopped"
        assert child.proc.wait(timeout=5) == -signal.SIGTERM

    @pytest.mark.parametrize(
        "change,outcome",
        [
            ({"start_ticks": 2}, "gone"),  # PID reused
            ({"status": "current"}, "no longer"),
            ({"status": "unknown"}, "no longer"),
            ({"transport": "http"}, "no longer"),
            ({"uid": ME + 1}, "no longer"),
            (None, "gone"),
        ],
    )
    def test_checked_again_before_the_signal(self, child, change, outcome):
        from dataclasses import fields

        if change is None:
            child.now = None
        else:
            values = {f.name: getattr(child, f.name) for f in fields(McpServer)}
            child.now = McpServer(**{**values, **change})
        assert mcp_processes.stop_server(child).startswith(outcome)
        assert child.proc.poll() is None  # not signalled

    def test_already_exited(self, child):
        child.proc.kill()
        child.proc.wait()
        assert mcp_processes.stop_server(child) == "gone"

    def test_one_that_ignores_sigterm(self, child, monkeypatch):
        monkeypatch.setattr(signal, "pidfd_send_signal", lambda fd, sig: None)
        assert "still running after" in mcp_processes.stop_server(child, timeout=0.1)


class TestUpdateWarning:
    def server(self, status, transport="stdio"):
        port = "8080" if transport == "http" else None
        return McpServer(5, ME, 1, None, transport, port, status=status)

    def test_nothing_to_say(self):
        fine = [self.server("current"), self.server("source")]
        fine.append(self.server("current", "http"))
        assert mcp_processes.update_warning(fine) == ""

    def test_counts(self):
        text = mcp_processes.update_warning(
            [self.server("old"), self.server("old"), self.server("unknown")]
        )
        old, unknown = text.splitlines()
        assert old.startswith("2 labctl mcp servers running an older build")
        assert unknown.startswith("1 labctl mcp server whose build isn't known")
        assert all("labctl mcp ps" in line for line in (old, unknown))

    def test_http(self):
        text = mcp_processes.update_warning([self.server("old", "http")])
        assert "older build" in text and "systemctl restart labctl-mcp" in text
        text = mcp_processes.update_warning([self.server("unknown", "http")])
        assert "isn't known" in text and "systemctl restart labctl-mcp" in text
