"""
The ``labctl mcp`` processes on this host: which build each runs (#138).

Every Claude Code session starts its own stdio server and keeps it for
the session's life, so servers outlive deploys. A process's build can't be
seen from outside, so each server writes a small record when it starts
(:func:`write_record`), in a runtime directory, named by its PID. PIDs are
reused, so the record also has the process's start time (in clock ticks
since boot, as the kernel reports it) and the boot's ID: a record counts
only for the very process that wrote it.

A server with no record (started by a labctl older than the records, or
unable to write one) is listed as ``unknown``, never guessed to be old.

Linux only (/proc). Standard library only, and no config or database:
update.sh runs ``python -I -m labctl.mcp_processes`` as root.
"""

import json
import logging
import os
import pwd
import re
import select
import signal
import stat
from dataclasses import dataclass, field
from typing import Optional

from labctl import build_id

logger = logging.getLogger(__name__)

PROC = "/proc"
# Runtime directories: a user's own (systemd-logind), and labctl-mcp.service's
# RuntimeDirectory (config/systemd/labctl-mcp.service). Found by user ID, not
# from XDG_RUNTIME_DIR: MCP clients may start servers with a bare environment,
# and update.sh has to find every user's.
USER_RUNTIME = "/run/user/{uid}"
SERVICE_RUNTIME = "/run/labctl-mcp"
# Overrides both, for reading and writing (tests, scripts/dev-scratch.sh).
RUNTIME_DIR_ENV = "LABCTL_RUNTIME_DIR"

_MAX_RECORD_BYTES = 16 << 10
_SESSION_ID = re.compile(r"mcp-(?:stdio|http):\d+-\d+")

CURRENT = "current"  # runs the installed build
OLD = "old"  # runs a build that has been replaced
SOURCE = "source"  # runs from a source tree: no build to compare
UNKNOWN = "unknown"  # can't tell; `note` says why


# An HTTP server may also be one somebody started by hand.
RESTART_HTTP = (
    "(the service: sudo systemctl restart labctl-mcp; one started by hand: "
    "where it was started)"
)


@dataclass
class McpServer:
    """One running ``labctl mcp`` process."""

    pid: int
    uid: int
    start_ticks: int
    started_at: Optional[float]  # epoch seconds
    transport: str  # stdio | http
    port: Optional[str] = None
    status: str = UNKNOWN
    build: Optional[str] = None
    installed: Optional[str] = None  # the build installed where it runs from
    session_id: Optional[str] = None
    note: str = ""
    claims: list = field(default_factory=list)  # filled in by the CLI

    @property
    def user(self) -> str:
        try:
            return pwd.getpwuid(self.uid).pw_name
        except KeyError:
            return str(self.uid)

    @property
    def stoppable(self) -> bool:
        """What ``--stop-stale`` may stop: a stdio server of the caller's
        own, known to run an old build."""
        return (
            self.status == OLD
            and self.transport == "stdio"
            and self.uid == os.geteuid()
        )


# --- /proc ---


def _read_proc(*parts: str) -> bytes:
    with open(os.path.join(PROC, *parts), "rb") as f:
        return f.read()


def _start_ticks(pid: int) -> int:
    """Field 22 of /proc/PID/stat. The command name (field 2) may hold
    spaces and parentheses, so count from the last ")"."""
    return int(_read_proc(str(pid), "stat").rsplit(b")", 1)[1].split()[19])


def _boot_id() -> str:
    return _read_proc("sys", "kernel", "random", "boot_id").decode().strip()


def _boot_time() -> Optional[int]:
    try:
        for line in _read_proc("stat").splitlines():
            if line.startswith(b"btime "):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


# --- Command lines ---

# Python's and labctl's options that take a separate value.
_PYTHON_VALUE_OPTIONS = {"-W", "-X", "--check-hash-based-pycs"}
_MAIN_VALUE_OPTIONS = {"--config", "--delay"}  # and -c, -d
_MCP_VALUE_OPTIONS = {"--host", "--cert", "--key"}


def _labctl_args(argv: list[str]) -> Optional[tuple[str, list[str]]]:
    """``(program, arguments)`` when ``argv`` runs labctl: ``program`` is
    "cli" (the labctl script or module) or "server" (python -m
    labctl.mcp_server). A shell or wrapper whose arguments merely mention
    labctl isn't labctl."""
    if not argv:
        return None
    name = os.path.basename(argv[0])
    if name == "labctl":
        return "cli", argv[1:]
    if not re.fullmatch(r"python[\d.]*", name):
        return None
    i = 1
    while i < len(argv):
        arg = argv[i]
        if re.fullmatch(r"-[A-Za-z]*m", arg):  # also grouped: -Im
            module = argv[i + 1] if i + 1 < len(argv) else ""
            rest = argv[i + 2 :]
            if module == "labctl.mcp_server":
                return "server", rest
            return ("cli", rest) if module == "labctl.cli" else None
        if arg in _PYTHON_VALUE_OPTIONS:
            i += 2
        elif arg.startswith("-") and arg != "-c":
            i += 1
        else:
            # The script ("-c" code is its own program, not the script).
            is_labctl = os.path.basename(arg) == "labctl"
            return ("cli", argv[i + 1 :]) if is_labctl else None
    return None


def parse_server_command(argv: list[str]) -> Optional[tuple[str, Optional[str]]]:
    """``(transport, port)`` when ``argv`` is a running MCP server, else
    None (another command, `labctl mcp ps`, `labctl mcp --check`)."""
    found = _labctl_args(argv)
    if found is None:
        return None
    program, args = found
    if program == "server":
        return "stdio", None
    i = 0
    while i < len(args) and args[i].startswith("-"):
        grouped = re.fullmatch(r"-[qv]*[cd]", args[i])  # also -vc FILE
        i += 2 if grouped or args[i] in _MAIN_VALUE_OPTIONS else 1
    if i >= len(args) or args[i] != "mcp":
        return None
    port = None
    i += 1
    while i < len(args):
        arg = args[i]
        if arg == "--http":
            port = args[i + 1] if i + 1 < len(args) else "?"
            i += 2
        elif arg.startswith("--http="):
            port = arg.partition("=")[2]
            i += 1
        elif arg in _MCP_VALUE_OPTIONS:
            i += 2
        elif arg.startswith("--") and "=" in arg:
            i += 1
        else:
            return None  # --check, --help, or a subcommand (ps)
    if port is None:
        return "stdio", None
    return "http", port if port.isdigit() else "?"


# --- Records ---


def _own_dir(path: str, uid: int) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == uid


def record_dirs(uid: int) -> list[str]:
    """Where a server of user ``uid`` may have put its record."""
    override = os.environ.get(RUNTIME_DIR_ENV)
    if override:
        return [override]
    return [os.path.join(USER_RUNTIME.format(uid=uid), "labctl-mcp"), SERVICE_RUNTIME]


def _writable_record_dir() -> Optional[str]:
    override = os.environ.get(RUNTIME_DIR_ENV)
    if override:
        os.makedirs(override, mode=0o700, exist_ok=True)
        return override
    uid = os.geteuid()
    user, service = record_dirs(uid)
    if _own_dir(os.path.dirname(user), uid):
        os.makedirs(user, mode=0o700, exist_ok=True)
        return user
    return service if _own_dir(service, uid) else None


def _drop_dead_records(directory: str) -> None:
    """Remove records whose process is gone (killed, so it couldn't)."""
    for name in os.listdir(directory):
        match = re.fullmatch(r"(\d+)\.json(\.tmp)?", name)
        if match and not os.path.exists(os.path.join(PROC, match[1])):
            try:
                os.unlink(os.path.join(directory, name))
            except OSError:
                pass


def write_record(
    transport: str, session_id: str, *, level: int = logging.WARNING
) -> Optional[str]:
    """Record this server process, for ``labctl mcp ps``. Returns the
    file's path, or None when there is nowhere to put it: the server runs
    without one, and is listed as unknown. ``level``: to log a failure at."""
    try:
        directory = _writable_record_dir()
        if directory is None:
            logger.log(
                min(level, logging.INFO),
                "No runtime directory for the MCP server's record",
            )
            return None
        _drop_dead_records(directory)
        pid = os.getpid()
        record = {
            "pid": pid,
            "start_ticks": _start_ticks(pid),
            "boot_id": _boot_id(),
            "transport": transport,
            "session_id": session_id,
            "build": build_id.LOADED,
            "package_dir": build_id.PACKAGE_DIR,
        }
        path = os.path.join(directory, f"{pid}.json")
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(record, f)
        os.replace(tmp, path)
        return path
    except (OSError, ValueError, IndexError) as e:
        logger.log(level, "Could not record this MCP server for `labctl mcp ps`: %s", e)
        return None


def remove_record(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class ServerRecord:
    """This server's record, kept in place while it runs: logind removes
    ``/run/user/<uid>`` when the user's last login session ends (without
    lingering), and a server in a detached tmux outlives that."""

    def __init__(self, transport: str, session_id: str):
        self._args = (transport, session_id)
        self._removed = False
        self.path = write_record(*self._args)

    def refresh(self) -> None:
        """Write the record again if it is gone. Called every 30 s."""
        if self._removed or (self.path and os.path.exists(self.path)):
            return
        override = os.environ.get(RUNTIME_DIR_ENV)
        if override and not os.path.isdir(os.path.dirname(os.path.abspath(override))):
            return  # a deleted scratch directory: don't bring it back
        self.path = write_record(*self._args, level=logging.DEBUG)

    def remove(self) -> None:
        self._removed = True
        if self.path:
            remove_record(self.path)


def _read_record(server: McpServer) -> tuple[Optional[dict], str]:
    """The record ``server`` wrote, or (None, why not)."""
    denied = False
    for directory in record_dirs(server.uid):
        path = os.path.join(directory, f"{server.pid}.json")
        try:
            data, st = build_id.read_regular_file(path, _MAX_RECORD_BYTES)
            record = json.loads(data)
            if (
                st.st_uid == server.uid
                and isinstance(record, dict)
                and record["pid"] == server.pid
                and record["start_ticks"] == server.start_ticks
                and record["boot_id"] == _boot_id()
            ):
                return record, ""
        except PermissionError:
            denied = True
        except (OSError, ValueError, KeyError, RecursionError):
            continue
    if denied:
        return None, f"only {server.user} or root can read its build"
    return None, "no build record"


def _installed_package_dir(path: str) -> bool:
    """Whether ``path`` looks like where pip installs labctl, which a
    record with a build must name: root reads that directory, and its
    writer is any user, who could otherwise point it anywhere (a hung
    mount, a huge directory)."""
    return (
        os.path.isabs(path)
        and "\0" not in path
        and os.path.normpath(path) == path
        and os.path.basename(path) == "labctl"
        and os.path.basename(os.path.dirname(path))
        in ("site-packages", "dist-packages")
    )


def _apply_record(server: McpServer, record: dict) -> None:
    """Fill in what the record says. Its writer is the server's user, so
    the values are checked before they are shown or used."""
    session_id = record.get("session_id")
    if isinstance(session_id, str) and _SESSION_ID.fullmatch(session_id):
        server.session_id = session_id
    if record.get("transport") != server.transport:
        server.note = "its record and its command line disagree"
        return
    build, package_dir = record.get("build"), record.get("package_dir")
    if build is None:
        server.status = SOURCE
        return
    if (
        not isinstance(build, str)
        or not build_id.BUILD_ID.fullmatch(build)
        or not isinstance(package_dir, str)
        or not _installed_package_dir(package_dir)
    ):
        server.note = "unreadable build record"
        return
    server.build = build
    server.installed = build_id.installed_build(package_dir)
    if server.installed is None:
        server.note = "no labctl is installed where it was started from"
    else:
        server.status = CURRENT if server.installed == build else OLD


# --- Listing ---


def read_server(pid: int) -> Optional[McpServer]:
    """The MCP server with this PID; None if there is no such process, it
    isn't one, or it went away meanwhile."""
    try:
        raw = _read_proc(str(pid), "cmdline")
        argv = [os.fsdecode(a) for a in raw.rstrip(b"\0").split(b"\0")] if raw else []
        command = parse_server_command(argv)
        if command is None:
            return None
        uid = os.stat(os.path.join(PROC, str(pid))).st_uid
        ticks = _start_ticks(pid)
    except (OSError, ValueError, IndexError):
        return None
    boot = _boot_time()
    started = boot + ticks / os.sysconf("SC_CLK_TCK") if boot is not None else None
    server = McpServer(pid, uid, ticks, started, command[0], command[1])
    # Another user may have written the record: whatever is in it, it must
    # not keep the other servers from being listed.
    try:
        record, server.note = _read_record(server)
        if record is not None:
            _apply_record(server, record)
    except Exception:
        logger.debug("Reading the record of %d failed", pid, exc_info=True)
        server.status, server.note = UNKNOWN, "unreadable build record"
    return server


def others_hidden() -> bool:
    """Whether this user can't see other users' processes (/proc mounted
    with ``hidepid``): their servers, the HTTP service among them, are then
    missing from the list. Judged by PID 1, which anyone can read
    otherwise."""
    try:
        return not _read_proc("1", "cmdline")
    except OSError:
        return True


def list_servers() -> list[McpServer]:
    """Every ``labctl mcp`` server visible in /proc, oldest first."""
    servers = []
    for name in os.listdir(PROC):
        if name.isdigit():
            server = read_server(int(name))
            if server is not None:
                servers.append(server)
    return sorted(servers, key=lambda s: (s.start_ticks, s.pid))


# --- Stopping ---


def stop_server(server: McpServer, timeout: float = 5.0) -> str:
    """SIGTERM one stale stdio server of the caller's. Returns "stopped",
    "gone" (it had exited), or why it wasn't stopped.

    The PID may belong to another process by now, so the signal goes
    through a pidfd, and only after what is behind it has been checked
    again to be the same process and still stoppable.
    """
    try:
        fd = os.pidfd_open(server.pid)
    except ProcessLookupError:
        return "gone"
    except (AttributeError, OSError) as e:
        return f"can't signal it safely on this system ({e})"
    try:
        now = read_server(server.pid)
        if now is None or now.start_ticks != server.start_ticks:
            return "gone"
        if not now.stoppable:
            return "no longer a stale stdio server of yours"
        try:
            signal.pidfd_send_signal(fd, signal.SIGTERM)
        except ProcessLookupError:
            return "gone"
        except OSError as e:
            return f"SIGTERM failed: {e}"
        # A pidfd turns readable when its process exits.
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        if poller.poll(int(timeout * 1000)):
            return "stopped"
        return f"SIGTERM sent, but still running after {timeout:g} s"
    finally:
        os.close(fd)


# --- update.sh ---


def update_warning(servers: list[McpServer]) -> str:
    """What update.sh says about servers left on an older build ("" for
    nothing to say)."""

    def count(n: int) -> str:
        return f"{n} labctl mcp server{'' if n == 1 else 's'}"

    stdio = [s for s in servers if s.transport == "stdio"]
    old = sum(s.status == OLD for s in stdio)
    unknown = sum(s.status == UNKNOWN for s in stdio)
    http = [s for s in servers if s.transport == "http"]
    lines = []
    if old:
        lines.append(
            f"{count(old)} running an older build; their sessions should "
            "reconnect (labctl mcp ps)"
        )
    if unknown:
        lines.append(
            f"{count(unknown)} whose build isn't known; those started before "
            "labctl recorded it are older, and their sessions should reconnect "
            "(labctl mcp ps)"
        )
    for server in http:
        name = f"The MCP HTTP server on port {server.port} (pid {server.pid})"
        if server.status == OLD:
            lines.append(f"{name} runs an older build; restart it " f"{RESTART_HTTP}")
        elif server.status == UNKNOWN:
            lines.append(
                f"{name}: its build isn't known; restart it if this update "
                f"didn't {RESTART_HTTP}"
            )
    return "\n".join(lines)


if __name__ == "__main__":
    _text = update_warning(list_servers())
    if _text:
        print(_text)
